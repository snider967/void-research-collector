"""Both human screening stages, notes, permanent research IDs and outlet totals.

Decisions are append-only events. Undo adds an event that reverses the
latest effective decision of a stage, so the full history stays. The
automated assessment never writes a decision.

Rules:
- An exclusion needs a reason. "Other" needs a written explanation.
- Full-text screening needs an initial-stage include first.
- A full-text include needs the complete text, and if the article is in a
  duplicate group, it must be the group's representative.
- The first full-text include assigns a permanent research ID (NB-000001).
  The ID is kept if the article is later excluded and reused if it returns.
"""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from ..database import EXCLUSION_REASONS, connect, utc_now

REASON_LABELS = {
    "outside_date_range": "Published outside the study period",
    "not_english": "Not in English",
    "keyword_criteria": "Does not address both categories (needs a keyword from each list)",
    "not_nb_focus": "No New Brunswick focus",
    "duplicate": "Duplicate copy of another article",
    "video_only": "Video only, no written article",
    "other": "Other (explain in the note)",
}
STAGE_LABELS = {"initial": "Initial screening", "fulltext": "Full-text screening"}
assert set(REASON_LABELS) == set(EXCLUSION_REASONS)


@dataclass(frozen=True)
class Effective:
    event_id: int
    action: str
    reason_code: str | None
    version_id: int | None


@dataclass(frozen=True)
class DecisionResult:
    status: str  # recorded, unchanged or refused
    message: str
    research_id: str | None = None


def effective(connection: sqlite3.Connection, article_id: int, stage: str) -> Effective | None:
    """The current decision of one stage, after applying undos in order."""
    stack: list[Effective] = []
    for event_id, action, reason, version_id, prior in connection.execute(
        """SELECT id, action, reason_code, version_id, prior_event_id FROM screening_events
           WHERE article_id = ? AND stage = ? ORDER BY id""",
        (article_id, stage),
    ):
        if action == "undo":
            if stack and stack[-1].event_id == prior:
                stack.pop()
        else:
            stack.append(Effective(event_id, action, reason, version_id))
    return stack[-1] if stack else None


def effective_all(connection: sqlite3.Connection) -> dict[tuple[int, str], Effective]:
    """The current decision of every article and stage, in one pass.

    Applies the same rule as effective(), replaying each stage's events in id order.
    """
    stacks: dict[tuple[int, str], list[Effective]] = {}
    for event_id, article_id, stage, action, reason, version_id, prior in connection.execute(
        """SELECT id, article_id, stage, action, reason_code, version_id, prior_event_id
           FROM screening_events ORDER BY id"""
    ):
        stack = stacks.setdefault((article_id, stage), [])
        if action == "undo":
            if stack and stack[-1].event_id == prior:
                stack.pop()
        else:
            stack.append(Effective(event_id, action, reason, version_id))
    return {key: stack[-1] for key, stack in stacks.items() if stack}


def _article(connection, collection_id):
    row = connection.execute(
        "SELECT id FROM articles WHERE project_id = 1 AND collection_id = ?", (collection_id,)
    ).fetchone()
    if row is None:
        raise LookupError("unknown collection ID")
    return row[0]


def _group_block(connection, article_id) -> str | None:
    row = connection.execute(
        """SELECT grp.id, grp.representative_article_id FROM duplicate_members AS member
           JOIN duplicate_groups AS grp ON grp.id = member.group_id
           WHERE member.article_id = ? AND grp.status = 'active'""",
        (article_id,),
    ).fetchone()
    if row is None:
        return None
    if row[1] is None:
        return "This article has duplicate copies. Choose which copy represents the group first."
    if row[1] != article_id:
        return "Another copy represents this duplicate group. Include that copy instead."
    return None


def record_decision(
    database: Path, collection_id: str, stage: str, action: str,
    reason_code: str | None = None, detail: str | None = None,
) -> DecisionResult:
    if stage not in STAGE_LABELS or action not in ("include", "exclude", "defer"):
        raise ValueError("unknown stage or action")
    detail = (detail or "").strip() or None
    if action == "exclude":
        if reason_code not in EXCLUSION_REASONS:
            return DecisionResult("refused", "Choose a reason for the exclusion.")
        if reason_code == "other" and not detail:
            return DecisionResult("refused", "Explain the reason in the note when you choose Other.")
    else:
        reason_code = None
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        article_id = _article(connection, collection_id)
        current = effective(connection, article_id, stage)
        if current and current.action == action and current.reason_code == reason_code and not detail:
            return DecisionResult("unchanged", "This decision is already recorded.")
        version = connection.execute(
            "SELECT id, completeness FROM article_versions WHERE article_id = ? ORDER BY revision DESC LIMIT 1",
            (article_id,),
        ).fetchone()
        if stage == "fulltext":
            initial = effective(connection, article_id, "initial")
            if initial is None or initial.action != "include":
                return DecisionResult("refused", "Include the article in initial screening first.")
            if action == "include":
                if version is None or version[1] != "complete":
                    return DecisionResult("refused", "Full-text inclusion needs the article's complete text.")
                block = _group_block(connection, article_id)
                if block:
                    return DecisionResult("refused", block)
        else:
            full = effective(connection, article_id, "fulltext")
            if action != "include" and full and full.action == "include":
                return DecisionResult("refused", "Undo the full-text inclusion first.")
        assessment = connection.execute(
            "SELECT id FROM assessments WHERE article_id = ? ORDER BY id DESC LIMIT 1", (article_id,)
        ).fetchone()
        event_id = connection.execute(
            """INSERT INTO screening_events (article_id, version_id, assessment_id, stage, action, reason_code,
                   detail, actor, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'researcher', ?)""",
            (article_id, version[0] if version else None, assessment[0] if assessment else None, stage, action,
             reason_code, detail, now),
        ).lastrowid
        research_id = None
        if stage == "fulltext" and action == "include":
            research_id = _research_id(connection, article_id, event_id, now)
        return DecisionResult("recorded", f"{STAGE_LABELS[stage]}: {action} recorded.", research_id)


def _research_id(connection, article_id, event_id, now) -> str:
    row = connection.execute("SELECT research_id FROM research_ids WHERE article_id = ?", (article_id,)).fetchone()
    if row:
        return row[0]
    value = connection.execute(
        "UPDATE id_counters SET next_value = next_value + 1 WHERE project_id = 1 AND kind = 'NB' "
        "RETURNING next_value - 1"
    ).fetchone()[0]
    research_id = f"NB-{value:06d}"
    connection.execute("INSERT INTO research_ids VALUES (?, ?, ?, ?)", (article_id, research_id, event_id, now))
    return research_id


def undo(database: Path, collection_id: str, stage: str) -> DecisionResult:
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        article_id = _article(connection, collection_id)
        current = effective(connection, article_id, stage)
        if current is None:
            return DecisionResult("refused", "There is no decision to undo at this stage.")
        if stage == "initial" and current.action == "include":
            full = effective(connection, article_id, "fulltext")
            if full and full.action == "include":
                return DecisionResult("refused", "Undo the full-text inclusion first.")
        connection.execute(
            """INSERT INTO screening_events (article_id, stage, action, prior_event_id, actor, recorded_at)
               VALUES (?, ?, 'undo', ?, 'researcher', ?)""",
            (article_id, stage, current.event_id, now),
        )
        return DecisionResult("recorded", f"{STAGE_LABELS[stage]}: the last decision was undone.")


def save_note(database: Path, collection_id: str, note: str) -> bool:
    """Save the article's screening note. Every saved version is kept."""
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        article_id = _article(connection, collection_id)
        latest = connection.execute(
            "SELECT note FROM screening_notes WHERE article_id = ? ORDER BY id DESC LIMIT 1", (article_id,)
        ).fetchone()
        if (latest[0] if latest else "") == note:
            return False
        connection.execute("INSERT INTO screening_notes (article_id, note, recorded_at) VALUES (?, ?, ?)",
                           (article_id, note, now))
        return True


def screening_state(database: Path, collection_id: str) -> dict:
    with closing(connect(database)) as connection:
        article_id = _article(connection, collection_id)
        note = connection.execute(
            "SELECT note FROM screening_notes WHERE article_id = ? ORDER BY id DESC LIMIT 1", (article_id,)
        ).fetchone()
        research = connection.execute(
            "SELECT research_id FROM research_ids WHERE article_id = ?", (article_id,)
        ).fetchone()
        return {
            "initial": effective(connection, article_id, "initial"),
            "fulltext": effective(connection, article_id, "fulltext"),
            "note": note[0] if note else "",
            "research_id": research[0] if research else None,
        }


@dataclass
class OutletTotal:
    outlet: str
    articles: int = 0
    words: int = 0


def included_totals(database: Path, *, include_samples: bool = False) -> tuple[list[OutletTotal], list[str]]:
    """Preliminary totals per outlet for articles included at full text.

    Words come from the version that was on screen when the article was
    included. Returns the totals and a list of problems that must be resolved
    before the numbers can be final, such as two included copies of one story.
    Sample-source articles never count toward outlet totals. Tests may ask
    for them separately with include_samples.
    """
    from .counting import VERSION, count_words

    totals: dict[str, OutletTotal] = {}
    problems: list[str] = []
    with closing(connect(database)) as connection:
        outlets = connection.execute(
            "SELECT slug, display_name FROM sources WHERE kind = 'publisher' ORDER BY display_name"
        ).fetchall()
        for slug, name in outlets:
            totals[slug] = OutletTotal(name)
        groups: dict[int, list[str]] = {}
        if include_samples:
            totals["synthetic"] = OutletTotal("Sample source (not counted)")
        kinds = "('publisher', 'synthetic')" if include_samples else "('publisher')"
        decisions = effective_all(connection)
        for article_id, collection_id, slug in connection.execute(
            f"""SELECT article.id, article.collection_id, article.source_slug FROM articles AS article
                JOIN sources AS source ON source.slug = article.source_slug
                WHERE article.project_id = 1 AND source.kind IN {kinds} ORDER BY article.id"""
        ).fetchall():
            decision = decisions.get((article_id, "fulltext"))
            initial = decisions.get((article_id, "initial"))
            if not (decision and decision.action == "include" and initial and initial.action == "include"):
                continue
            row = connection.execute(
                "SELECT word_count FROM version_word_counts WHERE version_id = ? AND algorithm = ?",
                (decision.version_id, VERSION),
            ).fetchone()
            if row is None:
                body = connection.execute(
                    "SELECT body_text FROM article_versions WHERE id = ?", (decision.version_id,)
                ).fetchone()[0]
                row = (count_words(body),)
            total = totals[slug]
            total.articles += 1
            total.words += row[0]
            group = connection.execute(
                """SELECT grp.id, grp.representative_article_id FROM duplicate_members AS member
                   JOIN duplicate_groups AS grp ON grp.id = member.group_id
                   WHERE member.article_id = ? AND grp.status = 'active'""",
                (article_id,),
            ).fetchone()
            if group:
                groups.setdefault(group[0], []).append(collection_id)
                if group[1] != article_id:
                    problems.append(f"{collection_id} is included but is not its duplicate group's representative.")
        for group_id, members in sorted(groups.items()):
            if len(members) > 1:
                problems.append(f"Duplicate group {group_id} has more than one included copy: {', '.join(members)}.")
    return list(totals.values()), problems
