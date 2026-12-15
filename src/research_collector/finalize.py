"""Finalization checks, immutable corpus snapshots and the permitted corpus export.

The checks read the database; none is a decorative tick box. A preliminary
snapshot can be made at any time and is always labelled preliminary. A final
snapshot needs the study period to have ended, every blocking check to pass,
and a written acknowledgement for any check that allows one (for example,
coverage limits that cannot be removed). Snapshots are append-only: making
another one never changes an earlier one.

The corpus export writes one TXT file per included article, named by research
ID, plus a metadata CSV. Text is only exported where the article's route has
both "keeping text" and "export" permitted. Every other article is listed as
restricted, with the reason.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import zipfile

from .backup import latest_backup
from .database import connect, utc_now
from .office import ZIP_TIME, stamp, to_csv
from .permissions import decide, route_by_id
from .office import to_xlsx
from .reports import (COUNTING_VERSION, LOG_HEADER, _cells, _scope_lines, current_totals, local_today, outlet_docx,
                      period, record_export, research_log)
from .research.assessment import latest_config, stale_articles
from .research.screening import effective_all
from .research.workspace import QUEUES

PENDING = ("initial", "review", "initial_deferred", "fulltext", "fulltext_deferred")
UNAVAILABLE = ("discovered", "metadata_available", "retrieval_pending", "retrieval_blocked", "retrieval_failed",
               "text_incomplete")


class FinalizeError(Exception):
    pass


@dataclass
class Check:
    key: str
    title: str
    ok: bool
    detail: str
    blocking: bool  # a blocking check must pass; others may be acknowledged in writing
    action: str = ""  # a link to where it can be fixed


def final_checks(database: Path, today: date | None = None, now: datetime | None = None) -> list[Check]:
    start, end, zone = period(database)
    today = today or local_today(zone)
    log = research_log(database)
    count = lambda *statuses: sum(1 for row in log if row.status in [QUEUES[s] for s in statuses])
    checks = [Check(
        "period", "The study period has ended", today > end,
        f"The study period ends on {end:%B %-d, %Y}." + ("" if today > end else
            " Until then, reports are preliminary and only a preliminary snapshot can be made."),
        True)]
    with closing(connect(database)) as connection:
        active = connection.execute(
            """SELECT COUNT(*) FROM collection_jobs AS j JOIN routes AS r ON r.id = j.route_id
               JOIN sources AS s ON s.slug = r.source_slug
               WHERE s.kind = 'publisher' AND j.state IN ('queued', 'running', 'paused', 'retry_wait')""").fetchone()[0]
        proposed = connection.execute(
            "SELECT COUNT(*) FROM duplicate_candidates WHERE state = 'proposed'").fetchone()[0]
        unchosen = connection.execute(
            "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'active' AND representative_article_id IS NULL"
        ).fetchone()[0]
        unavailable = connection.execute(
            f"""SELECT COUNT(*) FROM articles AS a JOIN sources AS s ON s.slug = a.source_slug
                WHERE a.project_id = 1 AND s.kind = 'publisher' AND a.origin != 'foundation_demo'
                AND a.retrieval_state IN ({",".join("?" * len(UNAVAILABLE))})""", UNAVAILABLE).fetchone()[0]
    checks.append(Check(
        "collection", "Final collection passes are finished, or their limits are acknowledged", False,
        (f"{active} publisher collection job(s) are still unfinished. " if active else "")
        + "Coverage cannot be proven complete: a finished pass does not show that every article was found. "
        "Describe the coverage limits in the acknowledgement.", False, "/sources"))
    unchecked, stale = count("to_check"), len(stale_articles(database))
    checks.append(Check(
        "checked", "Every article has been checked", unchecked == 0 and stale == 0,
        " ".join(([f"{unchecked} article(s) have not been checked yet."] if unchecked else [])
                 + ([f"{stale} article(s) changed since they were checked. Choose Check articles on Screen."]
                    if stale else [])) or "All saved articles were checked.",
        True, "/screen?queue=to_check" if unchecked else "/screen"))
    pending = count(*PENDING)
    checks.append(Check(
        "screening", "Screening is complete", pending == 0,
        f"{pending} article(s) are waiting for a decision or deferred." if pending else "No article is waiting for a decision.",
        False, "/screen"))
    totals = current_totals(database, log)
    duplicate_problems = [p for p in totals.problems if "duplicate" in p.lower()]
    checks.append(Check(
        "duplicates", "Duplicate copies are resolved", proposed == 0 and unchosen == 0 and not duplicate_problems,
        " ".join(([f"{proposed} possible duplicate pair(s) are waiting for a decision."] if proposed else [])
                 + ([f"{unchosen} duplicate group(s) need a representative chosen."] if unchosen else [])
                 + duplicate_problems)
        or "No duplicate pairs are waiting, each group has a representative, and each has at most one included copy.",
        True, "/duplicates"))
    checks.append(Check(
        "unavailable", "Unavailable articles have been reviewed", unavailable == 0,
        f"{unavailable} publisher article(s) have no complete text yet." if unavailable else
        "Every publisher article has text, or was resolved by hand.", False, "/collect"))
    checks.append(Check(
        "reconciliation", "The totals reconcile exactly", totals.reconciled,
        "The outlet totals equal the sum of the included articles in the log." if totals.reconciled
        else " ".join(totals.problems), True, "/reports"))
    backup = latest_backup(database)
    moment = now or datetime.now(UTC)
    fresh = backup is not None and moment - datetime.fromisoformat(backup.created_at) < timedelta(hours=24)
    checks.append(Check(
        "backup", "A verified backup was made in the last 24 hours", fresh,
        f"Last backup: {stamp(datetime.fromisoformat(backup.created_at))}." if backup else "There is no backup yet.",
        True, "/backups"))
    return checks


def can_finalize(checks: list[Check], acknowledgement: str) -> tuple[bool, list[str]]:
    reasons = [c.title for c in checks if c.blocking and not c.ok]
    if any(not c.blocking and not c.ok for c in checks) and len(acknowledgement.strip()) < 20:
        reasons.append("Write an acknowledgement (at least 20 characters) for the checks that did not pass.")
    return not reasons, reasons


@dataclass(frozen=True)
class Member:
    research_id: str
    article_id: int
    version_id: int
    source_slug: str
    word_count: int
    content_sha256: str
    fulltext_event_id: int


def _members(connection) -> list[Member]:
    members = []
    decisions = effective_all(connection)
    for article_id, slug, research_id in connection.execute(
        """SELECT a.id, a.source_slug, r.research_id FROM articles AS a
           JOIN sources AS s ON s.slug = a.source_slug JOIN research_ids AS r ON r.article_id = a.id
           WHERE a.project_id = 1 AND s.kind = 'publisher' ORDER BY r.research_id"""
    ).fetchall():
        fulltext = decisions.get((article_id, "fulltext"))
        initial = decisions.get((article_id, "initial"))
        if not (fulltext and fulltext.action == "include" and initial and initial.action == "include"):
            continue
        body, sha = connection.execute(
            "SELECT body_text, content_sha256 FROM article_versions WHERE id = ?", (fulltext.version_id,)).fetchone()
        row = connection.execute(
            "SELECT word_count FROM version_word_counts WHERE version_id = ? AND algorithm = ?",
            (fulltext.version_id, COUNTING_VERSION)).fetchone()
        from .research.counting import count_words

        members.append(Member(research_id, article_id, fulltext.version_id, slug,
                              row[0] if row else count_words(body), sha, fulltext.event_id))
    return members


def create_snapshot(database: Path, kind: str, acknowledgement: str = "", *, today: date | None = None,
                    now: datetime | None = None) -> int:
    if kind not in ("preliminary", "final"):
        raise ValueError("unknown snapshot kind")
    checks = final_checks(database, today, now)
    if kind == "final":
        ok, reasons = can_finalize(checks, acknowledgement)
        if not ok:
            raise FinalizeError("A final snapshot cannot be made yet: " + "; ".join(reasons) + ".")
    created = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        config_id, _ = latest_config(connection)
        members = _members(connection)
        log_rows = json.dumps([_cells(row) for row in research_log(database)], ensure_ascii=False)
        manifest = json.dumps({
            "kind": kind, "created_at": created, "config_id": config_id, "counting": COUNTING_VERSION,
            "members": [asdict(m) for m in members],
        }, sort_keys=True)
        snapshot_id = connection.execute(
            """INSERT INTO corpus_snapshots (project_id, kind, created_at, config_id, counting_algorithm, checks_json,
                   acknowledgement, manifest_sha256, article_total, word_total) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (kind, created, config_id, COUNTING_VERSION, json.dumps([asdict(c) for c in checks]),
             acknowledgement.strip() or None, hashlib.sha256(manifest.encode()).hexdigest(), len(members),
             sum(m.word_count for m in members)),
        ).lastrowid
        connection.executemany(
            "INSERT INTO snapshot_members VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(snapshot_id, m.research_id, m.article_id, m.version_id, m.source_slug, m.word_count, m.content_sha256,
              m.fulltext_event_id) for m in members])
        connection.execute("INSERT INTO snapshot_logs VALUES (?, ?, ?, ?)",
                           (snapshot_id, json.dumps(LOG_HEADER), log_rows, hashlib.sha256(log_rows.encode()).hexdigest()))
    return snapshot_id


def _snapshot_log(database: Path, snapshot_id: int) -> tuple[Snapshot, list[str], list[list]]:
    """The research log stored with a snapshot; LookupError if it was made before logs were kept."""
    item = snapshot(database, snapshot_id)
    with closing(connect(database)) as connection:
        row = connection.execute("SELECT header_json, rows_json FROM snapshot_logs WHERE snapshot_id = ?",
                                 (snapshot_id,)).fetchone()
    if row is None:
        raise LookupError("This snapshot was made before research logs were kept with snapshots.")
    return item, json.loads(row[0]), json.loads(row[1])


def snapshot_log_csv(database: Path, snapshot_id: int) -> bytes:
    item, header, rows = _snapshot_log(database, snapshot_id)
    payload = to_csv(header, rows)
    record_export(database, "research-log.csv", item.kind, {"rows": len(rows)}, payload, snapshot_id)
    return payload


def snapshot_log_xlsx(database: Path, snapshot_id: int) -> bytes:
    item, header, rows = _snapshot_log(database, snapshot_id)
    status = header.index("Current status")
    widths = [14, 12, 14, 10, 48, 40, 12, 12, 20, 16, 26, 14, 30, 14, 30, 22, 10, 10, 10, 10, 30, 30, 40, 24, 14, 40]
    label = "Final" if item.kind == "final" else "Preliminary"
    about = [["Research Collector research log"]] + [[line] for line in _scope_lines(database, label, stamp())]
    about += [[f"From snapshot {item.id}, made {stamp(datetime.fromisoformat(item.created_at))}: "
               f"{item.articles} articles and {item.words:,} words counted. Manifest SHA-256 {item.manifest_sha256}."]]
    if item.acknowledgement:
        about.append(["Acknowledged limits: " + item.acknowledgement])
    payload = to_xlsx([
        ("All articles", [header] + rows, widths),
        ("Included", [header] + [r for r in rows if r[status] == QUEUES["included"]], widths),
        ("Excluded", [header] + [r for r in rows if r[status] == QUEUES["excluded"]], widths),
        ("About", about, [120])])
    record_export(database, "research-log.xlsx", item.kind, {"rows": len(rows)}, payload, snapshot_id)
    return payload


@dataclass
class Snapshot:
    id: int
    kind: str
    created_at: str
    articles: int
    words: int
    acknowledgement: str
    manifest_sha256: str
    checks: list[dict]


def snapshots(database: Path) -> list[Snapshot]:
    with closing(connect(database)) as connection:
        return [Snapshot(r[0], r[1], r[2], r[3], r[4], r[5] or "", r[6], json.loads(r[7])) for r in connection.execute(
            """SELECT id, kind, created_at, article_total, word_total, acknowledgement, manifest_sha256, checks_json
               FROM corpus_snapshots ORDER BY id DESC""")]


def snapshot(database: Path, snapshot_id: int) -> Snapshot:
    for item in snapshots(database):
        if item.id == snapshot_id:
            return item
    raise LookupError("unknown snapshot")


def snapshot_outlets(database: Path, snapshot_id: int) -> list[tuple[str, int, int]]:
    with closing(connect(database)) as connection:
        return connection.execute(
            """SELECT s.display_name, COUNT(m.research_id), COALESCE(SUM(m.word_count), 0)
               FROM sources AS s LEFT JOIN snapshot_members AS m ON m.source_slug = s.slug AND m.snapshot_id = ?
               WHERE s.kind = 'publisher' GROUP BY s.slug ORDER BY s.display_name""", (snapshot_id,)).fetchall()


def snapshot_docx(database: Path, snapshot_id: int) -> bytes:
    item = snapshot(database, snapshot_id)
    label = "Final" if item.kind == "final" else "Preliminary"
    extra = [f"From snapshot {item.id}, made {stamp(datetime.fromisoformat(item.created_at))}. "
             f"Manifest SHA-256 {item.manifest_sha256}."]
    if item.acknowledgement:
        extra.append("Acknowledged limits: " + item.acknowledgement)
    return outlet_docx(database, snapshot_outlets(database, snapshot_id), label, stamp(), extra, snapshot_id)


CORPUS_HEADER = ["Research ID", "Collection ID", "Outlet", "Headline", "Original URL", "Published", "Words",
                 "Revision", "Text SHA-256", "File", "Text exported"]


def corpus_export(database: Path, snapshot_id: int) -> tuple[bytes, int, int]:
    """A ZIP of permitted texts and a metadata CSV. Returns (zip, exported, restricted)."""
    item = snapshot(database, snapshot_id)
    label = "FINAL" if item.kind == "final" else "PRELIMINARY"
    rows, files = [], {}
    restricted = 0
    with closing(connect(database)) as connection:
        for research_id, collection_id, outlet, headline, url, published, words, revision, sha, body, route_id in \
                connection.execute(
            """SELECT m.research_id, a.collection_id, s.display_name, a.headline, a.canonical_url, a.published_date,
                      m.word_count, v.revision, m.content_sha256, v.body_text, v.route_id
               FROM snapshot_members AS m JOIN articles AS a ON a.id = m.article_id
               JOIN sources AS s ON s.slug = m.source_slug JOIN article_versions AS v ON v.id = m.version_id
               WHERE m.snapshot_id = ? ORDER BY m.research_id""", (snapshot_id,)).fetchall():
            route = route_by_id(connection, route_id)
            blocked = [op for op in ("text_retention", "export") if not decide(connection, route, op).permitted]
            if blocked:
                restricted += 1
                status = "No: " + " and ".join({"text_retention": "keeping text", "export": "export"}[op]
                                               for op in blocked) + " not permitted for this route"
                filename = ""
            else:
                filename = f"{research_id}.txt"
                files[filename] = body
                status = "Yes"
            rows.append([research_id, collection_id, outlet, headline, url or "", published or "", words, revision,
                         sha, filename, status])
    readme = (f"Research Collector corpus export ({label})\n\nSnapshot {item.id}, made {item.created_at} UTC.\n"
              f"{len(files)} text file(s) exported, {restricted} restricted by permissions and listed in metadata.csv "
              "without text.\nEach TXT file holds the main body of the included version, named by research ID.\n\n"
              "For your own research use only. Article text is the publishers' copyright: do not share these files "
              "with anyone, including your advisor. Share links, citations, counts and short quotations instead.\n")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in [("README.txt", readme), ("metadata.csv", to_csv(CORPUS_HEADER, rows).decode("utf-8")),
                           *sorted(files.items())]:
            info = zipfile.ZipInfo(f"corpus-snapshot-{item.id}/{name}", ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text.encode("utf-8"))
    payload = buffer.getvalue()
    record_export(database, "corpus.zip", item.kind, {"exported": len(files), "restricted": restricted}, payload,
                  snapshot_id)
    return payload, len(files), restricted
