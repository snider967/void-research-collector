"""Search and filters for the research library, and revision comparison.

Read only. Search looks at the headline, the original URL and the latest
saved text, without case. Filters: outlet, year of publication, screening
status and matched term. No routine delete.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import difflib
from html import escape
from pathlib import Path
import re

from .database import connect
from .research.workspace import QUEUES, QueueRow, queue_rows

PER_PAGE = 50
MAX_QUERY = 200


@dataclass
class Hit:
    row: QueueRow
    excerpt: str  # escaped HTML, with the search words marked


@dataclass
class Filters:
    q: str = ""
    outlet: str = ""
    year: str = ""
    state: str = ""
    term: str = ""
    page: int = 1


def options(database: Path) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Outlets (slug, name), years with articles and matched terms, for the filter menus."""
    with closing(connect(database)) as connection:
        outlets = connection.execute("SELECT slug, display_name FROM sources ORDER BY kind != 'publisher', display_name").fetchall()
        years = [row[0] for row in connection.execute(
            "SELECT DISTINCT substr(published_date, 1, 4) FROM articles WHERE published_date IS NOT NULL ORDER BY 1")]
        terms = [row[0] for row in connection.execute("SELECT DISTINCT term FROM keyword_matches ORDER BY term")]
    return outlets, years, terms


def _excerpt(text: str, query: str, width: int = 120) -> str:
    if not text:
        return ""
    position = text.lower().find(query.lower()) if query else -1
    if position < 0:
        snippet = text[: width * 2]
        return escape(snippet) + ("…" if len(text) > len(snippet) else "")
    start = max(0, position - width)
    end = min(len(text), position + len(query) + width)
    before, found, after = text[start:position], text[position:position + len(query)], text[position + len(query):end]
    return (("…" if start else "") + escape(before) + f"<mark>{escape(found)}</mark>" + escape(after)
            + ("…" if end < len(text) else ""))


def _latest_bodies(connection, article_ids) -> dict[int, str]:
    bodies = {}
    ids = list(article_ids)
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        bodies.update(connection.execute(
            f"""SELECT v.article_id, v.body_text FROM article_versions AS v
                JOIN (SELECT article_id, MAX(revision) AS revision FROM article_versions
                      WHERE article_id IN ({",".join("?" * len(chunk))}) GROUP BY article_id) AS latest
                  ON latest.article_id = v.article_id AND latest.revision = v.revision""", chunk).fetchall())
    return bodies


def search(database: Path, filters: Filters) -> tuple[list[Hit], int]:
    """Filter on small metadata; read article text only where it is needed.

    Text is scanned only when there is a search query (inside SQLite, through a
    function that uses Python's own lower(), so matching is unchanged), and read
    back only for the articles on the page being shown, for their excerpts.
    """
    rows = queue_rows(database)
    query = filters.q.strip()[:MAX_QUERY]
    needle = query.lower()
    with closing(connect(database)) as connection:
        details = {
            cid: (article_id, slug, published or "", url or "")
            for article_id, cid, slug, published, url in connection.execute(
                """SELECT a.id, a.collection_id, a.source_slug, a.published_date, a.canonical_url
                   FROM articles AS a WHERE a.project_id = 1 AND a.origin != 'foundation_demo'""")
        }
        with_term = None
        if filters.term:
            with_term = {row[0] for row in connection.execute(
                """SELECT a.collection_id FROM keyword_matches AS k
                   JOIN assessments AS s ON s.id = k.assessment_id
                   JOIN articles AS a ON a.id = s.article_id
                   WHERE k.term = ? AND s.id = (SELECT MAX(id) FROM assessments WHERE article_id = s.article_id)""",
                (filters.term,))}  # starts from the term index; matches only the latest assessment, as before
        body_match: set[int] = set()
        if needle:
            connection.create_function(
                "rc_contains", 2, lambda body, part: body is not None and part in body.lower(), deterministic=True)
            body_match = {row[0] for row in connection.execute(
                """SELECT v.article_id FROM article_versions AS v
                   JOIN (SELECT article_id, MAX(revision) AS revision FROM article_versions GROUP BY article_id) AS latest
                     ON latest.article_id = v.article_id AND latest.revision = v.revision
                   WHERE rc_contains(v.body_text, ?)""", (needle,))}
        matched = []
        for row in rows:
            article_id, slug, published, url = details[row.collection_id]
            if filters.outlet and slug != filters.outlet or filters.year and not published.startswith(filters.year):
                continue
            if filters.state and row.queue != filters.state or with_term is not None and row.collection_id not in with_term:
                continue
            if needle and needle not in row.headline.lower() and needle not in url.lower() and article_id not in body_match:
                continue
            matched.append((row, article_id))
        total = len(matched)
        start = (max(filters.page, 1) - 1) * PER_PAGE
        page = matched[start:start + PER_PAGE]
        bodies = _latest_bodies(connection, [article_id for _, article_id in page])
    hits = []
    for row, article_id in page:
        body = bodies.get(article_id) or ""
        hits.append(Hit(row, _excerpt(body, query if article_id in body_match else "")))
    return hits, total


def versions(database: Path, collection_id: str) -> dict[int, str]:
    with closing(connect(database)) as connection:
        row = connection.execute(
            "SELECT id FROM articles WHERE project_id = 1 AND collection_id = ? AND origin != 'foundation_demo'",
            (collection_id,)).fetchone()
        if row is None:
            raise LookupError("unknown collection ID")
        return dict(connection.execute(
            "SELECT revision, body_text FROM article_versions WHERE article_id = ? ORDER BY revision", (row[0],)))


TOKEN = re.compile(r"\n\s*\n|\s+|[^\s]+")


def compare(old: str, new: str) -> tuple[str, int, int]:
    """HTML paragraphs with removed words struck out and added words marked. Returns (html, removed, added)."""
    a, b = TOKEN.findall(old), TOKEN.findall(new)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    out, removed, added = [], 0, 0

    def text(tokens):
        return "".join("\n\n" if re.fullmatch(r"\n\s*\n", t) else t for t in tokens)

    def wrap(tag, tokens):  # per paragraph, so no tag crosses a paragraph break
        return "\n\n".join(f"<{tag}>{escape(part)}</{tag}>" if part.strip() else part
                             for part in text(tokens).split("\n\n"))

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            out.append(escape(text(a[i1:i2])))
            continue
        if i2 > i1:
            removed += sum(1 for t in a[i1:i2] if t.strip())
            out.append(wrap("del", a[i1:i2]))
        if j2 > j1:
            added += sum(1 for t in b[j1:j2] if t.strip())
            out.append(wrap("ins", b[j1:j2]))
    html = "".join(out)
    paragraphs = "".join(f"<p>{p}</p>" for p in html.split("\n\n") if p.strip())
    return paragraphs, removed, added


QUEUE_CHOICES = QUEUES
