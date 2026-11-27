"""HTML for the link import, reference list and retrieval screens.

Rendering only. The request handler in web.py reads the database and the
in-memory screen state and passes plain values here. Every value from the
researcher or the database is escaped.
"""

from dataclasses import dataclass, field
from html import escape

from .coverage import SensitivityRow
from .link_import import SAVED_LABELS, STATUS_LABELS, LinkOutcome, count_by_status
from .reference import ReferenceLoad

PREVIEW_ROWS_SHOWN = 300


def _hidden(name: str, value: object) -> str:
    return f'<input type="hidden" name="{name}" value="{escape(str(value))}">'


def _notice(text: str | None) -> str:
    return f"<p role='status'><strong>{escape(text)}</strong></p>" if text else ""


def _outcome_table(outcomes: list[LinkOutcome], labels: dict[str, str], caption: str) -> str:
    # Rows that need attention come first, so they are not lost below many good rows.
    order = {"problem": 0, "blocked": 1, "repeated": 2, "already_saved": 3, "new": 4}
    shown = sorted(outcomes, key=lambda o: (order[o.status], o.row.line))[:PREVIEW_ROWS_SHOWN]
    rows = "".join(
        f"<tr><td>{o.row.line}</td><td>{escape(o.row.outlet)}</td>"
        f"<td class='wrap'>{escape(o.row.url)}</td><td>{escape(labels[o.status])}</td>"
        f"<td>{escape(o.message)}</td></tr>"
        for o in shown
    )
    more = (
        f"<p>Showing {PREVIEW_ROWS_SHOWN} of {len(outcomes)} lines, problems first.</p>"
        if len(outcomes) > PREVIEW_ROWS_SHOWN else ""
    )
    return (
        f"<div class='table-wrap'><table><caption>{escape(caption)}</caption><thead><tr><th scope='col'>Line</th>"
        "<th scope='col'>Outlet</th><th scope='col'>Link</th><th scope='col'>Result</th>"
        f"<th scope='col'>Details</th></tr></thead><tbody>{rows}</tbody></table></div>{more}"
    )


def _summary(counts: dict[str, int], labels: dict[str, str]) -> str:
    parts = [f"{labels[status]}: {count}" for status, count in counts.items() if count]
    return "<p>" + escape(" · ".join(parts) or "No links found.") + "</p>"


@dataclass
class LinkPreview:
    token: str
    origin: str  # a description such as "links.csv" or "pasted links for CBC News"
    rows: list
    outcomes: list[LinkOutcome]


def bulk_links_panel(
    csrf: str, sources: list[tuple[str, str]], preview: LinkPreview | None,
    saved: list[LinkOutcome] | None, notice: str | None,
) -> str:
    options = "".join(f'<option value="{escape(s)}">{escape(n)}</option>' for s, n in sources)
    body = _notice(notice)
    if preview is not None:
        counts = count_by_status(preview.outcomes)
        save_button = (
            f'<button type="submit" name="action" value="save">Save {counts["new"]} '
            f'link{"" if counts["new"] == 1 else "s"}</button>'
            if counts["new"] else ""
        )
        body += f"""<h3>Check before saving: {escape(preview.origin)}</h3>
<p>Nothing has been saved yet.{" Lines that need fixing will be skipped. You can fix them and add them later." if counts["problem"] else ""}</p>
{_summary(counts, STATUS_LABELS)}
<form action="/links/confirm" method="post">{_hidden("csrf", csrf)}{_hidden("token", preview.token)}
{save_button}<button type="submit" name="action" value="discard" class="secondary">Cancel, save nothing</button></form>
{_outcome_table(preview.outcomes, STATUS_LABELS, "What saving will do, line by line (lines that need fixing are listed first)")}"""
    elif saved is not None:
        body += f"""<h3>Links saved</h3>{_summary(count_by_status(saved), SAVED_LABELS)}
{_outcome_table(saved, SAVED_LABELS, "What was saved, line by line")}"""
    body += f"""<h3>Add links from a file</h3>
<p>Use a CSV file whose first row has the columns <code>outlet</code>, <code>url</code> and, if you like,
<code>title</code>. The reference list template also works. You will see a check of every line before anything is saved.</p>
<form action="/links/preview" method="post" enctype="multipart/form-data">{_hidden("csrf", csrf)}
{_hidden("source", "")}{_hidden("links", "")}
<p><label for="links-file">CSV file</label><br><input id="links-file" name="file" type="file" accept=".csv,text/csv" required></p>
<button type="submit">Check file</button></form>
<h3>Paste several links</h3>
<form action="/links/preview" method="post" enctype="multipart/form-data">{_hidden("csrf", csrf)}
<p><label for="paste-source">Source</label><br><select id="paste-source" name="source">{options}</select></p>
<p><label for="paste-links">Links, one per line</label><br>
<textarea id="paste-links" name="links" rows="6" cols="60" required></textarea></p>
<input type="file" name="file" hidden>
<button type="submit">Check links</button></form>"""
    return f"""<section id="bulk-links" aria-labelledby="bulk-links-title">
<h2 id="bulk-links-title">Add many links</h2>
<p>Saving links does not download the articles.</p>
{body}</section>"""


@dataclass
class ReferenceCheck:
    filename: str
    load: ReferenceLoad
    sensitivity: dict[tuple[str, int], SensitivityRow] = field(default_factory=dict)
    publisher_discovery: int = 0  # discovery records from publisher routes


def _sensitivity_table(check: ReferenceCheck) -> str:
    rows = sorted(check.sensitivity.values(), key=lambda r: (r.outlet, r.year))
    body = []
    for row in rows:
        missed = (
            "<details><summary>Show missed links</summary><ul>"
            + "".join(f"<li class='wrap'>{escape(url)}</li>" for url in row.missed)
            + "</ul></details>"
            if row.missed else ""
        )
        body.append(
            f"<tr><td>{escape(row.outlet)}</td><td>{row.year}</td>"
            f"<td>{row.found} of {row.denominator}</td><td>{len(row.missed)}{missed}</td>"
            f"<td>{row.negative_controls}</td></tr>"
        )
    found = sum(r.found for r in rows)
    total = sum(r.denominator for r in rows)
    overall = (
        f"{found} of {total} ({found / total:.0%}). The target is 95% or more across all outlets together."
        if total else "No articles marked yes could be checked."
    )
    return f"""<div class='table-wrap'><table><caption>Found by the app's search, by outlet and year</caption>
<thead><tr><th scope="col">Outlet</th><th scope="col">Year</th><th scope="col">Found</th>
<th scope="col">Missed</th><th scope="col">Expected not to qualify</th></tr></thead>
<tbody>{"".join(body)}</tbody></table></div>
<p><strong>Overall:</strong> {escape(overall)}</p>
<p>Each outlet shows plain counts, because with about 10 articles one miss moves a percentage by 10 points.
Every miss will be investigated. This measures the search against your list. It does not show that every article was found.</p>"""


def reference_panel(csrf: str, check: ReferenceCheck | None, error: str | None) -> str:
    body = ""
    if error:
        body += f"<p role='alert'><strong>{escape(error)}</strong> Nothing was loaded.</p>"
    if check is not None:
        load = check.load
        problems = "".join(
            f"<tr><td>{p.line}</td><td>{escape(p.ref_id)}</td><td>{escape(p.message)}</td></tr>"
            for p in sorted(load.problems, key=lambda p: p.line)
        )
        problem_table = (
            "<div class='table-wrap'><table><caption>Rows to fix. They are left out until corrected.</caption><thead><tr>"
            "<th scope='col'>Row</th><th scope='col'>ref_id</th><th scope='col'>Problem</th></tr></thead>"
            f"<tbody>{problems}</tbody></table></div>"
            if load.problems else "<p>Every row passed the checks.</p>"
        )
        eligible = sum(1 for item in load.items if item.eligible)
        controls = sum(1 for item in load.items if not item.eligible)
        waiting = (
            "<p><strong>The app has not searched the publishers' websites yet</strong>, because that waits on the "
            "copyright librarian's reply. Until then every article on your list shows as missed. "
            "This screen is for checking that the list is ready.</p>"
            if not check.publisher_discovery else ""
        )
        body += f"""<h3>Checked: {escape(check.filename)}</h3>
<p>{len(load.rows) + len(load.problems)} rows read · {eligible} expected to qualify · {controls} expected not to qualify ·
{len(load.unsure)} unsure (counted separately) · {len(load.duplicates)} second copies · {len(load.problems)} to fix</p>
{problem_table}{waiting}{_sensitivity_table(check)}
<form action="/reference/clear" method="post">{_hidden("csrf", csrf)}
<button type="submit" class="secondary">Clear these results</button></form>"""
    return f"""<section id="reference" aria-labelledby="reference-title">
<h2 id="reference-title">Reference list check</h2>
<p>Load the list of articles you found yourself, without the app. The app checks every row and compares it with what its search found.</p>
<p><a href="/reference/template.csv" download="reference-set-template.csv">Download the blank template</a></p>
{body}
<form action="/reference/check" method="post" enctype="multipart/form-data">{_hidden("csrf", csrf)}
<p><label for="reference-file">Reference list (CSV UTF-8)</label><br>
<input id="reference-file" name="file" type="file" accept=".csv,text/csv" required></p>
<button type="submit">Check list</button></form>
<p>The app reads the file but does not keep a copy. The results stay on screen until you clear them or quit.</p>
</section>"""


@dataclass(frozen=True)
class RetrievalRoute:
    source_slug: str
    source_name: str
    description: str
    permitted: bool
    job_id: int  # 0 when the route has no job yet
    state: str | None
    checkpoint: int
    attempts: int
    next_attempt_at: str | None
    detail: str | None
    counts: dict[str, int]


RETRIEVAL_LABELS = {
    "queued": ("Ready for the next article", (("next", "Download next article"), ("pause", "Pause"), ("cancel", "Cancel"))),
    "running": ("Downloading an article", (("pause", "Pause"), ("cancel", "Cancel"))),
    "retry_wait": ("Waiting to retry after a temporary problem",
                   (("next", "Try now if the wait is over"), ("pause", "Pause"), ("cancel", "Cancel"))),
    "paused": ("Paused", (("resume", "Resume"), ("cancel", "Cancel"))),
    "complete": ("Finished: every waiting article was tried", (("start", "Start again"),)),
    "cancelled": ("Cancelled", (("start", "Start again"),)),
    "failed": ("Stopped after a problem", (("retry", "Try again"), ("start", "Start again"))),
    "restricted": ("Stopped: permission needed", (("retry", "Check again"), ("start", "Start again"))),
}


def retrieval_panel(csrf: str, routes: list[RetrievalRoute], notice: str | None) -> str:
    blocks = []
    for route in routes:
        counts = " · ".join(f"{label}: {count}" for label, count in sorted(route.counts.items())) or "No articles yet"
        if not route.permitted:
            blocks.append(
                f"<h3 id='retrieval-{escape(route.source_slug)}'>{escape(route.source_name)}</h3>"
                f"<p>{escape(route.description)}</p>"
                "<p>Downloading is off until the copyright librarian's guidance is recorded. "
                "Nothing will be downloaded from this source.</p>"
                f"<p>Articles: {escape(counts)}</p>"
            )
            continue
        if route.state is None:
            label, actions = "Not started", (("start", "Start downloading"),)
        else:
            label, actions = RETRIEVAL_LABELS[route.state]
        status = f"<p role='status'><strong>{escape(label)}</strong></p>"
        if route.state == "retry_wait" and route.next_attempt_at:
            status += f"<p>Attempt {route.attempts} failed. Next try after {escape(route.next_attempt_at[:19].replace('T', ' '))} UTC.</p>"
        if route.detail:
            status += f"<p>{escape(route.detail)}</p>"
        buttons = "".join(
            f'<button type="submit" name="action" value="{action}">{escape(text)}</button>' for action, text in actions
        )
        blocks.append(f"""<h3 id="retrieval-{escape(route.source_slug)}">{escape(route.source_name)}</h3><p>{escape(route.description)}</p>{status}
<p>Articles: {escape(counts)}</p>
<form action="/retrieval" method="post">{_hidden("csrf", csrf)}{_hidden("source", route.source_slug)}
{_hidden("job", route.job_id)}{_hidden("page", route.checkpoint)}{buttons}</form>""")
    return f"""<section id="retrieval" aria-labelledby="retrieval-title">
<h2 id="retrieval-title">Download article text</h2>
<p>Downloads one article at a time. An article that cannot be read stays in the collection for you to resolve; it is never dropped.
The sample source works offline. One of its articles has no text on purpose, to show this.</p>
{_notice(notice)}{"".join(blocks)}</section>"""
