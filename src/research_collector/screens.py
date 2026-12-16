"""HTML for the link import, reference list and retrieval screens.

Rendering only. The request handler in web.py reads the database and the
in-memory screen state and passes plain values here. Every value from the
researcher or the database is escaped.
"""

from dataclasses import dataclass, field
from html import escape

from .coverage import SensitivityRow
from .layout import hidden
from .link_import import SAVED_LABELS, STATUS_LABELS, LinkOutcome, count_by_status
from .reference import ReferenceLoad

PREVIEW_ROWS_SHOWN = 300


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
<form action="/links/confirm" method="post">{hidden("csrf", csrf)}{hidden("token", preview.token)}
{save_button}<button type="submit" name="action" value="discard" class="secondary">Cancel, save nothing</button></form>
{_outcome_table(preview.outcomes, STATUS_LABELS, "What saving will do, line by line (lines that need fixing are listed first)")}"""
    elif saved is not None:
        body += f"""<h3>Links saved</h3>{_summary(count_by_status(saved), SAVED_LABELS)}
{_outcome_table(saved, SAVED_LABELS, "What was saved, line by line")}"""
    body += f"""<h3>Add links from a file</h3>
<p>Use a CSV file whose first row has the columns <code>outlet</code>, <code>url</code> and, if you like,
<code>title</code>. The reference list template also works. You will see a check of every line before anything is saved.</p>
<form action="/links/preview" method="post" enctype="multipart/form-data">{hidden("csrf", csrf)}
{hidden("source", "")}{hidden("links", "")}
<p><label for="links-file">CSV file</label><br><input id="links-file" name="file" type="file" accept=".csv,text/csv" required></p>
<button type="submit">Check file</button></form>
<h3>Paste several links</h3>
<form action="/links/preview" method="post" enctype="multipart/form-data">{hidden("csrf", csrf)}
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
class PagePreview:
    token: str
    pages: list  # saved_pages.SavedPage
    refused: list[str]  # files that could not be read at all


def _excerpt(text: str, words: int = 30) -> tuple[str, str]:
    parts = text.split()
    if len(parts) <= words * 2:
        return " ".join(parts), ""
    return " ".join(parts[:words]) + " …", "… " + " ".join(parts[-words:])


def _page_rows(pages: list) -> str:
    rows = []
    for page in sorted(pages, key=lambda p: (p.ready, p.filename)):
        start, end = _excerpt(page.text)
        if not page.ready:
            result = "Will be skipped"
        elif page.text_blocked:
            result = "Link only (keeping text is waiting for permission)"
        else:
            result = "Link and text"
        problems = "".join(f"<li>{escape(problem)}</li>" for problem in page.problems)
        rows.append(
            f"<tr><td class='wrap'>{escape(page.filename)}</td><td>{escape(page.source_name or '—')}</td>"
            f"<td><strong>{escape(page.title or 'No headline found')}</strong>"
            f"<br><span class='small muted wrap'>{escape(page.url or 'No link found')}</span>"
            f"{f'<br><span class=small>{escape(page.byline)}</span>' if page.byline else ''}</td>"
            f"<td class='mono'>{escape(page.published.isoformat()) if page.published else '—'}</td>"
            f"<td class='num'>{page.words:,}</td>"
            f"<td>{escape(result)}{f'<ul class=small>{problems}</ul>' if problems else ''}"
            + (f"<details><summary>Start and end of the text</summary><p class='excerpt'>{escape(start)}</p>"
               + (f"<p class='excerpt'>{escape(end)}</p>" if end else "") + "</details>" if page.text else "")
            + "</td></tr>")
    return "".join(rows)


def saved_pages_panel(csrf: str, preview: PagePreview | None, saved: list | None, notice: str | None) -> str:
    body = _notice(notice)
    if preview is not None:
        ready = [page for page in preview.pages if page.ready]
        with_text = [page for page in ready if not page.text_blocked]
        refused = "".join(f"<li>{escape(line)}</li>" for line in preview.refused)
        blocked_note = (
            "<p class='banner'><strong>Keeping article text is waiting for permission.</strong> For pages marked "
            "\"Link only\", the link, headline and date are saved and the text is not. Keep the page files: you can "
            "import them again once you have recorded the decision.</p>" if len(with_text) < len(ready) else "")
        save = ""
        if ready:
            save = (f"""<form action="/pages/confirm" method="post">{hidden("csrf", csrf)}{hidden("token", preview.token)}
<fieldset class="choices"><legend>Did the text come through in full?</legend>
<label class="choice"><input type="radio" name="complete" value="yes"> Yes, I checked the start and end against each page</label>
<label class="choice"><input type="radio" name="complete" value="no" checked> Not checked yet (mark the text incomplete)</label></fieldset>
<button type="submit" name="action" value="save">Save {len(ready)} page{"" if len(ready) == 1 else "s"}</button>
<button type="submit" name="action" value="discard" class="secondary">Cancel, save nothing</button></form>""")
        else:
            save = (f"""<form action="/pages/confirm" method="post">{hidden("csrf", csrf)}{hidden("token", preview.token)}
{hidden("complete", "no")}<button type="submit" name="action" value="discard" class="secondary">Clear this check</button></form>""")
        body += f"""<h3>Check before saving</h3>
<p>Nothing has been saved yet. {len(ready)} of {len(preview.pages) + len(preview.refused)} files can be saved;
the rest will be skipped.</p>
{f"<p>These files could not be read:</p><ul class='small'>{refused}</ul>" if refused else ""}
{blocked_note}{save}
<div class='table-wrap'><table><caption>How each page was read (pages that will be skipped are listed first)</caption>
<thead><tr><th scope="col">File</th><th scope="col">Outlet</th><th scope="col">Headline and link</th>
<th scope="col">Published</th><th scope="col" class="num">Words</th><th scope="col">Result</th></tr></thead>
<tbody>{_page_rows(preview.pages)}</tbody></table></div>"""
    elif saved is not None:
        items = "".join(
            f"<li>{escape(outcome.filename)}: {escape(outcome.result.message)}"
            + (f" {escape(outcome.text_result.message)}" if outcome.text_result else "") + "</li>"
            for outcome in saved)
        body += f"<h3>Pages saved</h3><ul class='plain small'>{items or '<li>No pages were saved.</li>'}</ul>"
    return f"""<section id="saved-pages" aria-labelledby="saved-pages-title">
<h2 id="saved-pages-title">Add pages you saved from the browser</h2>
<p>Open an article, then in Safari choose <strong>File › Save As…</strong> and the format <strong>Page Source</strong>
(or <strong>Web Archive</strong>). In Chrome or Firefox, choose <strong>Save Page As…</strong>. Choose up to 50 saved
pages here. The app reads the link, headline, date and article text from each one, without going online,
and shows you what it found before anything is saved.</p>
{body}
<form action="/pages/preview" method="post" enctype="multipart/form-data">{hidden("csrf", csrf)}
<p><label for="saved-pages-files">Saved pages</label><br>
<input id="saved-pages-files" name="pages" type="file" multiple accept=".html,.htm,.webarchive" required></p>
<button type="submit">Check pages</button></form>
<p class="muted small">Only the article text is kept, never the page file. The text stays on this Mac and is never shared.</p>
</section>"""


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
<form action="/reference/clear" method="post">{hidden("csrf", csrf)}
<button type="submit" class="secondary">Clear these results</button></form>"""
    return f"""<section id="reference" aria-labelledby="reference-title">
<h2 id="reference-title">Reference list check</h2>
<p>Load the list of articles you found yourself, without the app. The app checks every row and compares it with what its search found.</p>
<p><a href="/reference/template.csv" download="reference-set-template.csv">Download the blank template</a></p>
{body}
<form action="/reference/check" method="post" enctype="multipart/form-data">{hidden("csrf", csrf)}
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
                "<p>Downloading from this source is not approved. "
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
<form action="/retrieval" method="post">{hidden("csrf", csrf)}{hidden("source", route.source_slug)}
{hidden("job", route.job_id)}{hidden("page", route.checkpoint)}{buttons}</form>""")
    return f"""<section id="retrieval" aria-labelledby="retrieval-title">
<h2 id="retrieval-title">Download article text</h2>
<p>Downloads one article at a time. An article that cannot be read stays in the collection for you to resolve; it is never dropped.
The sample source works offline. One of its articles has no text on purpose, to show this.</p>
{_notice(notice)}{"".join(blocks)}</section>"""


LANE_STATES = {"idle": "Not started", "off": "Off", "running": "Working", "waiting": "Waiting briefly",
               "finished": "Finished for now", "stopped": "Stopped", "stopped by you": "Stopped by you"}
OUTLET_NAMES = {"cbc": "CBC News", "ctv": "CTV News", "global": "Global News"}


def live_panel(csrf: str, switches, scope: str, running: bool, lanes, lane_names, counts, notice: str | None) -> str:
    rows = []
    for source, key, label, on in switches:
        button = (f'<form action="/live" method="post" class="inline">{hidden("csrf", csrf)}{hidden("action", "switch")}'
                  f'{hidden("route", f"{source}:{key}")}{hidden("value", "off" if on else "on")}'
                  f'<button type="submit">{"Turn off" if on else "Turn on"}</button></form>')
        rows.append(f"<tr><td>{escape(label)}</td><td>{'On' if on else 'Off'}</td><td>{button}</td></tr>")
    lane_lines = "".join(
        f"<li><strong>{escape(lane_names[lane])}:</strong> {escape(LANE_STATES.get(status.state, status.state))}"
        f"{' · ' + str(status.steps) + ' pages read this run' if status.steps else ''}"
        f"{' · ' + escape(status.message) if status.message else ''}</li>"
        for lane, status in lanes.items())
    count_rows = []
    for source in ("ctv", "global", "cbc"):
        c = counts.get(source, {})
        count_rows.append(
            f"<tr><td>{OUTLET_NAMES[source]}</td><td>{c.get('nb_done', 0)}</td><td>{c.get('nb_waiting', 0)}</td>"
            f"<td>{c.get('other_done', 0)}</td><td>{c.get('other_waiting', 0)}</td>"
            f"<td>{c.get('nb_failed', 0) + c.get('other_failed', 0)}</td><td>{c.get('not_article', 0)}</td></tr>")
    control = "stop" if running else "start"
    scope_form = "".join(
        f'<label><input type="radio" name="value" value="{value}"{" checked" if scope == value else ""}> {escape(text)}</label><br>'
        for value, text in (("nb_likely", "Download only articles likely to be about New Brunswick (fastest)"),
                            ("all", "Also download every other article, after the New Brunswick ones (much slower)")))
    return f"""<section id="live" aria-labelledby="live-title">
<h2 id="live-title">Automatic collection</h2>
<p>Approved on December 15 for CTV News and Global News, their sitemaps, Common Crawl's index and CBC's feed.
CBC article text is never downloaded. It runs only while this app is open, one request at a time per site, at least
5 seconds apart, and follows each site's robots.txt. If a site refuses, that route stops and says so here; the app
never gets around a block. Downloaded text stays on this Mac.</p>
{_notice(notice)}
<form action="/live" method="post">{hidden("csrf", csrf)}{hidden("action", control)}{hidden("route", "")}{hidden("value", "")}
<p role="status"><strong>{"Collecting now." if running else "Not collecting."}</strong>
<button type="submit">{"Stop" if running else "Start collecting"}</button> <a href="/collect#live">Refresh</a></p></form>
<ul class="plain">{lane_lines}</ul>
<h3>Routes</h3>
<p>Each route is off until you turn it on.</p>
<table><thead><tr><th scope="col">Route</th><th scope="col">Now</th><th scope="col">Change</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<h3>What to download</h3>
<p>Every link found is saved and counted. Articles likely to be about New Brunswick, from their section, address or
headline, are downloaded first. This is only an order: screening still reads the full text against your criteria.
A national story about New Brunswick with no hint in its address or headline is in "other articles".</p>
<form action="/live" method="post">{hidden("csrf", csrf)}{hidden("action", "scope")}{hidden("route", "")}
<fieldset><legend>Download</legend>{scope_form}</fieldset><button type="submit">Save</button></form>
<table><thead><tr><th scope="col">Outlet</th><th scope="col">Likely NB, downloaded</th><th scope="col">Likely NB, waiting</th>
<th scope="col">Other, downloaded</th><th scope="col">Other, not downloaded</th><th scope="col">Could not be read</th>
<th scope="col">Videos and other pages (not downloaded)</th></tr></thead><tbody>{"".join(count_rows)}</tbody></table>
<p class="muted small">CTV's sitemaps start in about November 2024 and Global's covers only the last few days, so
earlier articles come from Common Crawl's index and from links you save yourself. Links you save for CTV and Global
are downloaded too.</p>
</section>"""
