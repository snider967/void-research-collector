"""HTML for the screening queue and the article screening page.

Rendering only. Every value from the researcher or the database is escaped.
Design rules: one obvious next step per card, plain words, and decisions
that always say what they did and how to undo them.
"""

from html import escape
from urllib.parse import quote

from .layout import badge, hidden
from .research.criteria import GROUP_LABELS
from .research.screening import REASON_LABELS, STAGE_LABELS
from .research.workspace import QUEUES, STATUS_LABELS, ArticleView, QueueRow

# Shown where a saved link has no headline yet (links can be saved without a title).
UNTITLED = "Untitled (no headline saved)"

STATUS_TONES = {"meets_criteria": "ok", "needs_review": "warn", "mismatch": "bad", "unresolved": ""}
QUEUE_HINTS = {
    "initial": "Decide whether each article should go on to full-text screening.",
    "review": "Articles the automated checks could not settle: a mismatch, something to review, or no text yet. "
              "You decide each one at the initial stage.",
    "initial_deferred": "Articles you set aside at the initial stage.",
    "fulltext": "Read the whole article and decide whether it is included in the study.",
    "fulltext_deferred": "Articles you set aside at the full-text stage.",
    "to_check": "These articles have not been checked yet. Choose Check articles.",
    "included": "Included at full text. Each one has a permanent research ID.",
    "excluded": "Excluded at either stage, with the reason you gave.",
}
ACTION_WORDS = {"include": "Included", "exclude": "Excluded", "defer": "Deferred", "undo": "Undone"}
QUEUE_TABS = ("initial", "review", "fulltext", "initial_deferred", "fulltext_deferred", "included", "excluded", "to_check")


def article_href(collection_id: str, queue: str | None = None) -> str:
    return f"/screen/{quote(collection_id)}" + (f"?queue={quote(queue)}" if queue else "")


def status_badge(status: str | None) -> str:
    if status is None:
        return badge("Not checked")
    return badge(STATUS_LABELS[status], STATUS_TONES[status])


def _notice(text: str | None) -> str:
    return f"<p role='status'>{escape(text)}</p>" if text else ""


def queue_page_body(csrf: str, rows: list[QueueRow], queue: str, notice: str | None) -> str:
    counts = {key: 0 for key in QUEUES}
    for row in rows:
        counts[row.queue] += 1
    tabs = "".join(
        f'<a href="/screen?queue={key}"{" aria-current=page" if key == queue else ""}>{escape(QUEUES[key])}'
        f'<span class="n">{counts[key]}</span></a>'
        for key in QUEUE_TABS if counts[key] or key in ("initial", "fulltext") or key == queue
    )
    shown = [row for row in rows if row.queue == queue]
    if shown:
        body_rows = "".join(
            f"<tr><td class='mono'><a href='{article_href(row.collection_id, queue)}'>{escape(row.collection_id)}</a></td>"
            f"<td><a href='{article_href(row.collection_id, queue)}'>{escape(row.headline or UNTITLED)}</a></td>"
            f"<td>{escape(row.outlet)}</td><td class='mono'>{escape(row.published or '—')}</td>"
            f"<td>{status_badge(row.status)}</td><td class='mono'>{escape(row.research_id or '')}</td></tr>"
            for row in shown
        )
        first = article_href(shown[0].collection_id, queue)
        start = (
            f'<p><a class="button" href="{first}">Start with {escape(shown[0].collection_id)}</a></p>'
            if queue in ("initial", "review", "fulltext", "initial_deferred", "fulltext_deferred") else ""
        )
        table = f"""{start}<div class="table-wrap"><table><thead><tr><th scope="col">ID</th><th scope="col">Headline</th>
<th scope="col">Outlet</th><th scope="col">Published</th><th scope="col">Automated check</th>
<th scope="col">Research ID</th></tr></thead><tbody>{body_rows}</tbody></table></div>"""
    else:
        table = (
            f"<div class='empty'><strong>Nothing in {escape(QUEUES[queue])}</strong>"
            "Articles appear here once they have text and have been checked.</div>"
        )
    unchecked = counts["to_check"]
    check = f"""<form action="/screening/check" method="post" class="row" style="align-items:center">{hidden("csrf", csrf)}
<div><strong>Check articles</strong><br><span class="muted small">Looks for keywords, the date, the language and duplicate copies.
It never makes a decision for you.{f" {unchecked} not checked yet." if unchecked else ""}</span></div>
<div style="flex:0 0 auto"><button type="submit"{' class="secondary"' if not unchecked else ""}>Check articles</button></div></form>"""
    return f"""{_notice(notice)}<section aria-label="Automated checks">{check}</section>
<section aria-labelledby="queue-title"><h2 id="queue-title">{escape(QUEUES[queue])}</h2>
<p>{escape(QUEUE_HINTS[queue])}</p>
<nav class="segmented" aria-label="Queues">{tabs}</nav>{table}</section>"""


def _highlight(text: str, field: str, view: ArticleView) -> str:
    spans = [(m.start, m.end, m.group, m.status, m.term) for m in view.matches if m.field == field]
    spans += [(g["start"], g["end"], "geography", "accepted", g["term"]) for g in view.geography if g["field"] == field]
    spans.sort()
    out, position = [], 0
    for start, end, group, status, term in spans:
        if start < position or "\n" in text[start:end]:
            continue  # overlapping or spanning paragraphs: leave unmarked rather than break the layout
        out.append(escape(text[position:start]))
        label = "New Brunswick evidence" if group == "geography" else GROUP_LABELS.get(group, group)
        review = " review" if status == "review" else ""
        title = f"{label}: {term}" + (" (uncertain, check it)" if review else "")
        out.append(f'<mark class="{group}{review}" title="{escape(title)}">{escape(text[start:end])}</mark>')
        position = end
    out.append(escape(text[position:]))
    joined = "".join(out)
    return "".join(f"<p>{paragraph.replace(chr(10), '<br>')}</p>" for paragraph in joined.split("\n\n") if paragraph.strip())


def _terms(view: ArticleView) -> str:
    blocks = []
    for group, label in GROUP_LABELS.items():
        found = {}
        for match in view.matches:
            if match.group == group:
                key = (match.term, match.status)
                found[key] = found.get(key, 0) + 1
        chips = "".join(
            badge(f"{term} ×{n}" if n > 1 else term, "warn" if status == "review" else "accent")
            for (term, status), n in sorted(found.items())
        ) or "<span class='muted small'>None found</span>"
        blocks.append(f"<h3>{escape(label)}</h3><div class='terms'>{chips}</div>")
    places = sorted({g["term"] for g in view.geography})
    geo = "".join(badge(p, "ok") for p in places) or "<span class='muted small'>None found</span>"
    blocks.append(f"<h3>New Brunswick evidence</h3><div class='terms'>{geo}</div>"
                  "<p class='muted small'>Shown to help you judge the focus. It never decides anything.</p>")
    review = any(m.status == "review" for m in view.matches)
    if review:
        blocks.append("<p class='muted small'>Orange terms are uncertain matches. Check them in the text.</p>")
    return "".join(blocks)


def _reason_options(selected: str | None = None) -> str:
    return '<option value="">Choose a reason…</option>' + "".join(
        f'<option value="{code}"{" selected" if code == selected else ""}>{escape(label)}</option>'
        for code, label in REASON_LABELS.items()
    )


def _current(decision) -> str:
    if decision is None:
        return badge("No decision yet")
    tone = {"include": "ok", "exclude": "bad", "defer": "warn"}[decision.action]
    text = ACTION_WORDS[decision.action]
    if decision.action == "exclude":
        text += f": {REASON_LABELS[decision.reason_code]}"
    return badge(text, tone)


def _stage_card(csrf: str, view: ArticleView, stage: str, queue: str, keys: bool = False) -> str:
    """keys gives this card's buttons the keyboard shortcuts (Control-Option on a Mac)."""
    decision = view.initial if stage == "initial" else view.fulltext
    title = STAGE_LABELS[stage]
    if stage == "fulltext" and not (view.initial and view.initial.action == "include"):
        return (f"<section aria-labelledby='stage-{stage}'><h2 id='stage-{stage}'>{title}</h2>"
                "<p class='muted small'>Available after the article is included at the initial stage.</p></section>")
    include_label = "Include in study" if stage == "fulltext" else "Include, go to full text"
    blocked = ""
    if stage == "fulltext" and view.completeness != "complete":
        blocked = "<p class='muted small'>Including needs the complete text. This article's text is incomplete or missing.</p>"
    current = decision.action if decision else None
    access = {"include": "i", "defer": "d", "exclude": "x", "undo": "u"} if keys else {}
    key = lambda action: f' accesskey="{access[action]}"' if action in access else ""
    buttons = "".join(
        f'<button type="submit" name="action" value="{action}" class="{tone}"{key(action)}>{label}</button>'
        for action, label, tone in (("include", include_label, "success"), ("defer", "Defer", "secondary"))
        if action != current
    )
    undo = (
        f"""<form action="/screening/undo" method="post">{hidden("csrf", csrf)}{hidden("article", view.collection_id)}
{hidden("queue", queue)}{hidden("stage", stage)}<button type="submit" class="secondary"{key("undo")}>Undo last decision</button></form>"""
        if decision else ""
    )
    return f"""<section aria-labelledby="stage-{stage}"><h2 id="stage-{stage}">{title}</h2>
<p>Current: {_current(decision)}</p>{blocked}
<form action="/screening/decision" method="post">{hidden("csrf", csrf)}{hidden("article", view.collection_id)}
{hidden("queue", queue)}{hidden("stage", stage)}
<div class="decision-buttons">{buttons}</div>
<details><summary>{"Exclude…" if not (decision and decision.action == "exclude") else "Change the exclusion reason…"}</summary>
<p><label for="reason-{stage}">Reason</label><select id="reason-{stage}" name="reason">{_reason_options()}</select></p>
<p><label for="detail-{stage}">Explanation (required for Other)</label>
<input id="detail-{stage}" name="detail" maxlength="1000"></p>
<button type="submit" name="action" value="exclude" class="danger"{key("exclude")}>Exclude</button></details>
</form>{undo}</section>"""


def article_page_body(
    csrf: str, view: ArticleView, queue: str, position: tuple[int, int] | None,
    previous_id: str | None, next_id: str | None, notice: str | None,
) -> str:
    pager_parts = []
    if position:
        pager_parts.append(f"<span class='pos'>{position[0]} of {position[1]} in {escape(QUEUES[queue])}</span>")
    pager_parts.append(
        f'<a class="button secondary" href="{article_href(previous_id, queue)}" accesskey="p">← Previous</a>' if previous_id
        else '<span class="button secondary disabled" aria-disabled="true">← Previous</span>'
    )
    pager_parts.append(
        f'<a class="button" href="{article_href(next_id, queue)}" accesskey="n">Next →</a>' if next_id
        else f'<a class="button secondary" href="/screen?queue={quote(queue)}">Back to the list</a>'
    )
    pager_parts.append('<a class="jump small" href="#stage-initial">Go to decisions ↓</a>')
    pager_parts.append('<a class="small muted" href="/help#shortcuts">Keyboard shortcuts</a>')
    reasons = "".join(
        f"<li>{badge({'mismatch': 'Mismatch', 'review': 'Check', 'info': 'Note'}[r['kind']], {'mismatch': 'bad', 'review': 'warn', 'info': 'info'}[r['kind']])} "
        f"{escape(r['detail'])}</li>"
        for r in view.reasons
    ) or "<li>Every automated check passed.</li>"
    stale = (
        "" if view.assessment_current else
        "<p role='status'>The text changed after the last check. Choose Check articles on the Screen page.</p>"
    )
    checks = (
        f"""<section aria-labelledby="checks-title"><h2 id="checks-title">Automated checks</h2>
<p>{status_badge(view.status)}</p>{stale}<ul class="plain small">{reasons}</ul>
<p class="muted small">These help you decide. Nothing is excluded automatically.</p></section>"""
        if view.status else
        "<section><h2>Automated checks</h2><p class='muted small'>Not checked yet. Choose Check articles on the Screen page.</p></section>"
    )
    date_value = view.published or ""
    date_note = {
        "researcher": "Entered by you", "extracted": "Read from the article", "hint": "Unconfirmed hint",
    }.get(view.published_source or "", "Not entered")
    details = f"""<section aria-labelledby="details-title"><h2 id="details-title">Details</h2>
<dl class="kv"><dt>ID</dt><dd class="mono">{escape(view.collection_id)}</dd>
<dt>Outlet</dt><dd>{escape(view.outlet)}</dd>
<dt>Research ID</dt><dd class="mono">{escape(view.research_id or "Given when included at full text")}</dd>
<dt>Words</dt><dd>{view.word_count if view.word_count is not None else "—"}</dd>
<dt>Text</dt><dd>{escape({"complete": "Complete", "incomplete": "Incomplete"}.get(view.completeness or "", "Not available"))}</dd>
{f'<dt>Duplicates</dt><dd>{escape(view.duplicate)}</dd>' if view.duplicate else ""}</dl>
<form action="/screening/date" method="post" style="margin-top:14px">{hidden("csrf", csrf)}{hidden("article", view.collection_id)}{hidden("queue", queue)}
<p><label for="published">Publication date</label><input id="published" name="date" type="date" value="{escape(date_value)}">
<span class="muted small">{escape(date_note)}</span></p>
<button type="submit" class="secondary">Save date</button></form></section>"""
    note = f"""<section aria-labelledby="note-title"><h2 id="note-title">Note</h2>
<form action="/screening/note" method="post">{hidden("csrf", csrf)}{hidden("article", view.collection_id)}{hidden("queue", queue)}
<p><label for="note" class="muted small" style="font-weight:500">Every saved version is kept.</label>
<textarea id="note" name="note" maxlength="10000">{escape(view.note)}</textarea></p>
<button type="submit" class="secondary">Save note</button></form></section>"""
    history_rows = "".join(
        f"<li><span class='muted mono'>{escape(at[:16].replace('T', ' '))}</span> · {escape(STAGE_LABELS[stage])}: "
        f"{escape(ACTION_WORDS[action])}{escape(': ' + REASON_LABELS[reason]) if reason else ''}"
        f"{escape(' — ' + detail) if detail else ''}</li>"
        for at, stage, action, reason, detail in view.history
    )
    history = (
        f"<section aria-labelledby='history-title'><h2 id='history-title'>History</h2><ul class='plain small'>{history_rows}</ul>"
        "<p class='muted small'>Times are UTC. Nothing is ever removed from this list.</p></section>"
        if view.history else ""
    )
    if view.body:
        text = _highlight(view.body, "body", view)
        tools = """<div class="reader-tools"><label><input type="checkbox" id="highlights" checked> Highlight terms</label>
<span role="radiogroup" aria-labelledby="size-label"><span id="size-label">Text size</span>
<label><input type="radio" name="size" id="size-small"> Small</label>
<label><input type="radio" name="size" id="size-medium" checked> Medium</label>
<label><input type="radio" name="size" id="size-large"> Large</label></span></div>
<div class="legend"><span><mark class="gender">Queer and gender-related</mark></span>
<span><mark class="education">Education</mark></span><span><mark class="geography">New Brunswick</mark></span>
<span><mark class="gender review">Uncertain</mark></span></div>"""
        incomplete = (
            "<p role='status'>Only part of this article's text is available.</p>" if view.completeness != "complete" else ""
        )
        reader_body = f"{tools}{incomplete}<div class='reader-text'>{text}</div>"
    else:
        reader_body = "<div class='empty'><strong>No text yet</strong>This article's text has not been downloaded.</div>"
    original = (
        f'<a href="{escape(view.url)}" rel="noreferrer noopener" target="_blank">Open original ↗</a>' if view.url else ""
    )
    headline = (_highlight(view.headline, "headline", view).removeprefix("<p>").removesuffix("</p>")
                if view.headline else escape(UNTITLED))
    fulltext_keys = bool(view.initial and view.initial.action == "include")
    newer = ""
    if view.included_revision and view.version_revision and view.included_revision != view.version_revision:
        newer = (f"<p role='alert'>This article was included using revision {view.included_revision}, but revision "
                 f"{view.version_revision} was saved later. The study keeps counting revision {view.included_revision}. "
                 f"<a href='{_compare_href(view, queue)}'>Compare the revisions</a>, and screen it again if the change matters.</p>")
    notice_html = _notice(notice) + newer
    return f"""{notice_html}<div class="card pager" style="padding:12px 16px">{"".join(pager_parts)}</div>
<div class="split"><article class="reader" aria-labelledby="headline"><h2 id="headline">{headline}</h2>
<div class="meta">{escape(view.outlet)} · {escape(view.published or "Date not entered")}{" · " + original if original else ""}</div>
{reader_body}</article>
<div class="inspector">{_stage_card(csrf, view, "initial", queue, not fulltext_keys)}
{_stage_card(csrf, view, "fulltext", queue, fulltext_keys)}
{checks}{_terms_card(view)}{details}{_revisions_card(view, queue)}{note}{history}</div></div>"""


def _terms_card(view: ArticleView) -> str:
    return f"<section aria-labelledby='terms-title'><h2 id='terms-title'>Matched terms</h2>{_terms(view)}</section>"


def _compare_href(view: ArticleView, queue: str, a: int | None = None, b: int | None = None) -> str:
    revisions = [r[0] for r in view.revisions]
    a = a or view.included_revision or (revisions[-2] if len(revisions) > 1 else 1)
    b = b or (revisions[-1] if revisions else 1)
    return f"/screen/{quote(view.collection_id)}/compare?a={a}&b={b}" + (f"&queue={quote(queue)}" if queue else "")


def _revisions_card(view: ArticleView, queue: str) -> str:
    if len(view.revisions) < 2:
        return ""
    origins = {"manual_text": "Saved by you", "retrieval": "Downloaded"}
    rows = "".join(
        f"<li>Revision {revision} · {escape(origins.get(origin, origin))} · "
        f"{escape('Complete' if completeness == 'complete' else 'Incomplete')}"
        f"{' · ' + badge('Included', 'ok') if revision == view.included_revision else ''}"
        f"<br><span class='muted mono small'>{escape(at[:16].replace('T', ' '))} UTC</span></li>"
        for revision, at, completeness, origin in view.revisions
    )
    return (f"<section aria-labelledby='revisions-title'><h2 id='revisions-title'>Revisions</h2><ul class='plain small'>{rows}</ul>"
            f"<p><a class='button secondary' href='{_compare_href(view, queue)}'>Compare revisions</a></p></section>")
