"""Automated assessment: date, language, written content and both keyword groups.

An assessment is evidence for the researcher, never a screening decision.
Statuses:
- meets_criteria: every check passed on complete text. Still needs both
  human screening stages.
- mismatch: an objective mismatch was demonstrated (a confirmed date outside
  the study period, clearly non-English text, or complete text with no
  candidate match at all in a keyword group). It is reviewable and reversible.
- needs_review: something is uncertain (unknown date, incomplete text,
  uncertain language, or only fuzzy or ambiguous matches).
- unresolved: there is no text to assess.

Assessments are append-only. Re-running with the same inputs returns the
existing assessment. A changed input or criteria version creates a new one
and never touches screening decisions.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from ..articles import record_event
from ..database import connect, utc_now
from . import counting, language
from .duplicates import refresh_group_of
from .criteria import GROUPS, GROUP_LABELS, IMPLEMENTATION_SETTINGS, alias_texts, criteria_terms
from .matching import Matcher, geographic_evidence, group_results

CONFIRMED_DATE_SOURCES = ("researcher", "extracted")
_MATCHERS: dict[int, Matcher] = {}  # criteria versions are immutable, so a matcher can be reused


@dataclass(frozen=True)
class AssessmentSummary:
    collection_id: str
    assessment_id: int
    status: str
    reasons: list[dict]
    created: bool


def latest_config(connection: sqlite3.Connection) -> tuple[int, dict]:
    config_id, document = connection.execute(
        "SELECT id, criteria_json FROM config_versions WHERE project_id = 1 ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    return config_id, json.loads(document)


def set_publication_date(database: Path, collection_id: str, value: date | None, source: str = "researcher") -> None:
    """Record the article's original publication date and where it came from."""
    if source not in ("researcher", "extracted", "hint"):
        raise ValueError("unknown date source")
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        record_publication_date(connection, collection_id, value, source, utc_now())


def record_publication_date(
    connection: sqlite3.Connection, collection_id: str, value: date | None, source: str, now: str,
) -> None:
    """set_publication_date inside the caller's transaction."""
    if source not in ("researcher", "extracted", "hint"):
        raise ValueError("unknown date source")
    row = connection.execute(
        "SELECT id FROM articles WHERE project_id = 1 AND collection_id = ?", (collection_id,)
    ).fetchone()
    if row is None:
        raise LookupError("unknown collection ID")
    if value and value > study_today(connection):
        raise ValueError("A publication date cannot be in the future.")
    text = value.isoformat() if value else None
    connection.execute(
        "UPDATE articles SET published_date = ?, published_date_source = ? WHERE id = ?",
        (text, source if value else None, row[0]),
    )
    record_event(connection, row[0], "publication_date", None, None, f"{text or 'cleared'} ({source})", now)
    refresh_group_of(connection, row[0], now)


def study_today(connection: sqlite3.Connection) -> date:
    """Today's date in the study's time zone (the computer's date if time zone data is missing)."""
    zone = connection.execute("SELECT timezone FROM projects WHERE id = 1").fetchone()[0]
    try:
        return datetime.now(ZoneInfo(zone)).date()
    except Exception:
        return date.today()


def _date_result(published: str | None, source: str | None, start: date, end: date) -> str:
    if published is None or source not in CONFIRMED_DATE_SOURCES:
        return "unknown"
    return "in_period" if start <= date.fromisoformat(published) <= end else "out_of_period"


def evaluate(headline, body, completeness, published, date_source, rules, settings, matcher=None) -> dict:
    """Pure evaluation. Returns every result needed to store an assessment."""
    start, end = (date.fromisoformat(value) for value in rules["study_period"])
    matcher = matcher or Matcher(criteria_terms(rules), settings, alias_texts(rules))
    fields = {"headline": headline, "body": body}
    matches = matcher.find(fields)
    groups = group_results(matches, GROUPS)
    date_result = _date_result(published, date_source, start, end)
    content = "no_text" if body is None else completeness
    lang = language.detect(body) if body is not None else None
    lang_label = lang.label if lang else "no_text"

    reasons = []

    def add(kind, code, detail):
        reasons.append({"kind": kind, "code": code, "detail": detail})

    if date_result == "out_of_period":
        add("mismatch", "outside_date_range",
            f"Published {published}, outside {start.isoformat()} to {end.isoformat()}.")
    elif date_result == "unknown":
        add("review", "date_unknown", "The original publication date is not confirmed.")
    if lang_label == "not_english" and content == "complete":
        add("mismatch", "not_english", "The text reads as French, not English.")
    elif lang_label == "not_english":  # part of a text is not enough to rule an article out
        add("review", "language_uncertain", "The available text reads as French; the full text is needed to confirm.")
    elif lang_label == "uncertain":
        add("review", "language_uncertain", "The language check could not confirm English.")
    if content == "incomplete":
        add("review", "text_incomplete", "Only part of the text is available.")
    elif content == "no_text":
        add("review", "no_text", "No article text is available yet.")
    for group in GROUPS:
        label = GROUP_LABELS[group]
        if groups[group] == "review":
            add("review", f"{group}_review", f"{label}: only uncertain matches. Confirm them.")
        elif groups[group] == "not_met":
            if content == "complete":
                add("mismatch", "keyword_criteria", f"{label}: no match in the complete text.")
            else:
                add("review", f"{group}_not_found", f"{label}: no match yet, but the text is not complete.")

    if any(reason["kind"] == "mismatch" for reason in reasons):
        status = "mismatch"
    elif content == "no_text":
        status = "unresolved"
    elif reasons:
        status = "needs_review"
    else:
        status = "meets_criteria"

    return {
        "matches": matches, "groups": groups, "date_result": date_result, "content": content,
        "language": lang.as_dict() if lang else {"label": "no_text", "version": language.VERSION},
        "language_label": lang_label, "reasons": reasons, "status": status,
        "geography": [
            {"term": m.term, "field": m.field, "start": m.start, "end": m.end, "surface": m.surface}
            for m in geographic_evidence(fields, settings)
        ],
        "word_count": counting.count_words(body) if body is not None else None,
    }


def assess_article(database: Path, collection_id: str) -> AssessmentSummary:
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT id, headline, published_date, published_date_source FROM articles
               WHERE project_id = 1 AND collection_id = ?""",
            (collection_id,),
        ).fetchone()
        if row is None:
            raise LookupError("unknown collection ID")
        return _assess(connection, collection_id, row, now)


def assess_all(database: Path) -> list[AssessmentSummary]:
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            """SELECT collection_id, id, headline, published_date, published_date_source FROM articles
               WHERE project_id = 1 AND origin != 'foundation_demo' ORDER BY id"""
        ).fetchall()
        config = latest_config(connection)  # read once; the transaction keeps it fixed
        return [_assess(connection, row[0], row[1:], now, config) for row in rows]


def _inputs(config_id, settings, digest, completeness, headline, published, date_source) -> str:
    """Everything an assessment depends on. A different value means the article needs checking again."""
    algorithms = "+".join(settings[k] for k in ("matching_version", "language_version", "word_count_version"))
    return sha256(json.dumps(
        [config_id, algorithms, digest, completeness, headline, published, date_source], ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def stale_articles(database: Path) -> list[str]:
    """Collection IDs whose latest check was made before their text, date, headline or criteria changed."""
    with closing(connect(database)) as connection:
        config_id, document = latest_config(connection)
        settings = document["implementation_settings"]
        rows = connection.execute(
            """SELECT a.collection_id, a.headline, a.published_date, a.published_date_source,
                      v.content_sha256, v.completeness, s.inputs_sha256
               FROM articles AS a
               JOIN assessments AS s ON s.id = (SELECT MAX(id) FROM assessments WHERE article_id = a.id)
               LEFT JOIN article_versions AS v ON v.id = (
                   SELECT id FROM article_versions WHERE article_id = a.id ORDER BY revision DESC LIMIT 1)
               WHERE a.project_id = 1 AND a.origin != 'foundation_demo' ORDER BY a.id"""
        ).fetchall()
    return [cid for cid, headline, published, source, digest, completeness, inputs in rows
            if _inputs(config_id, settings, digest, completeness, headline, published, source) != inputs]


def _assess(connection, collection_id, row, now, config=None) -> AssessmentSummary:
    article_id, headline, published, date_source = row
    config_id, document = config or latest_config(connection)
    rules, settings = document["approved_rules"], document["implementation_settings"]
    _check_code_versions(settings)
    # The text itself is read only when the article needs a new assessment, so an
    # unchanged collection is checked from small metadata alone.
    version = connection.execute(
        """SELECT id, completeness, content_sha256 FROM article_versions
           WHERE article_id = ? ORDER BY revision DESC LIMIT 1""",
        (article_id,),
    ).fetchone()
    version_id, completeness, digest = version if version else (None, None, None)
    algorithms = "+".join(settings[k] for k in ("matching_version", "language_version", "word_count_version"))
    inputs = _inputs(config_id, settings, digest, completeness, headline, published, date_source)
    # Only the latest check is reused: an older one with the same inputs is out of
    # date once anything changed after it, so the article is checked again.
    existing = connection.execute(
        """SELECT id, automated_status, reasons_json, inputs_sha256 FROM assessments
           WHERE article_id = ? ORDER BY id DESC LIMIT 1""",
        (article_id,),
    ).fetchone()
    if existing and existing[3] == inputs:
        return AssessmentSummary(collection_id, existing[0], existing[1], json.loads(existing[2]), False)

    body = connection.execute(
        "SELECT body_text FROM article_versions WHERE id = ?", (version_id,)
    ).fetchone()[0] if version_id is not None else None
    matcher = _MATCHERS.get(config_id)
    if matcher is None:
        matcher = _MATCHERS[config_id] = Matcher(criteria_terms(rules), settings, alias_texts(rules))
    result = evaluate(headline, body, completeness, published, date_source, rules, settings, matcher)
    previous = connection.execute(
        "SELECT automated_status FROM assessments WHERE article_id = ? ORDER BY id DESC LIMIT 1", (article_id,)
    ).fetchone()
    decided = connection.execute(
        "SELECT 1 FROM screening_events WHERE article_id = ? LIMIT 1", (article_id,)
    ).fetchone()
    if previous and decided and previous[0] != result["status"]:
        result["reasons"].append({
            "kind": "info", "code": "changed_after_decision",
            "detail": f"The automated result changed from {previous[0]} to {result['status']} after a "
                      "screening decision. The decision is unchanged. Check it.",
        })
    if version_id is not None:
        connection.execute(
            "INSERT OR IGNORE INTO version_word_counts VALUES (?, ?, ?)",
            (version_id, settings["word_count_version"], result["word_count"]),
        )
    assessment_id = connection.execute(
        """INSERT INTO assessments (article_id, version_id, config_id, algorithms, inputs_sha256, date_result,
               language_result, content_result, gender_result, education_result, automated_status,
               reasons_json, language_json, geography_json, word_count, evaluated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (article_id, version_id, config_id, algorithms, inputs, result["date_result"], result["language_label"],
         result["content"], result["groups"]["gender"], result["groups"]["education"], result["status"],
         json.dumps(result["reasons"], ensure_ascii=False), json.dumps(result["language"]),
         json.dumps(result["geography"], ensure_ascii=False), result["word_count"], now),
    ).lastrowid
    connection.executemany(
        """INSERT INTO keyword_matches (assessment_id, term_group, source_entry, term, field, start_offset,
               end_offset, surface, method, status, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(assessment_id, m.group, m.source_entry, m.term, m.field, m.start, m.end, m.surface, m.method,
          m.status, m.note) for m in result["matches"]],
    )
    return AssessmentSummary(collection_id, assessment_id, result["status"], result["reasons"], True)


def _check_code_versions(settings: dict) -> None:
    current = IMPLEMENTATION_SETTINGS
    for key in ("matching_version", "language_version", "word_count_version"):
        if settings[key] != current[key]:
            raise RuntimeError(
                f"The stored criteria use {key} {settings[key]}, but this build has {current[key]}. "
                "Record a new criteria version before assessing."
            )
