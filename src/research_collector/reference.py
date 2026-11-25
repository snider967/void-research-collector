"""Independent reference list: read the researcher's CSV and check it.

The reference list is a set of articles the researcher found without the
app (for example through library databases or by browsing an outlet). It is
used to measure how many of those articles discovery also found, by outlet
and year. That is reference-set sensitivity, not proof that discovery found
every article.

The filled list is research data. It stays on the researcher's computer and
never goes into Git, CI, test fixtures or any outside service.

Columns are described in docs/sources/REFERENCE_SET.md. The loader reports
every problem with its line number and never guesses a value. Rows with
problems are left out of the results and listed for the researcher to fix.
"""

from contextlib import closing
import csv
from dataclasses import dataclass, field
from datetime import date
import io
from pathlib import Path
import sqlite3

from .coverage import ReferenceItem
from .database import connect
from .urls import InvalidUrl, normalize_url

REQUIRED_COLUMNS = (
    "ref_id", "outlet", "url", "headline", "publication_date", "section", "how_found",
    "found_on", "found_by", "expected_eligible", "text_accessible", "notes",
)
OPTIONAL_COLUMNS = ("gender_terms_seen", "education_terms_seen", "duplicate_of")
TEMPLATE_COLUMNS = REQUIRED_COLUMNS + OPTIONAL_COLUMNS

SECTIONS = ("regional", "national", "unknown")
ELIGIBLE = {"yes": True, "no": False, "unsure": None}
ACCESSIBLE = ("yes", "no", "unknown")
MAX_FILE_BYTES = 5_000_000
MAX_ROWS = 10_000
MAX_FIELD = 2_000


class ReferenceFileError(ValueError):
    """The whole file cannot be read. Nothing was loaded."""


@dataclass(frozen=True)
class ReferenceRow:
    line: int
    ref_id: str
    source_slug: str
    outlet: str
    url: str
    normalized_url: str
    publication_date: date
    section: str
    expected_eligible: bool | None  # None means unsure
    text_accessible: str
    duplicate_of: str


@dataclass(frozen=True)
class RowProblem:
    line: int
    ref_id: str
    message: str


@dataclass
class ReferenceLoad:
    rows: list[ReferenceRow] = field(default_factory=list)
    problems: list[RowProblem] = field(default_factory=list)

    @property
    def items(self) -> list[ReferenceItem]:
        """Rows marked yes (eligible) or no (negative control). Unsure and duplicate rows are left out."""
        return [
            ReferenceItem(row.outlet, row.publication_date.year, row.normalized_url, row.expected_eligible)
            for row in self.rows
            if row.expected_eligible is not None and not row.duplicate_of
        ]

    @property
    def unsure(self) -> list[ReferenceRow]:
        return [row for row in self.rows if row.expected_eligible is None and not row.duplicate_of]

    @property
    def duplicates(self) -> list[ReferenceRow]:
        return [row for row in self.rows if row.duplicate_of]


@dataclass(frozen=True)
class Outlet:
    slug: str
    name: str
    hosts: frozenset[str]


def template_csv() -> str:
    """A blank template with the header row only."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(TEMPLATE_COLUMNS)
    return buffer.getvalue()


def publisher_outlets(connection: sqlite3.Connection) -> list[Outlet]:
    sources = connection.execute(
        "SELECT slug, display_name FROM sources WHERE kind = 'publisher' ORDER BY display_name"
    ).fetchall()
    return [
        Outlet(slug, name, frozenset(
            host for (host,) in connection.execute("SELECT host FROM source_hosts WHERE source_slug = ?", (slug,))
        ))
        for slug, name in sources
    ]


def load_reference_csv(database: Path, path: Path) -> ReferenceLoad:
    """Read and check a reference list against this project's outlets and study period."""
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ReferenceFileError("The file is larger than 5 MB. Split it or remove unused columns.")
    with closing(connect(database)) as connection:
        outlets = publisher_outlets(connection)
        start, end = connection.execute("SELECT start_date, end_date FROM projects WHERE id = 1").fetchone()
    return parse_reference_csv(path.read_bytes(), outlets, date.fromisoformat(start), date.fromisoformat(end))


def parse_reference_csv(data: bytes, outlets: list[Outlet], start: date, end: date) -> ReferenceLoad:
    try:
        text = data.decode("utf-8-sig")  # spreadsheet apps often add a byte-order mark
    except UnicodeDecodeError as error:
        raise ReferenceFileError(
            "The file is not saved as UTF-8. In your spreadsheet app, export as \"CSV UTF-8\"."
        ) from error
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = [name.strip().lower() for name in (reader.fieldnames or [])]
    missing = [name for name in REQUIRED_COLUMNS if name not in header]
    if missing:
        raise ReferenceFileError(f"Missing columns: {', '.join(missing)}. Start from the template.")
    if len(set(header)) != len(header):
        raise ReferenceFileError("A column name appears twice. Each column must appear once.")
    reader.fieldnames = header

    by_name = {}
    for outlet in outlets:
        by_name[outlet.slug.lower()] = outlet
        by_name[outlet.name.lower()] = outlet
    result = ReferenceLoad()
    seen_ids: dict[str, int] = {}
    seen_urls: dict[str, str] = {}
    try:
        for index, raw in enumerate(reader):
            line = index + 2  # line 1 is the header
            if index >= MAX_ROWS:
                raise ReferenceFileError(f"The file has more than {MAX_ROWS:,} rows.")
            if raw.get(None):
                result.problems.append(RowProblem(line, "", "This row has more cells than the header."))
                continue
            values = {name: (raw.get(name) or "").strip() for name in TEMPLATE_COLUMNS}
            if not any(values.values()):
                continue  # blank rows are ignored
            problem = _check(values, line, by_name, start, end, seen_ids, seen_urls)
            if isinstance(problem, str):
                result.problems.append(RowProblem(line, values["ref_id"], problem))
            else:
                result.rows.append(problem)
    except csv.Error as error:
        raise ReferenceFileError(f"The file could not be read as CSV near line {reader.line_num}.") from error

    ids = {row.ref_id for row in result.rows}
    for row in result.rows:
        if row.duplicate_of and row.duplicate_of not in ids:
            result.problems.append(RowProblem(
                row.line, row.ref_id, f"duplicate_of names {row.duplicate_of}, which is not a row in this file.",
            ))
    return result


def _check(values, line, by_name, start, end, seen_ids, seen_urls):
    if any(len(value) > MAX_FIELD for value in values.values()):
        return f"A cell is longer than {MAX_FIELD:,} characters."
    ref_id = values["ref_id"]
    if not ref_id:
        return "ref_id is empty. Give every row its own ID, such as R001."
    if ref_id in seen_ids:
        return f"ref_id {ref_id} is also used on line {seen_ids[ref_id]}."
    seen_ids[ref_id] = line

    outlet = by_name.get(values["outlet"].lower())
    if outlet is None:
        names = ", ".join(sorted({o.name for o in by_name.values()}))
        return f"Outlet \"{values['outlet']}\" is not one of: {names}."
    try:
        normalized = normalize_url(values["url"], outlet.hosts)
    except InvalidUrl as error:
        return f"url: {error} Check that the outlet column matches the link."

    try:
        published = date.fromisoformat(values["publication_date"])
        if len(values["publication_date"]) != 10:
            raise ValueError
    except ValueError:
        return "publication_date must be written as YYYY-MM-DD, for example 2024-03-07."

    section = values["section"].lower()
    if section not in SECTIONS:
        return f"section must be one of: {', '.join(SECTIONS)}."
    eligible_text = values["expected_eligible"].lower()
    if eligible_text not in ELIGIBLE:
        return "expected_eligible must be yes, no or unsure."
    eligible = ELIGIBLE[eligible_text]
    accessible = values["text_accessible"].lower()
    if accessible not in ACCESSIBLE:
        return f"text_accessible must be one of: {', '.join(ACCESSIBLE)}."
    if eligible is True and not (start <= published <= end):
        return (f"Marked eligible but published outside the study period "
                f"({start.isoformat()} to {end.isoformat()}). Check the date, or mark it no or unsure.")
    if values["found_on"]:
        try:
            date.fromisoformat(values["found_on"])
        except ValueError:
            return "found_on must be written as YYYY-MM-DD, or left empty."

    duplicate_of = values["duplicate_of"]
    if duplicate_of == ref_id:
        return "duplicate_of cannot name the row itself."
    if normalized in seen_urls and not duplicate_of:
        return (f"Same article address as {seen_urls[normalized]}. "
                f"If it is a second copy, put {seen_urls[normalized]} in duplicate_of.")
    seen_urls.setdefault(normalized, ref_id)

    return ReferenceRow(
        line, ref_id, outlet.slug, outlet.name, values["url"], normalized, published, section,
        eligible, accessible, duplicate_of,
    )


def discovered_urls(connection: sqlite3.Connection) -> set[str]:
    """Normalized addresses that discovery found. Manual entries do not count as found."""
    return {url for (url,) in connection.execute("SELECT DISTINCT normalized_url FROM discovery_records")}
