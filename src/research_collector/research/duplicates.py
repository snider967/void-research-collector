"""Duplicate detection, version dup-1.

Exact copies (identical complete text) are grouped automatically. This is
allowed by the methodology boundaries in docs/REQUIREMENTS.md section 4.
The metadata sanity check (TECH §5): when both copies have confirmed
publication dates more than EXACT_DAYS apart, the pair is only proposed, since
the same text published months apart may be a stock notice, not one story.
Near copies are only proposed. The researcher confirms or rejects each one.

Near copies are found by 5-word shingles with an inverted index, so the
check does not compare every pair. A pair is proposed when its Jaccard
similarity is at least 0.80, or when one text is at least 90% contained in
the other. These thresholds are uncalibrated proposals.

Every outlet's copy stays in the collection. The default representative is
the copy with the earliest confirmed publication date (client decision R01).
If any date is unknown or the earliest is tied, the researcher chooses.
"""

from contextlib import closing
from dataclasses import dataclass, field
from hashlib import blake2b
from itertools import combinations
import json
from pathlib import Path
import sqlite3

from ..database import connect, utc_now
from .counting import words
from .screening import effective

VERSION = "dup-1"
SHINGLE = 5
MIN_WORDS = 50
MIN_SHARED = 3
MAX_SHINGLE_FREQUENCY = 50  # shingles this common are boilerplate
JACCARD = 0.80
CONTAINMENT = 0.90
EXACT_DAYS = 7  # uncalibrated proposal, like the thresholds above


@dataclass
class DuplicateReport:
    exact_grouped: int = 0
    exact_proposed: int = 0  # exact copies whose confirmed dates are far apart
    near_proposed: int = 0
    needs_decision: list[int] = field(default_factory=list)  # group IDs without a representative


def _shingles(text: str) -> set[int]:
    tokens = [token.casefold() for token in words(text)]
    return {
        int.from_bytes(blake2b(" ".join(tokens[i:i + SHINGLE]).encode("utf-8"), digest_size=8).digest(), "big")
        for i in range(len(tokens) - SHINGLE + 1)
    }


def _complete_texts(connection):
    return connection.execute(
        """SELECT article.id, version.body_text, version.content_sha256
           FROM articles AS article
           JOIN article_versions AS version ON version.article_id = article.id
           WHERE article.project_id = 1 AND article.origin != 'foundation_demo'
             AND version.completeness = 'complete'
             AND version.revision = (SELECT MAX(revision) FROM article_versions WHERE article_id = article.id)
           ORDER BY article.id"""
    ).fetchall()


def group_of(connection, article_id: int) -> int | None:
    row = connection.execute(
        """SELECT member.group_id FROM duplicate_members AS member
           JOIN duplicate_groups AS grp ON grp.id = member.group_id
           WHERE member.article_id = ? AND grp.status = 'active'""",
        (article_id,),
    ).fetchone()
    return row[0] if row else None


def _event(connection, group_id, article_id, event, detail, now):
    connection.execute(
        "INSERT INTO duplicate_events (group_id, article_id, event, detail, recorded_at) VALUES (?, ?, ?, ?, ?)",
        (group_id, article_id, event, detail, now),
    )


def _join(connection, a: int, b: int, basis: str, now: str) -> bool:
    """Put a and b in one group. Returns False if they are in two different groups."""
    ga, gb = group_of(connection, a), group_of(connection, b)
    if ga and gb:
        return ga == gb
    if ga is None and gb is None:
        group = connection.execute(
            "INSERT INTO duplicate_groups (project_id, status, created_at, updated_at) VALUES (1, 'active', ?, ?)",
            (now, now),
        ).lastrowid
        new_members = (a, b)
    else:
        group, new_members = (ga or gb), ((b,) if ga else (a,))
    for article_id in new_members:
        connection.execute("DELETE FROM duplicate_members WHERE article_id = ?", (article_id,))
        connection.execute("INSERT INTO duplicate_members VALUES (?, ?, ?, ?)", (article_id, group, basis, now))
        _event(connection, group, article_id, "joined", basis, now)
    _refresh_representative(connection, group, now)
    return True


def refresh_group_of(connection, article_id: int, now: str) -> None:
    """Re-choose the default representative of the article's group, for example after its date changed."""
    row = connection.execute("SELECT group_id FROM duplicate_members WHERE article_id = ?", (article_id,)).fetchone()
    if row:
        _refresh_representative(connection, row[0], now)


def _included(connection, article_id: int) -> bool:
    decision = effective(connection, article_id, "fulltext")
    return bool(decision and decision.action == "include")


def _refresh_representative(connection, group_id: int, now: str) -> None:
    current, basis = connection.execute(
        "SELECT representative_article_id, representative_basis FROM duplicate_groups WHERE id = ?", (group_id,)
    ).fetchone()
    members = [row[0] for row in connection.execute(
        "SELECT article_id FROM duplicate_members WHERE group_id = ? ORDER BY article_id", (group_id,))]
    if basis == "researcher" and current in members:
        return
    included = [member for member in members if _included(connection, member)]
    if included:
        # A copy is already included. Approval is never moved automatically:
        # keep that copy if it already represents the group, otherwise the
        # researcher must choose.
        if len(included) == 1 and current == included[0]:
            return
        _event(connection, group_id, None, "representative_needs_review",
               "A copy is already included at full text. The researcher must choose the representative.", now)
        connection.execute(
            "UPDATE duplicate_groups SET representative_article_id = NULL, representative_basis = NULL, "
            "updated_at = ? WHERE id = ?", (now, group_id))
        return
    dates = connection.execute(
        f"""SELECT id, published_date, published_date_source FROM articles
            WHERE id IN ({','.join('?' for _ in members)})""",
        members,
    ).fetchall()
    confirmed = [(d, i) for i, d, source in dates if d and source in ("researcher", "extracted")]
    choice = None
    if len(confirmed) == len(members):
        confirmed.sort()
        if len(confirmed) == 1 or confirmed[0][0] < confirmed[1][0]:
            choice = confirmed[0][1]
    if choice != current:
        _event(connection, group_id, choice, "representative",
               "Earliest confirmed publication date." if choice else "Dates unknown or tied. Researcher to choose.",
               now)
    connection.execute(
        "UPDATE duplicate_groups SET representative_article_id = ?, representative_basis = ?, updated_at = ? "
        "WHERE id = ?", (choice, "earliest_date" if choice else None, now, group_id))


def detect_duplicates(database: Path) -> DuplicateReport:
    now = utc_now()
    report = DuplicateReport()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = _complete_texts(connection)
        by_hash: dict[str, list[int]] = {}
        for article_id, _, digest in rows:
            by_hash.setdefault(digest, []).append(article_id)
        for ids in by_hash.values():
            for a, b in combinations(sorted(ids), 2):
                if _known(connection, a, b, "exact"):
                    continue
                evidence = {"same_text_sha256": True}
                apart = _days_apart(connection, a, b)
                if apart is not None and apart > EXACT_DAYS:
                    evidence["dates_days_apart"] = apart
                    _candidate(connection, a, b, "exact", 1.0, evidence, "proposed", now)
                    report.exact_proposed += 1
                    continue
                grouped = _join(connection, a, b, "exact copy", now)
                _candidate(connection, a, b, "exact", 1.0, evidence, "confirmed" if grouped else "proposed", now)
                report.exact_grouped += grouped

        shingles = {article_id: _shingles(body) for article_id, body, _ in rows
                    if len(words(body)) >= MIN_WORDS}
        digests = {article_id: digest for article_id, _, digest in rows}
        index: dict[int, list[int]] = {}
        for article_id, values in shingles.items():
            for value in values:
                index.setdefault(value, []).append(article_id)
        shared: dict[tuple[int, int], int] = {}
        for postings in index.values():
            if 1 < len(postings) <= MAX_SHINGLE_FREQUENCY:
                for pair in combinations(sorted(postings), 2):
                    shared[pair] = shared.get(pair, 0) + 1
        for (a, b), count in sorted(shared.items()):
            if count < MIN_SHARED or digests[a] == digests[b] or _known(connection, a, b, "near"):
                continue
            ga = group_of(connection, a)
            if ga is not None and ga == group_of(connection, b):
                continue
            sa, sb = shingles[a], shingles[b]
            overlap = len(sa & sb)
            jaccard = overlap / len(sa | sb)
            containment = overlap / min(len(sa), len(sb))
            if jaccard >= JACCARD or containment >= CONTAINMENT:
                _candidate(connection, a, b, "near", round(jaccard, 4),
                           {"jaccard": round(jaccard, 4), "containment": round(containment, 4),
                            "shared_shingles": overlap}, "proposed", now)
                report.near_proposed += 1
        report.needs_decision = [row[0] for row in connection.execute(
            "SELECT id FROM duplicate_groups WHERE status = 'active' AND representative_article_id IS NULL ORDER BY id"
        )]
    return report


def _days_apart(connection, a: int, b: int) -> int | None:
    """Days between two articles' confirmed publication dates, or None if either is not confirmed.
    The sources are assessment.CONFIRMED_DATE_SOURCES, written out because assessment imports this module."""
    row = connection.execute(
        """SELECT ABS(julianday(x.published_date) - julianday(y.published_date)) FROM articles AS x, articles AS y
           WHERE x.id = ? AND y.id = ? AND x.published_date_source IN ('researcher', 'extracted')
             AND y.published_date_source IN ('researcher', 'extracted')""", (a, b)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _known(connection, a, b, method) -> bool:
    return connection.execute(
        "SELECT 1 FROM duplicate_candidates WHERE article_a = ? AND article_b = ? AND method = ?", (a, b, method)
    ).fetchone() is not None


def _candidate(connection, a, b, method, score, evidence, state, now):
    connection.execute(
        """INSERT INTO duplicate_candidates (article_a, article_b, method, score, evidence, algorithm, state,
               detected_at, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (a, b, method, score, json.dumps(evidence), VERSION, state, now, now if state == "confirmed" else None),
    )


def _article_id(connection, collection_id: str) -> int:
    row = connection.execute(
        "SELECT id FROM articles WHERE project_id = 1 AND collection_id = ?", (collection_id,)
    ).fetchone()
    if row is None:
        raise LookupError("unknown collection ID")
    return row[0]


def decide_candidate(database: Path, candidate_id: int, confirm: bool) -> str:
    """Confirm or reject a proposed pair. Confirming may merge two groups."""
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT article_a, article_b, state FROM duplicate_candidates WHERE id = ?", (candidate_id,)
        ).fetchone()
        if row is None or row[2] != "proposed":
            return "This pair is not waiting for a decision."
        a, b, _ = row
        connection.execute(
            "UPDATE duplicate_candidates SET state = ?, decided_at = ? WHERE id = ?",
            ("confirmed" if confirm else "rejected", now, candidate_id),
        )
        if not confirm:
            return "Marked as not duplicates."
        if not _join(connection, a, b, "confirmed by researcher", now):
            keep, merge = sorted((group_of(connection, a), group_of(connection, b)))
            for (member,) in connection.execute(
                    "SELECT article_id FROM duplicate_members WHERE group_id = ?", (merge,)).fetchall():
                connection.execute("UPDATE duplicate_members SET group_id = ? WHERE article_id = ?", (keep, member))
                _event(connection, keep, member, "joined", f"merged from group {merge}", now)
            connection.execute("UPDATE duplicate_groups SET status = 'dissolved', updated_at = ? WHERE id = ?",
                               (now, merge))
            _event(connection, merge, None, "dissolved", f"merged into group {keep}", now)
            connection.execute(
                "UPDATE duplicate_groups SET representative_basis = NULL WHERE id = ? AND representative_basis = "
                "'researcher'", (keep,))
            _refresh_representative(connection, keep, now)
        return "Confirmed as duplicates."


def set_representative(database: Path, collection_id: str) -> str:
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        article_id = _article_id(connection, collection_id)
        group = group_of(connection, article_id)
        if group is None:
            return "This article is not in a duplicate group."
        for (member,) in connection.execute(
                "SELECT article_id FROM duplicate_members WHERE group_id = ?", (group,)).fetchall():
            if member != article_id and _included(connection, member):
                return "Another copy is included at full text. Undo that inclusion first."
        connection.execute(
            "UPDATE duplicate_groups SET representative_article_id = ?, representative_basis = 'researcher', "
            "updated_at = ? WHERE id = ?", (article_id, now, group))
        _event(connection, group, article_id, "representative", "Chosen by the researcher.", now)
        return f"{collection_id} now represents the group."


def remove_from_group(database: Path, collection_id: str, note: str) -> str:
    """Split an article out of its group. The pair is not proposed again."""
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        article_id = _article_id(connection, collection_id)
        group = group_of(connection, article_id)
        if group is None:
            return "This article is not in a duplicate group."
        others = [row[0] for row in connection.execute(
            "SELECT article_id FROM duplicate_members WHERE group_id = ? AND article_id != ?", (group, article_id))]
        connection.execute("DELETE FROM duplicate_members WHERE article_id = ?", (article_id,))
        for other in others:
            a, b = sorted((article_id, other))
            connection.execute(
                "UPDATE duplicate_candidates SET state = 'rejected', decided_at = ? "
                "WHERE article_a = ? AND article_b = ? AND state != 'rejected'", (now, a, b))
        _event(connection, group, article_id, "removed", note or None, now)
        rep = connection.execute(
            "SELECT representative_article_id FROM duplicate_groups WHERE id = ?", (group,)).fetchone()[0]
        if rep == article_id:
            connection.execute(
                "UPDATE duplicate_groups SET representative_article_id = NULL, representative_basis = NULL "
                "WHERE id = ?", (group,))
        if len(others) < 2:
            connection.execute("DELETE FROM duplicate_members WHERE group_id = ?", (group,))
            connection.execute(
                "UPDATE duplicate_groups SET status = 'dissolved', representative_article_id = NULL, "
                "representative_basis = NULL, updated_at = ? WHERE id = ?", (now, group))
            _event(connection, group, None, "dissolved", "Fewer than two copies remain.", now)
        else:
            _refresh_representative(connection, group, now)
        return f"{collection_id} was removed from the group."


@dataclass
class PairView:
    candidate_id: int
    method: str
    score: float
    evidence: dict
    articles: list  # two tuples: (collection ID, outlet, headline, published, excerpt, words)


@dataclass
class GroupView:
    group_id: int
    representative: str | None
    basis: str | None
    members: list  # tuples: (collection ID, outlet, headline, published, date source, included)


def review(database: Path) -> tuple[list[PairView], list[GroupView]]:
    """Proposed pairs waiting for a decision, and the active groups. Read only."""
    pairs, groups = [], []
    with closing(connect(database)) as connection:
        def article(article_id):
            cid, outlet, headline, published = connection.execute(
                """SELECT a.collection_id, s.display_name, a.headline, a.published_date FROM articles AS a
                   JOIN sources AS s ON s.slug = a.source_slug WHERE a.id = ?""", (article_id,)).fetchone()
            body = connection.execute(
                "SELECT body_text FROM article_versions WHERE article_id = ? ORDER BY revision DESC LIMIT 1",
                (article_id,)).fetchone()
            text = body[0] if body else ""
            return cid, outlet, headline or "", published, text[:400] + ("…" if len(text) > 400 else ""), len(words(text))

        for candidate_id, a, b, method, score, evidence in connection.execute(
            "SELECT id, article_a, article_b, method, score, evidence FROM duplicate_candidates "
            "WHERE state = 'proposed' ORDER BY score DESC, id").fetchall():
            pairs.append(PairView(candidate_id, method, score, json.loads(evidence), [article(a), article(b)]))
        for group_id, rep, basis in connection.execute(
            "SELECT id, representative_article_id, representative_basis FROM duplicate_groups "
            "WHERE status = 'active' ORDER BY id").fetchall():
            members = []
            rep_cid = None
            for member_id, cid, outlet, headline, published, source in connection.execute(
                """SELECT a.id, a.collection_id, s.display_name, a.headline, a.published_date, a.published_date_source
                   FROM duplicate_members AS m JOIN articles AS a ON a.id = m.article_id
                   JOIN sources AS s ON s.slug = a.source_slug WHERE m.group_id = ? ORDER BY a.id""", (group_id,)):
                members.append((cid, outlet, headline or "", published, source, _included(connection, member_id)))
                if member_id == rep:
                    rep_cid = cid
            groups.append(GroupView(group_id, rep_cid, basis, members))
    return pairs, groups
