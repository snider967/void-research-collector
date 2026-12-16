"""Live collection: per-route switches, and (below) the background collector.

Each approved live route has its own switch, off in a new install
(condition 7 of the December 15 decision). A route runs only when it is
approved in schema 11, its permissions are recorded as permitted, and its
switch is on. Switching it off stops a queued job at its next step.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

from .database import LIVE_ROUTE_APPROVALS, connect, iso


def switch_key(source_slug: str, route_key: str) -> str:
    return f"live:{source_slug}:{route_key}"


def set_live_route(database: Path, source_slug: str, route_key: str, on: bool, now: datetime | None = None) -> None:
    if (source_slug, route_key) not in LIVE_ROUTE_APPROVALS:
        raise LookupError("only approved live routes have a switch")
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (switch_key(source_slug, route_key), "on" if on else "off", iso(now or datetime.now(UTC))),
        )


def live_route_on(connection: sqlite3.Connection, source_slug: str, route_key: str) -> bool:
    if (source_slug, route_key) not in LIVE_ROUTE_APPROVALS:
        return False
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (switch_key(source_slug, route_key),)).fetchone()
    return row is not None and row[0] == "on"


DOWNLOAD_SCOPES = ("nb_likely", "all")
SCOPE_KEY = "live:download_scope"


def set_download_scope(database: Path, scope: str, now: datetime | None = None) -> None:
    """nb_likely: download New Brunswick likely links only (the default). all: other articles too. Never videos."""
    if scope not in DOWNLOAD_SCOPES:
        raise ValueError("unknown download scope")
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (SCOPE_KEY, scope, iso(now or datetime.now(UTC))),
        )


def download_tiers(connection: sqlite3.Connection) -> tuple[int, ...]:
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (SCOPE_KEY,)).fetchone()
    return (0, 1) if row and row[0] == "all" else (0,)
