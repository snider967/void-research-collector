"""A diagnostics report for Vivian, with research content left out (F17).

The report holds only the app and schema versions, the system type, record
counts, settings, backup totals and the error log, which records where an error
happened and never what it said. No headline, link, text, note or file path is
included. The app never sends it: the researcher downloads it and decides
whether to pass it on.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import platform
import sys

from . import __version__
from .backup import list_backups, record_counts
from .database import schema_of
from .schedule import settings

ERROR_LINES = 50
PRIVATE_SETTINGS = ("last_screen",)  # names an article


def diagnostics_text(database: Path) -> str:
    lines = [
        "research-collector-diagnostics",
        f"Made: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"App version: {__version__}",
        f"Schema: {schema_of(database)}",
        f"System: {platform.system()} {platform.release()} {platform.machine()}; Python {sys.version.split()[0]}",
        "",
        "Records:",
        *(f"  {name}: {count}" for name, count in record_counts(database).items()),
        "",
        "Settings:",
        *(f"  {key}: {value}" for key, value in sorted(settings(database).items()) if key not in PRIVATE_SETTINGS),
    ]
    backups = list_backups(database)
    lines += ["", f"Backups: {len(backups)}" + (f", newest made {backups[0].created_at}" if backups else "")]
    log = database.parent / "logs" / "errors.log"
    errors = log.read_text(encoding="utf-8", errors="replace").splitlines()[-ERROR_LINES:] if log.exists() else []
    lines += ["", f"Error log (last {ERROR_LINES} lines; where each error happened, never what it said):",
              *(f"  {line}" for line in errors or ["(empty)"])]
    text = "\n".join(lines) + "\n"
    # Belt and braces: no folder path leaves the Mac, even if one ever reached the log.
    for folder, label in ((str(database.parent), "<data folder>"), (str(Path.home()), "~")):
        text = text.replace(folder, label)
    return text
