"""The app's error log: where an unexpected error happened, never what it said."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import traceback


def log_error(database: Path, error: Exception) -> None:
    """Record where an unexpected error happened, without any message text or research content."""
    try:
        folder = database.parent / "logs"
        folder.mkdir(mode=0o700, exist_ok=True)
        log = folder / "errors.log"
        if log.exists() and log.stat().st_size > 512_000:
            log.replace(folder / "errors.1.log")
        frames = " < ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(traceback.extract_tb(error.__traceback__)))
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {type(error).__name__} at {frames}\n")
    except OSError:
        pass
