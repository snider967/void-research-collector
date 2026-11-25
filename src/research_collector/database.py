"""Transactional SQLite migrations for the local development database."""

from contextlib import closing
from pathlib import Path
import sqlite3

SCHEMA_VERSION = 2

SCHEMA_V1 = (
    """CREATE TABLE projects (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        timezone TEXT NOT NULL,
        CHECK (start_date <= end_date)
    )""",
    """CREATE TABLE sources (
        slug TEXT PRIMARY KEY NOT NULL,
        display_name TEXT NOT NULL,
        permission_state TEXT NOT NULL CHECK (permission_state = 'disabled')
    )""",
    """CREATE TABLE articles (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        collection_id TEXT NOT NULL,
        headline TEXT NOT NULL,
        synthetic INTEGER NOT NULL CHECK (synthetic = 1),
        UNIQUE (project_id, collection_id)
    )""",
)


SCHEMA_V2 = (
    """CREATE TABLE collection_runs (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        mode TEXT NOT NULL CHECK (mode = 'synthetic'),
        adapter_version TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE collection_jobs (
        run_id INTEGER PRIMARY KEY REFERENCES collection_runs(id),
        state TEXT NOT NULL CHECK (state IN ('queued', 'paused', 'complete', 'cancelled')),
        checkpoint INTEGER NOT NULL DEFAULT 0 CHECK (checkpoint >= 0),
        updated_at TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX collection_one_active_job
        ON collection_jobs ((1)) WHERE state IN ('queued', 'paused')""",
    """CREATE TABLE discovery_records (
        run_id INTEGER NOT NULL REFERENCES collection_jobs(run_id),
        discovered_url TEXT NOT NULL,
        title_hint TEXT NOT NULL,
        page INTEGER NOT NULL CHECK (page >= 0),
        discovered_at TEXT NOT NULL,
        PRIMARY KEY (run_id, page, discovered_url)
    )""",
)


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize(path: Path) -> None:
    with closing(connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version not in (0, 1):
            raise RuntimeError(f"Unsupported proof database schema {version}.")
        if version == 0:
            install_foundation(connection)
        for statement in SCHEMA_V2:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 2")


def install_foundation(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V1:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO projects VALUES (?, ?, ?, ?, ?)",
        (1, "New Brunswick research preset", "2023-01-01", "2026-12-31", "America/Moncton"),
    )
    connection.executemany(
        "INSERT INTO sources VALUES (?, ?, 'disabled')",
        (("cbc", "CBC News"), ("ctv", "CTV News"), ("global", "Global News")),
    )
    connection.execute(
        "INSERT INTO articles VALUES (?, ?, ?, ?, ?, 1)",
        (1, 1, "global", "DEMO-000001", "Synthetic sample article"),
    )


def read_foundation(path: Path) -> tuple[list[str], tuple[str, str]]:
    with closing(connect(path)) as connection:
        outlets = [
            row[0]
            for row in connection.execute("SELECT display_name FROM sources ORDER BY display_name")
        ]
        article = connection.execute(
            "SELECT collection_id, headline FROM articles WHERE synthetic = 1"
        ).fetchone()
        return outlets, article
