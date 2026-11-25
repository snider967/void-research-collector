"""Coverage reporting derived from durable job records.

Statuses describe what a route did for a window. A finished pass never
means every article was found. See LIMITATION.
"""

from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .database import connect

LIMITATION = (
    "A completed pass means one route finished searching one period. "
    "It does not show that every article from that period was found."
)
STATUS_LABELS = {
    "not_run": "Not run",
    "in_progress": "In progress",
    "pass_complete": "Pass complete",
    "no_candidates": "No candidates found",
    "partial": "Partial",
    "restricted": "Restricted",
    "failed": "Failed",
}


@dataclass(frozen=True)
class CoverageCell:
    source_slug: str
    route_key: str
    month: str  # YYYY-MM
    status: str
    job_id: int | None


def study_months(start: date, end: date, today: date) -> list[str]:
    """Months from the study start to the earlier of the study end and today."""
    last = min(end, today)
    months = []
    year, month = start.year, start.month
    while (year, month) <= (last.year, last.month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def job_status(state: str, checkpoint: int, candidates: int) -> str:
    if state in ("queued", "running", "retry_wait", "paused"):
        return "in_progress"
    if state == "complete":
        return "pass_complete" if candidates else "no_candidates"
    if state == "cancelled":
        return "partial" if checkpoint else "not_run"
    return state  # restricted or failed


def coverage_matrix(database: Path, today: date) -> list[CoverageCell]:
    """One cell per publisher discovery route and study month, from the latest covering job."""
    with closing(connect(database)) as connection:
        start, end = connection.execute("SELECT start_date, end_date FROM projects WHERE id = 1").fetchone()
        routes = connection.execute(
            """SELECT route.id, route.source_slug, route.route_key FROM routes AS route
               JOIN sources AS source ON source.slug = route.source_slug
               WHERE route.kind = 'discovery' AND source.kind = 'publisher'
               ORDER BY source.display_name, route.id"""
        ).fetchall()
        jobs = connection.execute(
            """SELECT job.id, job.route_id, job.window_start, job.window_end, job.state, job.checkpoint,
                      COUNT(DISTINCT record.normalized_url)
               FROM collection_jobs AS job
               LEFT JOIN discovery_records AS record ON record.job_id = job.id
               WHERE job.window_start IS NOT NULL AND job.window_end IS NOT NULL
               GROUP BY job.id ORDER BY job.id"""
        ).fetchall()
    months = study_months(date.fromisoformat(start), date.fromisoformat(end), today)
    cells = []
    for route_id, slug, key in routes:
        route_jobs = [job for job in jobs if job[1] == route_id]
        for month in months:
            first = f"{month}-01"
            last = _month_end(month)
            covering = [job for job in route_jobs if job[2] <= first and job[3] >= last]
            if covering:
                job = covering[-1]
                cells.append(CoverageCell(slug, key, month, job_status(job[4], job[5], job[6]), job[0]))
            else:
                cells.append(CoverageCell(slug, key, month, "not_run", None))
    return cells


def _month_end(month: str) -> str:
    year, number = map(int, month.split("-"))
    following = date(year + 1, 1, 1) if number == 12 else date(year, number + 1, 1)
    return date.fromordinal(following.toordinal() - 1).isoformat()


def route_status_counts(cells: Iterable[CoverageCell]) -> dict[tuple[str, str], dict[str, int]]:
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for cell in cells:
        bucket = counts.setdefault((cell.source_slug, cell.route_key), {})
        bucket[cell.status] = bucket.get(cell.status, 0) + 1
    return counts


@dataclass(frozen=True)
class ReferenceItem:
    """An independently identified article used to check discovery."""

    outlet: str
    year: int
    normalized_url: str
    eligible: bool  # False for negative controls
    testable: bool = True  # False when the check itself could not run


@dataclass
class SensitivityRow:
    outlet: str
    year: int
    denominator: int = 0
    found: int = 0
    missed: list[str] = field(default_factory=list)
    untestable: int = 0
    negative_controls: int = 0

    @property
    def sensitivity(self) -> float | None:
        return self.found / self.denominator if self.denominator else None


def reference_sensitivity(
    items: Iterable[ReferenceItem], discovered: Iterable[str],
) -> dict[tuple[str, int], SensitivityRow]:
    """Reference-set sensitivity by outlet and year. This is not population recall.

    Untestable items and negative controls are reported separately and never
    enter the denominator.
    """
    found_urls = set(discovered)
    rows: dict[tuple[str, int], SensitivityRow] = {}
    for item in items:
        row = rows.setdefault((item.outlet, item.year), SensitivityRow(item.outlet, item.year))
        if not item.eligible:
            row.negative_controls += 1
        elif not item.testable:
            row.untestable += 1
        else:
            row.denominator += 1
            if item.normalized_url in found_urls:
                row.found += 1
            else:
                row.missed.append(item.normalized_url)
    return rows
