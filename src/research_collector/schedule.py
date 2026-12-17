"""Settings, the opt-in daily pass, and catch-up after the app was closed.

Nothing runs while the app is closed or the Mac is asleep. Manual is the
default. When the daily schedule is on, the app runs one pass at the chosen
time while it is open. If the time passed while the app was closed or the Mac
was asleep, it runs one catch-up pass when the app next opens or wakes, never
one per missed day, and says so on the Overview page.

A pass checks every saved article against the criteria and looks for
duplicates. It never makes a screening decision, and it never searches for new
articles: collection runs only after Void presses Start on Collect.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
import re
import threading

from . import appearance
from .backup import MAINTENANCE, BackupError, ensure_daily_backup
from .database import connect, utc_now
from .errorlog import log_error

DEFAULTS = {"schedule": "manual", "schedule_time": "09:00", "auto_backup": "on", "onboarding": "show",
            "last_screen": "", **appearance.DEFAULTS}
CHOICES = {"schedule": ("manual", "daily"), "auto_backup": ("on", "off"), "onboarding": ("show", "hide"),
           **appearance.CHOICES}
TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
LAST_SCREEN = re.compile(r"(|[a-z_]{1,20}(:[A-Z]{2,5}-[0-9]{6})?)")  # the last Screen queue and article


def settings(database: Path) -> dict[str, str]:
    values = dict(DEFAULTS)
    with closing(connect(database)) as connection:
        values.update(connection.execute("SELECT key, value FROM settings").fetchall())
    return values


def setting_changed_at(database: Path, key: str) -> str | None:
    with closing(connect(database)) as connection:
        row = connection.execute("SELECT updated_at FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(database: Path, key: str, value: str, now: datetime | None = None) -> bool:
    """Save one setting. Returns False when the value was already set."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown setting {key}")
    if key in CHOICES and value not in CHOICES[key] or key == "schedule_time" and not TIME.fullmatch(value) \
            or key == "last_screen" and not LAST_SCREEN.fullmatch(value):
        raise ValueError(f"invalid value for {key}")
    if settings(database)[key] == value:
        return False
    stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, stamp))
    return True


def last_due(now: datetime, at: str) -> datetime:
    """The most recent scheduled moment at or before now, in the Mac's local time."""
    local = now.astimezone()
    hour, minute = map(int, at.split(":"))
    # A naive time made aware with astimezone() takes that day's own offset, so
    # yesterday's time is right across a daylight-saving change.
    due = datetime.combine(local.date(), time(hour, minute)).astimezone()
    if due > local:
        due = datetime.combine(local.date() - timedelta(days=1), time(hour, minute)).astimezone()
    return due


@dataclass
class Pass:
    id: int
    trigger: str
    due_at: str | None
    started_at: str
    finished_at: str | None
    outcome: str | None
    summary: str | None


@dataclass
class ScheduleStatus:
    mode: str
    at: str
    last: Pass | None
    missed: datetime | None
    next_due: datetime | None


def passes(database: Path, limit: int = 10) -> list[Pass]:
    with closing(connect(database)) as connection:
        return [Pass(*row) for row in connection.execute(
            "SELECT id, trigger, due_at, started_at, finished_at, outcome, summary FROM scheduled_passes "
            "ORDER BY id DESC LIMIT ?", (limit,))]


def status(database: Path, now: datetime | None = None) -> ScheduleStatus:
    now = now or datetime.now(UTC)
    values = settings(database)
    recent = passes(database, 1)
    last = recent[0] if recent else None
    if values["schedule"] != "daily":
        return ScheduleStatus("manual", values["schedule_time"], last, None, None)
    due = last_due(now, values["schedule_time"])
    next_due = due + timedelta(days=1)
    enabled = setting_changed_at(database, "schedule")
    missed = due
    if enabled and datetime.fromisoformat(enabled) > due:
        missed = None  # the schedule was turned on after that time
    with closing(connect(database)) as connection:
        if connection.execute("SELECT 1 FROM scheduled_passes WHERE started_at >= ? AND trigger != 'manual'",
                              (due.astimezone(UTC).isoformat(timespec="microseconds"),)).fetchone():
            missed = None
    return ScheduleStatus("daily", values["schedule_time"], last, missed, next_due)


def run_pass(database: Path, trigger: str, due_at: datetime | None = None) -> Pass:
    from .research.assessment import assess_all
    from .research.duplicates import detect_duplicates

    with MAINTENANCE:
        with closing(connect(database)) as connection, connection:
            pass_id = connection.execute(
                "INSERT INTO scheduled_passes (trigger, due_at, started_at) VALUES (?, ?, ?)",
                (trigger, due_at.astimezone(UTC).isoformat(timespec="microseconds") if due_at else None, utc_now()),
            ).lastrowid
        try:
            results = assess_all(database)
            report = detect_duplicates(database)
            new = sum(1 for r in results if r.created)
            summary = (f"Checked {len(results)} article{'' if len(results) == 1 else 's'}; {new} had new results. "
                       f"{report.near_proposed} possible near cop{'y' if report.near_proposed == 1 else 'ies'} found. "
                       + (f"{report.exact_proposed} exact cop{'y has' if report.exact_proposed == 1 else 'ies have'} "
                          "dates far apart and need a check on Duplicates. " if report.exact_proposed else "") +
                       "A pass does not search for new articles; that happens only when you press Start on Collect. "
                       "No decisions were made.")
            outcome = "complete"
        except Exception as error:  # the row must always be closed, or the pass shows as running forever
            log_error(database, error)
            summary, outcome = ("The pass stopped because of an unexpected problem. Saved work is unchanged; "
                                "the details are in the error log."), "failed"
        with closing(connect(database)) as connection, connection:
            connection.execute("UPDATE scheduled_passes SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
                               (utc_now(), outcome, summary, pass_id))
    return passes(database, 1)[0]


def tick(database: Path, now: datetime | None = None, *, launch: bool = False) -> Pass | None:
    """One scheduler step: today's automatic backup, then the daily pass if it is due."""
    now = now or datetime.now(UTC)
    if settings(database)["auto_backup"] == "on":
        try:
            ensure_daily_backup(database, now)
        except BackupError as error:
            log_error(database, error)  # shown on the Backups page as "no backup today"; the pass still runs
    current = status(database, now)
    if current.missed is None:
        return None
    late = launch or now - current.missed > timedelta(minutes=5)
    return run_pass(database, "catch_up" if late else "scheduled", current.missed)


class Scheduler(threading.Thread):
    """Runs tick once a minute while the app is open. Stops when the app quits."""

    def __init__(self, database: Path, interval: float = 60) -> None:
        super().__init__(name="research-collector-scheduler", daemon=True)
        self.database = database
        self.interval = interval
        self.stopping = threading.Event()

    def run(self) -> None:
        launch = True
        while True:
            try:
                tick(self.database, launch=launch)
            except Exception as error:  # never let a background failure stop the app
                log_error(self.database, error)
            launch = False
            if self.stopping.wait(self.interval):
                return

    def stop(self) -> None:
        self.stopping.set()
