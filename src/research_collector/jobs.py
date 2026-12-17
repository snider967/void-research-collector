"""Durable collection jobs: claiming, checkpoints, retries and recovery.

State machine (see docs/TECHNICAL_SPECIFICATION.md#offline-collection-implementation):

    queued -> running -> queued (page saved) | complete
    running -> retry_wait (temporary failure) -> running ...
    running -> failed (permanent failure, or retries exhausted)
    running -> paused (repeated rate limiting)
    queued | running -> restricted (permission missing or access denied)
    queued | running | retry_wait -> paused -> queued (resume)
    any active state -> cancelled
    failed | restricted -> queued (retry, which re-checks permission)

Work happens only while the app is running. Nothing is scheduled outside it.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
import random
import sqlite3

from .adapters import AdapterError, DiscoveryAdapter, DiscoveryPage, RunStopped, unexpected
from .articles import allowed_hosts, clean_title, identify_article
from .priority import download_tier
from .database import ACTIVE_JOB_STATES, connect, iso
from .live_collection import live_route_on
from .permissions import OperationNotPermitted, require, route_by_id
from .urls import InvalidUrl, normalize_url

LEASE = timedelta(minutes=5)
BASE_DELAY = 30.0
MAX_DELAY = 3600.0
MAX_RETRY_AFTER = 6 * 3600.0
MAX_CANDIDATES_PER_PAGE = 1000

TRANSIENT = frozenset({"network_unavailable", "timeout", "server_error", "rate_limited"})
RESTRICTING = frozenset({"access_denied", "permission_pending"})


@dataclass(frozen=True)
class Job:
    id: int
    run_id: int
    route_id: int
    state: str
    checkpoint: int
    attempts: int
    max_attempts: int
    max_pages: int
    next_attempt_at: str | None
    error_class: str | None
    error_detail: str | None
    rejected_candidates: int


@dataclass(frozen=True)
class StepResult:
    outcome: str  # saved, complete, retry_wait, failed, restricted, paused, not_runnable, discarded
    job: Job | None


JOB_COLUMNS = """id, run_id, route_id, state, checkpoint, attempts, max_attempts, max_pages,
    next_attempt_at, error_class, error_detail, rejected_candidates"""


def load_job(connection: sqlite3.Connection, job_id: int) -> Job | None:
    row = connection.execute(f"SELECT {JOB_COLUMNS} FROM collection_jobs WHERE id = ?", (job_id,)).fetchone()
    return Job(*row) if row else None


def create_job(
    connection: sqlite3.Connection, run_id: int, route_id: int, idempotency_key: str, now: datetime,
    window: tuple[str, str] | None = None, max_attempts: int = 4, max_pages: int = 500,
) -> int | None:
    """Create a queued job, or return None if the key exists or the route already has an active job."""
    try:
        return connection.execute(
            """INSERT INTO collection_jobs (run_id, route_id, idempotency_key, window_start, window_end,
                   state, max_attempts, max_pages, updated_at)
               VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
            (run_id, route_id, idempotency_key, *(window or (None, None)), max_attempts, max_pages, iso(now)),
        ).lastrowid
    except sqlite3.IntegrityError:
        return None


def backoff_delay(attempt: int, rng: random.Random, retry_after: float | None = None) -> float:
    """Exponential backoff with equal jitter. A server's Retry-After is a minimum."""
    ceiling = min(MAX_DELAY, BASE_DELAY * 2 ** max(0, attempt - 1))
    delay = ceiling / 2 + rng.uniform(0, ceiling / 2)
    if retry_after is not None:
        delay = max(delay, min(float(retry_after), MAX_RETRY_AFTER))
    return delay


def recover_interrupted(database: Path, now: datetime, *, all_running: bool = False) -> int:
    """Return interrupted jobs to the queue at their last saved checkpoint.

    At startup the single-instance lock guarantees no other worker, so every
    running job is interrupted. Otherwise only expired leases are recovered.
    """
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        condition = "" if all_running else "AND lease_expires_at <= ?"
        parameters = () if all_running else (iso(now),)
        return connection.execute(
            f"""UPDATE collection_jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                   error_detail = 'Interrupted. Resumed from the last saved page.', updated_at = ?
                WHERE state = 'running' {condition}""",
            (iso(now), *parameters),
        ).rowcount


def claim(
    database: Path, job_id: int, now: datetime, owner: str, *, kind: str, operations: tuple[str, ...],
    adapter_network: str, expected_checkpoint: int | None = None,
):
    """Atomically check permission and lease a runnable job.

    Returns (job, route, hosts) when the caller may do one unit of work, or a
    StepResult explaining why not. Shared by discovery and retrieval jobs.
    """
    stamp = iso(now)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        job = load_job(connection, job_id)
        if job is None:
            return StepResult("not_runnable", None)
        if expected_checkpoint is not None and job.checkpoint != expected_checkpoint:
            return StepResult("not_runnable", job)
        runnable = job.state == "queued" or (
            job.state == "retry_wait" and job.next_attempt_at is not None and job.next_attempt_at <= stamp
        )
        if not runnable:
            return StepResult("not_runnable", job)
        route = route_by_id(connection, job.route_id)
        if route.kind != kind:
            finish(connection, job, "failed", stamp, error_class="internal",
                    detail=f"This job's route is for {route.kind}, not {kind}.")
            return StepResult("failed", load_job(connection, job_id))
        try:
            require(connection, route, *operations)
            if adapter_network != route.network:
                raise LookupError("Network collection is not available in this build for this route.")
            if route.network != "none" and not live_route_on(connection, route.source_slug, route.route_key):
                raise LookupError("This route is switched off. Turn it on in Collect to use it.")
        except (OperationNotPermitted, LookupError) as error:
            detail = (
                f"{error.decision.operation} permission is {error.decision.state} for this route."
                if isinstance(error, OperationNotPermitted)
                else str(error.args[0])
            )
            finish(connection, job, "restricted", stamp, error_class="permission_pending", detail=detail)
            return StepResult("restricted", load_job(connection, job_id))
        connection.execute(
            """UPDATE collection_jobs SET state = 'running', lease_owner = ?, lease_expires_at = ?,
                   next_attempt_at = NULL, updated_at = ? WHERE id = ?""",
            (owner, iso(now + LEASE), stamp, job_id),
        )
        hosts = allowed_hosts(connection, route.source_slug)
    return job, route, hosts


def run_step(
    database: Path, job_id: int, adapter: DiscoveryAdapter, now: datetime, *,
    owner: str = "app", rng: random.Random | None = None, expected_checkpoint: int | None = None,
) -> StepResult:
    """Process at most one page of one discovery job."""
    rng = rng or random.Random()
    claimed = claim(
        database, job_id, now, owner, kind="discovery", operations=("discovery", "metadata_retention"),
        adapter_network=adapter.network, expected_checkpoint=expected_checkpoint,
    )
    if isinstance(claimed, StepResult):
        return claimed
    job, route, hosts = claimed

    try:
        page = adapter.discover(job.checkpoint)
        _validate_page(page, job)
    except RunStopped:
        return _stopped(database, job, owner, now)
    except AdapterError as error:
        return _record_failure(database, job, owner, now, rng, error)
    except Exception as error:  # an adapter defect must not leave the job running
        return _record_failure(database, job, owner, now, rng, unexpected(database, error))

    try:
        return _save_page(database, job, route, owner, now, page, hosts)
    except sqlite3.Error:
        release(database, job_id, owner, now)
        raise


def _stopped(database: Path, job: Job, owner: str, now: datetime) -> StepResult:
    """Stop came before the request was sent: the job goes back to the queue unchanged, to be paused."""
    release(database, job.id, owner, now)
    with closing(connect(database)) as connection:
        return StepResult("discarded", load_job(connection, job.id))


def _validate_page(page: DiscoveryPage, job: Job) -> None:
    if not isinstance(page, DiscoveryPage) or not isinstance(page.candidates, tuple):
        raise AdapterError("invalid_data", "The source returned a page in an unexpected format.")
    if len(page.candidates) > MAX_CANDIDATES_PER_PAGE:
        raise AdapterError("invalid_data", "The source returned more results than one page allows.")
    following = page.next_checkpoint
    if following is not None:
        if not isinstance(following, int) or following <= job.checkpoint:
            raise AdapterError("invalid_data", "The source's next page did not move forward.")
        if following >= job.max_pages:
            raise AdapterError("invalid_data", "The route reached its page limit before finishing.")


def owned(connection: sqlite3.Connection, job: Job, owner: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM collection_jobs WHERE id = ? AND state = 'running' AND lease_owner = ? AND checkpoint = ?",
        (job.id, owner, job.checkpoint),
    ).fetchone() is not None


def _save_page(database, job, route, owner, now, page, hosts) -> StepResult:
    stamp = iso(now)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not owned(connection, job, owner):
            # Paused or cancelled while the page was in flight. Nothing is
            # saved, so the same page is requested again after resuming.
            return StepResult("discarded", load_job(connection, job.id))
        rejected = 0
        for candidate in page.candidates:
            try:
                normalized = normalize_url(candidate.url, hosts)
                title = clean_title(candidate.title_hint)
            except (InvalidUrl, TypeError, AttributeError):
                rejected += 1
                continue
            exists = connection.execute(
                "SELECT 1 FROM discovery_records WHERE job_id = ? AND page = ? AND normalized_url = ?",
                (job.id, job.checkpoint, normalized),
            ).fetchone()
            if exists:
                continue
            article_id, _, created = identify_article(
                connection, route, normalized, candidate.url, title, "discovery", "discovered", stamp,
            )
            tier = download_tier(normalized, title)
            connection.execute(
                "UPDATE articles SET download_tier = ? WHERE id = ?" if created else
                "UPDATE articles SET download_tier = MIN(download_tier, ?) WHERE id = ?", (tier, article_id))
            hint = getattr(candidate, "published_hint", None)
            if isinstance(hint, date):
                connection.execute(
                    "UPDATE articles SET published_date = ?, published_date_source = 'hint' "
                    "WHERE id = ? AND published_date IS NULL", (hint.isoformat(), article_id))
            connection.execute(
                """INSERT INTO discovery_records (run_id, job_id, route_id, source_slug, discovered_url,
                       normalized_url, title_hint, page, discovered_at, article_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job.run_id, job.id, route.id, route.source_slug, candidate.url, normalized, title,
                 job.checkpoint, stamp, article_id),
            )
        done = page.next_checkpoint is None
        connection.execute(
            """UPDATE collection_jobs SET checkpoint = ?, state = ?, attempts = 0, lease_owner = NULL,
                   lease_expires_at = NULL, error_class = NULL, error_detail = NULL,
                   rejected_candidates = rejected_candidates + ?, updated_at = ?
               WHERE id = ?""",
            (job.checkpoint + 1 if done else page.next_checkpoint, "complete" if done else "queued",
             rejected, stamp, job.id),
        )
        return StepResult("complete" if done else "saved", load_job(connection, job.id))


def _record_failure(database, job, owner, now, rng, error: AdapterError) -> StepResult:
    stamp = iso(now)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not owned(connection, job, owner):
            return StepResult("discarded", load_job(connection, job.id))
        error_class = error.error_class
        if error_class in RESTRICTING:
            # 401, 403 or an access challenge stops the route. No retry, no bypass.
            finish(connection, job, "restricted", stamp, error_class=error_class, detail=error.detail)
            return StepResult("restricted", load_job(connection, job.id))
        if error_class in TRANSIENT:
            attempts = job.attempts + 1
            if attempts < job.max_attempts:
                delay = backoff_delay(attempts, rng, error.retry_after)
                connection.execute(
                    """UPDATE collection_jobs SET state = 'retry_wait', attempts = ?, next_attempt_at = ?,
                           lease_owner = NULL, lease_expires_at = NULL, error_class = ?, error_detail = ?,
                           updated_at = ? WHERE id = ?""",
                    (attempts, iso(now + timedelta(seconds=delay)), error_class, error.detail, stamp, job.id),
                )
                return StepResult("retry_wait", load_job(connection, job.id))
            if error_class == "rate_limited":
                # Recurring rate limits pause the route for the researcher to resume later.
                finish(connection, job, "paused", stamp, error_class=error_class,
                        detail="The source kept asking to slow down. Collection is paused.", attempts=attempts)
                return StepResult("paused", load_job(connection, job.id))
            finish(connection, job, "failed", stamp, error_class=error_class, detail=error.detail, attempts=attempts)
            return StepResult("failed", load_job(connection, job.id))
        if error_class not in ("parser_failure", "invalid_data", "internal"):
            error_class = "internal"
        finish(connection, job, "failed", stamp, error_class=error_class, detail=error.detail)
        return StepResult("failed", load_job(connection, job.id))


def finish(connection, job: Job, state: str, stamp: str, *, error_class=None, detail=None, attempts=None) -> None:
    connection.execute(
        """UPDATE collection_jobs SET state = ?, attempts = ?, next_attempt_at = NULL, lease_owner = NULL,
               lease_expires_at = NULL, error_class = ?, error_detail = ?, updated_at = ? WHERE id = ?""",
        (state, job.attempts if attempts is None else attempts, error_class, detail, stamp, job.id),
    )


def release(database: Path, job_id: int, owner: str, now: datetime) -> None:
    try:
        with closing(connect(database)) as connection, connection:
            connection.execute(
                """UPDATE collection_jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                       updated_at = ? WHERE id = ? AND state = 'running' AND lease_owner = ?""",
                (iso(now), job_id, owner),
            )
    except sqlite3.Error:
        pass  # startup recovery or lease expiry returns the job to the queue


ACTIONS = {
    "pause": (("queued", "running", "retry_wait"), "paused"),
    "resume": (("paused",), "queued"),
    "cancel": (ACTIVE_JOB_STATES, "cancelled"),
    "retry": (("failed", "restricted"), "queued"),
}


def change_state(database: Path, job_id: int, action: str, now: datetime, expected_checkpoint: int | None = None) -> bool:
    before, after = ACTIONS[action]
    placeholders = ", ".join("?" for _ in before)
    checkpoint_clause = "" if expected_checkpoint is None else "AND checkpoint = ?"
    reset = ", attempts = 0, error_class = NULL, error_detail = NULL" if after == "queued" else ""
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        return connection.execute(
            f"""UPDATE collection_jobs SET state = ?, next_attempt_at = NULL, lease_owner = NULL,
                    lease_expires_at = NULL, updated_at = ?{reset}
                WHERE id = ? AND state IN ({placeholders}) {checkpoint_clause}""",
            (after, iso(now), job_id, *before, *(() if expected_checkpoint is None else (expected_checkpoint,))),
        ).rowcount == 1
