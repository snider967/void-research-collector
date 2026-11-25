"""Bulk import of hand-found article links, with a preview before saving.

Links come from a CSV file (columns ``outlet``, ``url`` and optional
``title``) or from pasted text with one link per line for a chosen source.
The preview runs the same save code as a single link inside a transaction
and then rolls it back, so what the preview shows is what saving does,
except that collection IDs are only given out on save.

Saving a link never downloads the article. Rows with problems are listed by
line and never guessed at.
"""

from contextlib import closing
import csv
from dataclasses import dataclass
import io
from pathlib import Path
import sqlite3

from .articles import ImportResult, save_manual_url
from .database import connect, utc_now

MAX_FILE_BYTES = 5_000_000
MAX_ROWS = 2_000
TITLE_COLUMNS = ("title", "headline")


class LinkFileError(ValueError):
    """The whole input cannot be read. Nothing was checked or saved."""


@dataclass(frozen=True)
class LinkRow:
    line: int
    source_slug: str  # empty when the outlet name did not match a source
    outlet: str  # as written by the researcher
    url: str
    title: str


@dataclass(frozen=True)
class LinkOutcome:
    row: LinkRow
    status: str  # new, already_saved, repeated, blocked, problem
    message: str
    collection_id: str | None = None


STATUS_LABELS = {
    "new": "Will be saved",
    "already_saved": "Already saved",
    "repeated": "Repeats an earlier line",
    "blocked": "Not permitted",
    "problem": "Needs fixing",
}
SAVED_LABELS = {**STATUS_LABELS, "new": "Saved"}


def source_lookup(connection: sqlite3.Connection) -> dict[str, str]:
    """Map lower-cased slugs and display names to source slugs."""
    lookup = {}
    for slug, name in connection.execute("SELECT slug, display_name FROM sources"):
        lookup[slug.lower()] = slug
        lookup[name.lower()] = slug
    return lookup


def parse_link_csv(data: bytes, lookup: dict[str, str]) -> list[LinkRow]:
    if len(data) > MAX_FILE_BYTES:
        raise LinkFileError("The file is larger than 5 MB. Split it into smaller files.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise LinkFileError(
            "The file is not saved as UTF-8. In your spreadsheet app, export as \"CSV UTF-8\"."
        ) from error
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = [name.strip().lower() for name in (reader.fieldnames or [])]
    missing = [name for name in ("outlet", "url") if name not in header]
    if missing:
        raise LinkFileError(
            f"Missing columns: {', '.join(missing)}. The first row needs outlet and url, and may have title."
        )
    if len(set(header)) != len(header):
        raise LinkFileError("A column name appears twice. Each column must appear once.")
    reader.fieldnames = header
    title_column = next((name for name in TITLE_COLUMNS if name in header), None)
    rows = []
    try:
        for index, raw in enumerate(reader):
            line = index + 2
            if len(rows) >= MAX_ROWS:
                raise LinkFileError(f"The file has more than {MAX_ROWS:,} links. Split it into smaller files.")
            outlet = (raw.get("outlet") or "").strip()
            url = (raw.get("url") or "").strip()
            title = (raw.get(title_column) or "").strip() if title_column else ""
            if not outlet and not url and not title:
                continue
            rows.append(LinkRow(line, lookup.get(outlet.lower(), ""), outlet, url, title))
    except csv.Error as error:
        raise LinkFileError(f"The file could not be read as CSV near line {reader.line_num}.") from error
    return rows


def parse_pasted_links(text: str, source_slug: str, outlet: str) -> list[LinkRow]:
    rows = []
    for index, value in enumerate(text.splitlines()):
        url = value.strip()
        if not url:
            continue
        if len(rows) >= MAX_ROWS:
            raise LinkFileError(f"There are more than {MAX_ROWS:,} links. Add them in smaller groups.")
        rows.append(LinkRow(index + 1, source_slug, outlet, url, ""))
    return rows


def _apply(connection: sqlite3.Connection, rows: list[LinkRow], now: str) -> list[LinkOutcome]:
    outcomes = []
    created: set[str] = set()
    for row in rows:
        if not row.source_slug:
            outcomes.append(LinkOutcome(row, "problem", f"Outlet \"{row.outlet}\" is not one of the study sources."))
            continue
        if not row.url:
            outcomes.append(LinkOutcome(row, "problem", "The url cell is empty."))
            continue
        result: ImportResult = save_manual_url(connection, row.source_slug, row.url, row.title or None, now)
        if result.status == "added":
            created.add(result.collection_id)
            outcomes.append(LinkOutcome(row, "new", result.message, result.collection_id))
        elif result.status == "duplicate" and result.collection_id in created:
            outcomes.append(LinkOutcome(row, "repeated", "The same link appears on an earlier line.", result.collection_id))
        elif result.status == "duplicate":
            outcomes.append(LinkOutcome(row, "already_saved", result.message, result.collection_id))
        elif result.status == "blocked":
            outcomes.append(LinkOutcome(row, "blocked", result.message))
        else:
            outcomes.append(LinkOutcome(row, "problem", result.message.removesuffix(" Nothing was saved.")))
    return outcomes


def preview_links(database: Path, rows: list[LinkRow]) -> list[LinkOutcome]:
    """What saving would do. Nothing is written."""
    with closing(connect(database)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            outcomes = _apply(connection, rows, utc_now())
        finally:
            connection.rollback()
    return [
        LinkOutcome(o.row, o.status, "Will be saved. Its text will not be downloaded.", None)
        if o.status == "new" else
        LinkOutcome(o.row, o.status, o.message, None if o.status == "repeated" else o.collection_id)
        for o in outcomes
    ]


def save_links(database: Path, rows: list[LinkRow]) -> list[LinkOutcome]:
    """Save every row that can be saved, in one transaction. Problem rows are skipped."""
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        return _apply(connection, rows, utc_now())


def count_by_status(outcomes: list[LinkOutcome]) -> dict[str, int]:
    counts = {status: 0 for status in STATUS_LABELS}
    for outcome in outcomes:
        counts[outcome.status] += 1
    return counts
