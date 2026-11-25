"""Browser-facing offline collection rehearsal built on the durable job model."""

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .adapters import SampleDiscovery
from .database import ACTIVE_JOB_STATES, connect, iso
from .jobs import ACTIONS, change_state, create_job, recover_interrupted, run_step
from .permissions import find_route

ADAPTER_VERSION = SampleDiscovery().version
STATE_TRANSITIONS = ACTIONS


@dataclass(frozen=True)
class Rehearsal:
    run_id: int
    state: str
    checkpoint: int
    candidates: int
    observations: int


@dataclass(frozen=True)
class RehearsalDetail:
    rehearsal: Rehearsal
    job_id: int
    attempts: int
    next_attempt_at: str | None
    error_class: str | None
    error_detail: str | None


def current_detail(database: Path) -> RehearsalDetail | None:
    with closing(connect(database)) as connection:
        row = connection.execute("""
            SELECT job.run_id, job.state, job.checkpoint,
                   COUNT(DISTINCT record.normalized_url), COUNT(record.id),
                   job.id, job.attempts, job.next_attempt_at, job.error_class, job.error_detail
            FROM collection_jobs AS job
            JOIN routes AS route ON route.id = job.route_id
            LEFT JOIN discovery_records AS record ON record.job_id = job.id
            WHERE job.id = (
                SELECT MAX(job.id) FROM collection_jobs AS job
                JOIN routes AS route ON route.id = job.route_id
                WHERE route.source_slug = 'synthetic' AND route.route_key = 'sample-pages'
            )
            GROUP BY job.id
        """).fetchone()
    if row is None:
        return None
    return RehearsalDetail(Rehearsal(*row[:5]), *row[5:])


def current_rehearsal(database: Path) -> Rehearsal | None:
    detail = current_detail(database)
    return detail.rehearsal if detail else None


def start_rehearsal(database: Path, previous_run_id: int) -> None:
    now = datetime.now(UTC)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        route = find_route(connection, "synthetic", "sample-pages")
        latest = connection.execute(
            "SELECT run_id, state FROM collection_jobs WHERE route_id = ? ORDER BY id DESC LIMIT 1",
            (route.id,),
        ).fetchone()
        # The form's run number makes a repeated submission a no-op.
        if (latest[0] if latest else 0) != previous_run_id:
            return
        if latest and latest[1] in ACTIVE_JOB_STATES:
            return
        run_id = connection.execute(
            "INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
            "VALUES (1, 'synthetic', ?, ?)",
            (ADAPTER_VERSION, iso(now)),
        ).lastrowid
        create_job(connection, run_id, route.id, f"rehearsal:{run_id}", now)


def _job_for_run(database: Path, run_id: int) -> int | None:
    with closing(connect(database)) as connection:
        row = connection.execute(
            "SELECT id FROM collection_jobs WHERE run_id = ? ORDER BY id LIMIT 1", (run_id,)
        ).fetchone()
    return row[0] if row else None


def process_page(database: Path, run_id: int, checkpoint: int, adapter: SampleDiscovery | None = None) -> str:
    job_id = _job_for_run(database, run_id)
    if job_id is None:
        return "not_runnable"
    now = datetime.now(UTC)
    recover_interrupted(database, now)
    return run_step(database, job_id, adapter or SampleDiscovery(), now, expected_checkpoint=checkpoint).outcome


def change_rehearsal_state(database: Path, run_id: int, action: str, checkpoint: int) -> None:
    job_id = _job_for_run(database, run_id)
    if job_id is not None:
        change_state(database, job_id, action, datetime.now(UTC), expected_checkpoint=checkpoint)


def recover_on_startup(database: Path) -> int:
    """Called once at launch, under the single-instance lock."""
    return recover_interrupted(database, datetime.now(UTC), all_running=True)
