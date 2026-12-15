"""Read-only views of the screening queues and of one article, for the screening screens.

Nothing here writes to the database. Decisions go through screening.py.
Queues follow the latest assessment and each stage's effective decision:
- to_check: never assessed (run the checks first)
- initial: assessed, meets the automated checks, no initial decision
- review: assessed, but needs review, is an automated mismatch or has no text yet; no initial decision
- initial_deferred: initial decision is defer
- fulltext: included at the initial stage, no full-text decision
- fulltext_deferred: full-text decision is defer
- included: included at full text
- excluded: excluded at either stage
"""

from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path

from ..database import connect
from .screening import effective, effective_all

QUEUES = {
    "initial": "Initial screening",
    "review": "Needs review",
    "initial_deferred": "Initial screening, deferred",
    "fulltext": "Full-text screening",
    "fulltext_deferred": "Full-text screening, deferred",
    "to_check": "Not checked yet",
    "included": "Included",
    "excluded": "Excluded",
}
STATUS_LABELS = {
    "meets_criteria": "Meets the automated checks",
    "needs_review": "Needs your review",
    "mismatch": "Automated mismatch (you decide)",
    "unresolved": "No text yet",
}


@dataclass(frozen=True)
class QueueRow:
    collection_id: str
    outlet: str
    headline: str
    published: str | None
    status: str | None
    queue: str
    research_id: str | None


@dataclass
class Match:
    group: str
    term: str
    field: str
    start: int
    end: int
    surface: str
    method: str
    status: str
    note: str | None


@dataclass
class ArticleView:
    collection_id: str
    outlet: str
    source_slug: str
    headline: str
    url: str | None
    published: str | None
    published_source: str | None
    body: str | None
    completeness: str | None
    version_revision: int | None
    status: str | None
    reasons: list[dict] = field(default_factory=list)
    matches: list[Match] = field(default_factory=list)
    geography: list[dict] = field(default_factory=list)
    word_count: int | None = None
    assessment_current: bool = True
    duplicate: str | None = None
    initial: object = None
    fulltext: object = None
    note: str = ""
    research_id: str | None = None
    history: list[tuple[str, str, str, str | None, str | None]] = field(default_factory=list)
    queue: str = "to_check"
    revisions: list[tuple[int, str, str, str]] = field(default_factory=list)  # revision, saved at, completeness, origin
    included_revision: int | None = None


REVIEW_STATUSES = ("needs_review", "mismatch", "unresolved")


def _queue(assessed: bool, initial, fulltext, status: str | None = None) -> str:
    if initial and initial.action == "exclude" or fulltext and fulltext.action == "exclude":
        return "excluded"
    if fulltext and fulltext.action == "include":
        return "included"
    if initial and initial.action == "include":
        return "fulltext_deferred" if fulltext and fulltext.action == "defer" else "fulltext"
    if initial and initial.action == "defer":
        return "initial_deferred"
    if not assessed:
        return "to_check"
    return "review" if status in REVIEW_STATUSES else "initial"


def _latest_assessment(connection, article_id):
    return connection.execute(
        """SELECT id, version_id, automated_status, reasons_json, geography_json, word_count
           FROM assessments WHERE article_id = ? ORDER BY id DESC LIMIT 1""",
        (article_id,),
    ).fetchone()


def queue_rows(database: Path) -> list[QueueRow]:
    """Every article's queue, from a fixed number of queries whatever the collection size."""
    with closing(connect(database)) as connection:
        articles = connection.execute(
            """SELECT article.id, article.collection_id, source.display_name, article.headline,
                      article.published_date
               FROM articles AS article JOIN sources AS source ON source.slug = article.source_slug
               WHERE article.project_id = 1 AND article.origin != 'foundation_demo' ORDER BY article.id"""
        ).fetchall()
        statuses = dict(connection.execute(
            """SELECT assessment.article_id, assessment.automated_status FROM assessments AS assessment
               JOIN (SELECT article_id, MAX(id) AS id FROM assessments GROUP BY article_id) AS latest
                 ON latest.id = assessment.id"""
        ).fetchall())
        decisions = effective_all(connection)
        research = dict(connection.execute("SELECT article_id, research_id FROM research_ids").fetchall())
    rows = []
    for article_id, cid, outlet, headline, published in articles:
        initial, fulltext = decisions.get((article_id, "initial")), decisions.get((article_id, "fulltext"))
        rows.append(QueueRow(
            cid, outlet, headline or "", published, statuses.get(article_id),
            _queue(article_id in statuses, initial, fulltext, statuses.get(article_id)), research.get(article_id),
        ))
    return rows


def queue_order(rows: list[QueueRow], queue: str) -> list[str]:
    return [row.collection_id for row in rows if row.queue == queue]


def article_view(database: Path, collection_id: str) -> ArticleView:
    with closing(connect(database)) as connection:
        row = connection.execute(
            """SELECT article.id, source.display_name, article.source_slug, article.headline,
                      article.canonical_url, article.published_date, article.published_date_source
               FROM articles AS article JOIN sources AS source ON source.slug = article.source_slug
               WHERE article.project_id = 1 AND article.collection_id = ? AND article.origin != 'foundation_demo'""",
            (collection_id,),
        ).fetchone()
        if row is None:
            raise LookupError("unknown collection ID")
        article_id = row[0]
        view = ArticleView(collection_id, row[1], row[2], row[3] or "", row[4], row[5], row[6], None, None, None, None)
        version = connection.execute(
            """SELECT id, body_text, completeness, revision FROM article_versions
               WHERE article_id = ? ORDER BY revision DESC LIMIT 1""",
            (article_id,),
        ).fetchone()
        if version:
            view.body, view.completeness, view.version_revision = version[1], version[2], version[3]
        assessment = _latest_assessment(connection, article_id)
        if assessment:
            view.status = assessment[2]
            view.reasons = json.loads(assessment[3])
            view.geography = json.loads(assessment[4])
            view.word_count = assessment[5]
            view.assessment_current = assessment[1] == (version[0] if version else None)
            view.matches = [
                Match(*values) for values in connection.execute(
                    """SELECT term_group, term, field, start_offset, end_offset, surface, method, status, note
                       FROM keyword_matches WHERE assessment_id = ? ORDER BY field, start_offset""",
                    (assessment[0],),
                )
            ]
        group = connection.execute(
            """SELECT grp.id, grp.representative_article_id,
                      (SELECT COUNT(*) FROM duplicate_members WHERE group_id = grp.id)
               FROM duplicate_members AS member JOIN duplicate_groups AS grp ON grp.id = member.group_id
               WHERE member.article_id = ? AND grp.status = 'active'""",
            (article_id,),
        ).fetchone()
        if group:
            others = group[2] - 1
            copies = f"{others} other cop{'y' if others == 1 else 'ies'}"
            if group[1] == article_id:
                view.duplicate = f"Duplicate group {group[0]}: this article represents the group ({copies})."
            elif group[1] is None:
                view.duplicate = f"Duplicate group {group[0]} ({copies}): no representative chosen yet."
            else:
                rep = connection.execute("SELECT collection_id FROM articles WHERE id = ?", (group[1],)).fetchone()[0]
                view.duplicate = f"Duplicate group {group[0]} ({copies}): {rep} represents the group."
        view.initial = effective(connection, article_id, "initial")
        view.fulltext = effective(connection, article_id, "fulltext")
        note = connection.execute(
            "SELECT note FROM screening_notes WHERE article_id = ? ORDER BY id DESC LIMIT 1", (article_id,)
        ).fetchone()
        view.note = note[0] if note else ""
        research = connection.execute(
            "SELECT research_id FROM research_ids WHERE article_id = ?", (article_id,)
        ).fetchone()
        view.research_id = research[0] if research else None
        view.history = connection.execute(
            """SELECT recorded_at, stage, action, reason_code, detail FROM screening_events
               WHERE article_id = ? ORDER BY id DESC""",
            (article_id,),
        ).fetchall()
        view.queue = _queue(assessment is not None, view.initial, view.fulltext, assessment[2] if assessment else None)
        view.revisions = connection.execute(
            "SELECT revision, recorded_at, completeness, origin FROM article_versions WHERE article_id = ? ORDER BY revision",
            (article_id,),
        ).fetchall()
        if view.fulltext and view.fulltext.action == "include" and view.fulltext.version_id:
            row = connection.execute(
                "SELECT revision FROM article_versions WHERE id = ?", (view.fulltext.version_id,)).fetchone()
            view.included_revision = row[0] if row else None
    return view
