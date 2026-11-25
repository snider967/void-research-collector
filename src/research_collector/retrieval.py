"""Queued retrieval jobs: fetch article text one article at a time, with retries.

A retrieval job walks the articles of one source in ID order. Its checkpoint
is the ID of the last article it finished, so an interrupted job resumes at
the next article. One step handles at most one article.

Outcomes per article:
- text saved: the article becomes text_available or text_incomplete.
- temporary failure: the job waits and retries the same article, up to
  max_attempts. A source that keeps rate limiting pauses the job. Other
  temporary failures that run out of attempts mark the article
  retrieval_failed and move on.
- unreadable page (parser_failure, invalid_data): the article becomes
  retrieval_failed and the job moves on.
- access denied or permission pending: the job stops as restricted and the
  article becomes retrieval_blocked. There is no retry and no bypass.
- internal defect: the job fails.

No outcome excludes an article. Failed and blocked articles stay in the
collection for manual resolution.
"""

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import random
import sqlite3

from .adapters import AdapterError, RetrievalAdapter, RetrievedText
from .articles import normalize_text, set_state, store_version
from .database import connect, iso
from .jobs import (
    RESTRICTING, TRANSIENT, StepResult, backoff_delay, claim, create_job, finish, load_job, owned, release,
)
from .permissions import find_route

PENDING_STATES = ("discovered", "metadata_available", "retrieval_pending")


def create_retrieval_job(
    database: Path, source_slug: str, route_key: str, idempotency_key: str, now: datetime,
    *, adapter_version: str = "synthetic-v1", max_attempts: int = 4,
) -> int | None:
    """Queue a retrieval job for one source's retrieval route.

    Returns the job ID, or None if the key was used before or the route already
    has an active job. Only synthetic runs exist in this build.
    """
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        route = find_route(connection, source_slug, route_key)
        if route is None or route.kind != "retrieval":
            raise LookupError("no retrieval route with that name")
        run_id = connection.execute(
            "INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
            "VALUES (1, 'synthetic', ?, ?)",
            (adapter_version, iso(now)),
        ).lastrowid
        job_id = create_job(connection, run_id, route.id, idempotency_key, now, max_attempts=max_attempts)
        if job_id is None:
            connection.rollback()
        return job_id


def next_article(connection: sqlite3.Connection, source_slug: str, after_id: int):
    placeholders = ", ".join("?" for _ in PENDING_STATES)
    return connection.execute(
        f"""SELECT id, canonical_url FROM articles
            WHERE project_id = 1 AND source_slug = ? AND id > ? AND canonical_url IS NOT NULL
              AND retrieval_state IN ({placeholders})
            ORDER BY id LIMIT 1""",
        (source_slug, after_id, *PENDING_STATES),
    ).fetchone()


def run_retrieval_step(
    database: Path, job_id: int, adapter: RetrievalAdapter, now: datetime, *,
    owner: str = "app", rng: random.Random | None = None, expected_checkpoint: int | None = None,
) -> StepResult:
    """Retrieve at most one article for one retrieval job."""
    rng = rng or random.Random()
    claimed = claim(
        database, job_id, now, owner, kind="retrieval", operations=("retrieval", "text_retention"),
        adapter_network=adapter.network, expected_checkpoint=expected_checkpoint,
    )
    if isinstance(claimed, StepResult):
        return claimed
    job, route, _ = claimed

    with closing(connect(database)) as connection:
        article = next_article(connection, route.source_slug, job.checkpoint)
    if article is None:
        with closing(connect(database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not owned(connection, job, owner):
                return StepResult("discarded", load_job(connection, job.id))
            finish(connection, job, "complete", iso(now))
            return StepResult("complete", load_job(connection, job.id))
    article_id, url = article

    try:
        result = adapter.retrieve(url)
        if not isinstance(result, RetrievedText) or not isinstance(result.body_text, str):
            raise AdapterError("invalid_data", "The source returned text in an unexpected format.")
        body = normalize_text(result.body_text)
        if not body.strip():
            raise AdapterError("parser_failure", "No article text was found.")
    except AdapterError as error:
        failure = error
    except Exception as error:  # an adapter defect must not leave the job running
        failure = AdapterError("internal", f"Unexpected {type(error).__name__}")
    else:
        failure = None

    try:
        with closing(connect(database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not owned(connection, job, owner):
                # Paused or cancelled while the request was in flight. Nothing
                # is saved, so the same article is tried again after resuming.
                return StepResult("discarded", load_job(connection, job.id))
            if failure is None:
                store_version(connection, article_id, route, body, bool(result.complete), "retrieval", iso(now))
                _advance(connection, job, article_id, iso(now))
                return StepResult("saved", load_job(connection, job.id))
            return _record_failure(connection, job, route, article_id, now, rng, failure)
    except sqlite3.Error:
        release(database, job.id, owner, now)
        raise


def _advance(connection, job, article_id: int, stamp: str, *, error_class=None, detail=None) -> None:
    connection.execute(
        """UPDATE collection_jobs SET checkpoint = ?, state = 'queued', attempts = 0, next_attempt_at = NULL,
               lease_owner = NULL, lease_expires_at = NULL, error_class = ?, error_detail = ?, updated_at = ?
           WHERE id = ?""",
        (article_id, error_class, detail, stamp, job.id),
    )


def _record_failure(connection, job, route, article_id, now, rng, error: AdapterError) -> StepResult:
    stamp = iso(now)
    error_class = error.error_class
    detail = f"{error_class}: {error.detail}"
    if error_class in RESTRICTING:
        set_state(connection, article_id, route, "retrieval_blocked", detail, stamp)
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
            finish(connection, job, "paused", stamp, error_class=error_class,
                   detail="The source kept asking to slow down. Retrieval is paused.", attempts=attempts)
            return StepResult("paused", load_job(connection, job.id))
        set_state(connection, article_id, route, "retrieval_failed", detail, stamp)
        _advance(connection, job, article_id, stamp, error_class=error_class,
                 detail="An article could not be retrieved after several tries. It needs manual resolution.")
        return StepResult("article_failed", load_job(connection, job.id))
    if error_class in ("parser_failure", "invalid_data"):
        set_state(connection, article_id, route, "retrieval_failed", detail, stamp)
        _advance(connection, job, article_id, stamp, error_class=error_class,
                 detail="An article's text could not be read. It needs manual resolution.")
        return StepResult("article_failed", load_job(connection, job.id))
    finish(connection, job, "failed", stamp, error_class="internal", detail=error.detail)
    return StepResult("failed", load_job(connection, job.id))


ARTICLE_STATE_LABELS = {
    "discovered": "Waiting to download",
    "metadata_available": "Waiting to download",
    "retrieval_pending": "Waiting to download",
    "text_available": "Text saved",
    "text_incomplete": "Text saved but incomplete",
    "retrieval_failed": "Could not be read, needs you to resolve",
    "retrieval_blocked": "Blocked, permission needed",
    "manual_resolution": "Resolved by you",
}


def retrieval_routes(connection: sqlite3.Connection) -> list[tuple[int, str, str, str, str]]:
    """(route id, source slug, source name, route key, description) for every retrieval route."""
    return connection.execute(
        """SELECT route.id, route.source_slug, source.display_name, route.route_key, route.description
           FROM routes AS route JOIN sources AS source ON source.slug = route.source_slug
           WHERE route.kind = 'retrieval'
           ORDER BY source.kind = 'synthetic', source.display_name"""
    ).fetchall()


def latest_job_id(connection: sqlite3.Connection, route_id: int) -> int | None:
    row = connection.execute(
        "SELECT MAX(id) FROM collection_jobs WHERE route_id = ?", (route_id,)
    ).fetchone()
    return row[0]


def article_state_counts(connection: sqlite3.Connection, source_slug: str) -> dict[str, int]:
    """Article counts for one source under the labels above. Nothing is left out."""
    counts: dict[str, int] = {}
    for state, count in connection.execute(
        # The v0.1.0 demonstration record is not a collected article.
        "SELECT retrieval_state, COUNT(*) FROM articles WHERE project_id = 1 AND source_slug = ? "
        "AND origin != 'foundation_demo' GROUP BY retrieval_state", (source_slug,),
    ):
        label = ARTICLE_STATE_LABELS[state]
        counts[label] = counts.get(label, 0) + count
    return counts
