"""Durable, network-free collection rehearsal."""

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .database import connect


ADAPTER_VERSION = "synthetic-v1"
SYNTHETIC_PAGES = (
    (
        ("https://examples.invalid/story/school-board", "Sample school board story"),
        ("https://examples.invalid/story/classroom", "Sample classroom story"),
    ),
    (
        ("https://examples.invalid/story/classroom", "Sample classroom story"),
        ("https://examples.invalid/story/library", "Sample library story"),
    ),
)


@dataclass(frozen=True)
class Rehearsal:
    run_id: int
    state: str
    checkpoint: int
    candidates: int
    observations: int


def current_rehearsal(database: Path) -> Rehearsal | None:
    with closing(connect(database)) as connection:
        row = connection.execute("""
            SELECT job.run_id, job.state, job.checkpoint,
                   COUNT(DISTINCT record.discovered_url), COUNT(record.discovered_url)
            FROM collection_jobs AS job
            LEFT JOIN discovery_records AS record ON record.run_id = job.run_id
            WHERE job.run_id = (SELECT MAX(run_id) FROM collection_jobs)
            GROUP BY job.run_id
        """).fetchone()
    return Rehearsal(*row) if row else None


def start_rehearsal(database: Path, previous_run_id: int) -> None:
    now = datetime.now(UTC).isoformat()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        latest = connection.execute("""
            SELECT run_id, state FROM collection_jobs ORDER BY run_id DESC LIMIT 1
        """).fetchone()
        if latest is None:
            if previous_run_id != 0:
                return
        elif latest[0] != previous_run_id or latest[1] in ("queued", "paused"):
            return
        run = connection.execute("""
            INSERT INTO collection_runs (project_id, mode, adapter_version, created_at)
            VALUES (1, 'synthetic', ?, ?)
        """, (ADAPTER_VERSION, now))
        connection.execute("""
            INSERT INTO collection_jobs (run_id, state, updated_at)
            VALUES (?, 'queued', ?)
        """, (run.lastrowid, now))


def process_page(database: Path, run_id: int, checkpoint: int) -> None:
    now = datetime.now(UTC).isoformat()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("""
            SELECT run.adapter_version
            FROM collection_jobs AS job
            JOIN collection_runs AS run ON run.id = job.run_id
            WHERE job.run_id = ? AND job.state = 'queued' AND job.checkpoint = ?
        """, (run_id, checkpoint)).fetchone()
        if row is None:
            return
        if row[0] != ADAPTER_VERSION or not 0 <= checkpoint < len(SYNTHETIC_PAGES):
            raise RuntimeError("The saved demo checkpoint is unsupported.")
        connection.executemany("""
            INSERT INTO discovery_records (run_id, discovered_url, title_hint, page, discovered_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            (run_id, url, title, checkpoint, now)
            for url, title in SYNTHETIC_PAGES[checkpoint]
        ))
        next_checkpoint = checkpoint + 1
        state = "complete" if next_checkpoint == len(SYNTHETIC_PAGES) else "queued"
        connection.execute("""
            UPDATE collection_jobs SET checkpoint = ?, state = ?, updated_at = ?
            WHERE run_id = ?
        """, (next_checkpoint, state, now, run_id))


STATE_TRANSITIONS = {
    "pause": ("queued", "queued", "paused"),
    "resume": ("paused", "paused", "queued"),
    "cancel": ("queued", "paused", "cancelled"),
}


def change_rehearsal_state(database: Path, run_id: int, action: str, checkpoint: int) -> None:
    before, alternative, after = STATE_TRANSITIONS[action]
    with closing(connect(database)) as connection, connection:
        connection.execute("""
            UPDATE collection_jobs SET state = ?, updated_at = ?
            WHERE run_id = ? AND state IN (?, ?) AND checkpoint = ?
        """, (after, datetime.now(UTC).isoformat(), run_id, before, alternative, checkpoint))
