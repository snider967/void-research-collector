"""The research log, outlet totals, and the files made from them.

Every number comes from the database. Totals use the article version that was
on screen when each article was included at full text, and the reconciliation
check adds up the log's own rows and compares them with the screening totals,
so the two can never silently disagree. Sample-source articles are listed in
the log, marked as samples, and never counted in outlet totals.

Reports from the current data are always labelled preliminary. Only a final
snapshot, which can be made after the study period ends, gives final numbers.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from .database import connect, utc_now
from .office import stamp, to_csv, to_docx, to_xlsx
from .research.counting import VERSION as COUNTING_VERSION, count_words
from .research.screening import REASON_LABELS, effective_all, included_totals
from .research.workspace import QUEUES, STATUS_LABELS, _queue

PUBLISHER_ORDER = ("cbc", "ctv", "global")
DOCX_OUTLETS = {"cbc": "CBC", "ctv": "CTV", "global": "Global"}
LIMITATIONS = (
    "A completed search pass means one route finished searching one period. It does not show that every "
    "article from that period was found.",
    "Article text is downloaded only from Global News and CTV News, for private study. CBC articles are found "
    "by link only and are not downloaded.",
)
ACTION_WORDS = {"include": "Included", "exclude": "Excluded", "defer": "Deferred"}


@dataclass
class LogRow:
    collection_id: str
    research_id: str
    outlet: str
    source_slug: str
    sample: bool
    headline: str
    url: str
    published: str
    date_source: str
    first_seen: str
    retrieval_state: str
    automated: str
    initial: str
    initial_reason: str
    fulltext: str
    fulltext_reason: str
    status: str
    duplicate_group: str
    representative: str
    included_revision: str
    words: int | None
    gender_terms: str
    education_terms: str
    note: str
    author: str = ""
    discovery_runs: str = ""
    retrieval_problem: str = ""


LOG_HEADER = [
    "Collection ID", "Research ID", "Outlet", "Sample (not counted)", "Headline", "Original URL", "Published",
    "Date source", "First saved (UTC)", "Text", "Automated check", "Initial decision", "Initial reason",
    "Full-text decision", "Full-text reason", "Current status", "Duplicate group", "Represents group",
    "Counted revision", "Counted words", "Queer and gender-related terms", "Education terms", "Note",
    "Author", "Discovery runs", "Retrieval problem",
]


def _decision_words(decision) -> tuple[str, str]:
    if decision is None:
        return "", ""
    return ACTION_WORDS.get(decision.action, decision.action), REASON_LABELS.get(decision.reason_code or "", "")


def research_log(database: Path) -> list[LogRow]:
    rows = []
    with closing(connect(database)) as connection:
        # A fixed number of queries whatever the collection size, then one pass per article.
        assessments = {row[0]: row[1:] for row in connection.execute(
            """SELECT a.article_id, a.id, a.automated_status FROM assessments AS a
               JOIN (SELECT article_id, MAX(id) AS id FROM assessments GROUP BY article_id) AS latest
                 ON latest.id = a.id""")}
        matched: dict[int, list[tuple[str, str]]] = {}
        for assessment_id, group_name, term in connection.execute(
                """SELECT k.assessment_id, k.term_group, k.term FROM keyword_matches AS k
                   JOIN (SELECT MAX(id) AS id FROM assessments GROUP BY article_id) AS latest
                     ON latest.id = k.assessment_id"""):
            matched.setdefault(assessment_id, []).append((group_name, term))
        decisions = effective_all(connection)
        research_ids = {row[0]: row[1:] for row in connection.execute(
            "SELECT article_id, research_id FROM research_ids")}
        groups = {row[0]: row[1:] for row in connection.execute(
            """SELECT m.article_id, g.id, g.representative_article_id FROM duplicate_members AS m
               JOIN duplicate_groups AS g ON g.id = m.group_id WHERE g.status = 'active'""")}
        notes = {row[0]: row[1:] for row in connection.execute(
            """SELECT n.article_id, n.note FROM screening_notes AS n
               JOIN (SELECT article_id, MAX(id) AS id FROM screening_notes GROUP BY article_id) AS latest
                 ON latest.id = n.id""")}
        runs: dict[int, list[str]] = {}
        for article_id, run_id in connection.execute(
                "SELECT DISTINCT article_id, run_id FROM discovery_records WHERE article_id IS NOT NULL "
                "ORDER BY article_id, run_id"):
            runs.setdefault(article_id, []).append(str(run_id))
        for (article_id, cid, slug, kind, outlet, headline, url, published, date_source, first_seen,
             state, byline, problem) in connection.execute(
            """SELECT a.id, a.collection_id, a.source_slug, s.kind, s.display_name, a.headline, a.canonical_url,
                      a.published_date, a.published_date_source, a.first_seen_at, a.retrieval_state, a.byline,
                      a.retrieval_detail
               FROM articles AS a JOIN sources AS s ON s.slug = a.source_slug
               WHERE a.project_id = 1 AND a.origin != 'foundation_demo' ORDER BY a.id"""
        ).fetchall():
            assessment = assessments.get(article_id)
            initial = decisions.get((article_id, "initial"))
            fulltext = decisions.get((article_id, "fulltext"))
            research = research_ids.get(article_id)
            group = groups.get(article_id)
            terms = {"gender": set(), "education": set()}
            if assessment:
                for group_name, term in matched.get(assessment[0], ()):
                    terms.setdefault(group_name, set()).add(term)
            note = notes.get(article_id)
            queue = _queue(assessment is not None, initial, fulltext, assessment[1] if assessment else None)
            words = revision = None
            if queue == "included" and fulltext.version_id:
                revision, words = _version_words(connection, fulltext.version_id)
            initial_words, fulltext_words = _decision_words(initial), _decision_words(fulltext)
            rows.append(LogRow(
                cid, research[0] if research else "", outlet, slug, kind != "publisher", headline or "", url or "",
                published or "", date_source or "", (first_seen or "")[:19], state,
                STATUS_LABELS.get(assessment[1], "") if assessment else "Not checked yet",
                *initial_words, *fulltext_words, QUEUES[queue],
                str(group[0]) if group else "", ("Yes" if group[1] == article_id else "No") if group else "",
                str(revision or ""), words, "; ".join(sorted(terms["gender"])),
                "; ".join(sorted(terms["education"])), note[0] if note else "",
                byline or "", "; ".join(runs.get(article_id, ())), problem or "",
            ))
    return rows


def _version_words(connection: sqlite3.Connection, version_id: int) -> tuple[int, int]:
    revision, body = connection.execute(
        "SELECT revision, body_text FROM article_versions WHERE id = ?", (version_id,)).fetchone()
    row = connection.execute(
        "SELECT word_count FROM version_word_counts WHERE version_id = ? AND algorithm = ?",
        (version_id, COUNTING_VERSION)).fetchone()
    return revision, row[0] if row else count_words(body)


def _cells(row: LogRow) -> list:
    return [row.collection_id, row.research_id, row.outlet, "Yes" if row.sample else "No", row.headline, row.url,
            row.published, row.date_source, row.first_seen, row.retrieval_state.replace("_", " "), row.automated,
            row.initial, row.initial_reason, row.fulltext, row.fulltext_reason, row.status, row.duplicate_group,
            row.representative, row.included_revision, row.words if row.words is not None else "", row.gender_terms,
            row.education_terms, row.note, row.author, row.discovery_runs, row.retrieval_problem]


@dataclass
class Totals:
    outlets: list[tuple[str, int, int]]  # name, articles, words
    articles: int
    words: int
    problems: list[str]
    reconciled: bool
    samples_included: int


def current_totals(database: Path, log: list[LogRow] | None = None) -> Totals:
    """Outlet totals with a reconciliation against the log's own rows."""
    log = research_log(database) if log is None else log
    screening, problems = included_totals(database)
    by_name = {total.outlet: total for total in screening}
    mismatches = []
    outlets = []
    for total in screening:
        rows = [r for r in log if not r.sample and r.outlet == total.outlet and r.status == QUEUES["included"]]
        words = sum(r.words or 0 for r in rows)
        if (len(rows), words) != (total.articles, total.words):
            mismatches.append(f"{total.outlet}: the log lists {len(rows)} articles and {words:,} words, "
                              f"but screening counts {total.articles} and {total.words:,}.")
        outlets.append((total.outlet, total.articles, total.words))
    extra = {r.outlet for r in log if not r.sample and r.status == QUEUES["included"]} - set(by_name)
    mismatches.extend(f"{name} has included articles but is not a study outlet." for name in sorted(extra))
    samples = sum(1 for r in log if r.sample and r.status == QUEUES["included"])
    return Totals(outlets, sum(o[1] for o in outlets), sum(o[2] for o in outlets), problems + mismatches,
                  not (problems or mismatches), samples)


def period(database: Path) -> tuple[date, date, str]:
    with closing(connect(database)) as connection:
        start, end, zone = connection.execute(
            "SELECT start_date, end_date, timezone FROM projects WHERE id = 1").fetchone()
    return date.fromisoformat(start), date.fromisoformat(end), zone


def local_today(zone: str) -> date:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(zone)).date()
    except Exception:  # no time zone data: fall back to the Mac's own date
        return date.today()


def _scope_lines(database: Path, label: str, created: str, extra: list[str] = ()) -> list[str]:
    start, end, _ = period(database)
    return [
        f"{label.upper()}. Generated {created}.",
        f"Study period: {start:%B %-d, %Y} to {end:%B %-d, %Y}. Outlets: CBC News, CTV News and Global News.",
        f"Articles counted: included at full-text screening, one copy per duplicate group. Words: the main body "
        f"of the included version, counted with method {COUNTING_VERSION}.",
        *extra,
    ]


def record_export(database: Path, fmt: str, label: str, counts: dict, payload: bytes, snapshot_id: int | None = None) -> None:
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO export_history (snapshot_id, format, label, created_at, counts_json, sha256) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (snapshot_id, fmt, label.lower(), utc_now(), json.dumps(counts, sort_keys=True), hashlib.sha256(payload).hexdigest()))


def log_csv(database: Path) -> bytes:
    log = research_log(database)
    payload = to_csv(LOG_HEADER, [_cells(row) for row in log])
    record_export(database, "research-log.csv", "preliminary", {"rows": len(log)}, payload)
    return payload


def log_xlsx(database: Path) -> bytes:
    log = research_log(database)
    totals = current_totals(database, log)
    created = stamp()
    widths = [14, 12, 14, 10, 48, 40, 12, 12, 20, 16, 26, 14, 30, 14, 30, 22, 10, 10, 10, 10, 30, 30, 40, 24, 14, 40]
    articles = [LOG_HEADER] + [_cells(row) for row in log]
    included = [LOG_HEADER] + [_cells(row) for row in log if row.status == QUEUES["included"]]
    excluded = [LOG_HEADER] + [_cells(row) for row in log if row.status == QUEUES["excluded"]]
    total_rows = [["Outlet", "Articles", "Words"]] + [[n, a, w] for n, a, w in totals.outlets]
    total_rows.append(["Total", totals.articles, totals.words])
    about = [["Research Collector research log"]] + [[line] for line in _scope_lines(database, "Preliminary", created)]
    about += [[line] for line in LIMITATIONS]
    about.append(["Reconciliation: " + ("the totals match the included articles in this log." if totals.reconciled
                                        else "PROBLEM: " + " ".join(totals.problems))])
    if totals.samples_included:
        about.append([f"{totals.samples_included} sample article(s) are included in the log but never counted."])
    payload = to_xlsx([("All articles", articles, widths), ("Included", included, widths),
                       ("Excluded", excluded, widths), ("Totals", total_rows, [24, 12, 12]), ("About", about, [120])])
    record_export(database, "research-log.xlsx", "preliminary", {"rows": len(log), "included": totals.articles}, payload)
    return payload


def outlet_docx(database: Path, outlets: list[tuple[str, int, int]], label: str, created: str,
                extra: list[str] = (), snapshot_id: int | None = None) -> bytes:
    rows = [[DOCX_OUTLETS.get(slug_for(name), name), articles, words] for name, articles, words in outlets]
    rows.append(["Total", sum(r[1] for r in rows), sum(r[2] for r in rows)])
    after = ["Limitations: " + " ".join(LIMITATIONS)]
    payload = to_docx(
        "Articles and words by outlet", _scope_lines(database, label, created, list(extra)),
        ["Outlet", "Articles", "Words"], rows, after, numeric={1, 2}, bold_last=True)
    record_export(database, "outlet-table.docx", label, {"articles": rows[-1][1], "words": rows[-1][2]}, payload,
                  snapshot_id)
    return payload


def slug_for(name: str) -> str:
    return {"CBC News": "cbc", "CTV News": "ctv", "Global News": "global"}.get(name, name)


def current_docx(database: Path) -> bytes:
    totals = current_totals(database)
    extra = [] if totals.reconciled else ["WARNING: the totals do not reconcile. " + " ".join(totals.problems)]
    return outlet_docx(database, totals.outlets, "Preliminary", stamp(), extra)
