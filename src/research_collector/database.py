"""Initial, transactional SQLite migration and synthetic fixture."""

from contextlib import closing
from pathlib import Path
import sqlite3

SCHEMA_VERSION = 1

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
        if version != 0:
            raise RuntimeError(f"Unsupported proof database schema {version}.")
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
        connection.execute("PRAGMA user_version = 1")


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
