"""Article identity, manual import and permission-gated retrieval.

Discovery, retrieval, text retention and screening are separate. Finding a
URL never implies that its text may be fetched or stored, and no state here
excludes an article from the research.
"""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sqlite3
import unicodedata

from .adapters import AdapterError, RetrievalAdapter, unexpected
from .database import connect, utc_now
from .permissions import OperationNotPermitted, Route, find_route, require, route_by_id
from .urls import InvalidUrl, normalize_url

MAX_TEXT_CHARACTERS = 1_000_000
MAX_TITLE_CHARACTERS = 500
MANUAL_ROUTE = "manual-entry"


@dataclass(frozen=True)
class ImportResult:
    status: str  # added, duplicate, unchanged, blocked, invalid
    message: str
    collection_id: str | None = None


def allowed_hosts(connection: sqlite3.Connection, source_slug: str) -> frozenset[str]:
    return frozenset(
        row[0] for row in connection.execute(
            "SELECT host FROM source_hosts WHERE source_slug = ?", (source_slug,)
        )
    )


def source_name(connection: sqlite3.Connection, source_slug: str) -> str | None:
    row = connection.execute("SELECT display_name FROM sources WHERE slug = ?", (source_slug,)).fetchone()
    return row[0] if row else None


def next_collection_id(connection: sqlite3.Connection, project_id: int = 1) -> str:
    """Allocate a monotonic ART identifier. Values are never reused."""
    value = connection.execute(
        "UPDATE id_counters SET next_value = next_value + 1 WHERE project_id = ? AND kind = 'ART' "
        "RETURNING next_value - 1",
        (project_id,),
    ).fetchone()[0]
    return f"ART-{value:06d}"


def identify_article(
    connection: sqlite3.Connection, route: Route, normalized_url: str, original_url: str,
    title_hint: str | None, origin: str, initial_state: str, now: str,
) -> tuple[int, str, bool]:
    """Return (article id, collection id, created). Call inside a write transaction."""
    row = connection.execute(
        "SELECT id, collection_id FROM articles WHERE project_id = 1 AND source_slug = ? AND canonical_url = ?",
        (route.source_slug, normalized_url),
    ).fetchone()
    if row:
        return row[0], row[1], False
    collection_id = next_collection_id(connection)
    article_id = connection.execute(
        """INSERT INTO articles (project_id, source_slug, collection_id, origin, synthetic, headline,
               canonical_url, retrieval_state, first_seen_at)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (route.source_slug, collection_id, origin, int(route.source_kind == "synthetic"),
         title_hint, normalized_url, initial_state, now),
    ).lastrowid
    record_event(connection, article_id, "identified", route, original_url, f"origin={origin}", now)
    return article_id, collection_id, True


def record_event(
    connection: sqlite3.Connection, article_id: int, event: str, route: Route | None,
    original_url: str | None, detail: str | None, now: str,
) -> None:
    connection.execute(
        "INSERT INTO article_events (article_id, event, route_id, original_url, detail, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (article_id, event, route.id if route else None, original_url, detail, now),
    )


def clean_title(title: str | None) -> str | None:
    if title is None:
        return None
    title = " ".join(unicodedata.normalize("NFC", title).split())
    if len(title) > MAX_TITLE_CHARACTERS:
        raise InvalidUrl("The title is too long.")
    return title or None


def add_manual_url(database: Path, source_slug: str, url: str, title_hint: str | None = None) -> ImportResult:
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        return save_manual_url(connection, source_slug, url, title_hint, now)


def save_manual_url(
    connection: sqlite3.Connection, source_slug: str, url: str, title_hint: str | None, now: str,
) -> ImportResult:
    """Save one hand-entered link. Call inside a write transaction.

    Single links and bulk imports both use this, so a bulk preview (run and
    rolled back) gives the same outcome as saving.
    """
    name = source_name(connection, source_slug)
    route = find_route(connection, source_slug, MANUAL_ROUTE)
    if name is None or route is None:
        return ImportResult("invalid", "Choose one of the listed sources.")
    try:
        require(connection, route, "metadata_retention")
    except OperationNotPermitted:
        return ImportResult(
            "blocked",
            f"Saving links for {name} is waiting for permission guidance. Nothing was saved.",
        )
    try:
        normalized = normalize_url(url, allowed_hosts(connection, source_slug))
        title = clean_title(title_hint)
    except InvalidUrl as error:
        return ImportResult("invalid", f"{error} Nothing was saved.")
    article_id, collection_id, created = identify_article(
        connection, route, normalized, url, title, "manual_url", "discovered", now,
    )
    if not created:
        record_event(connection, article_id, "manual_url_repeated", route, url, None, now)
        return ImportResult(
            "duplicate", f"This link is already saved as {collection_id}.", collection_id,
        )
    return ImportResult("added", f"Saved as {collection_id}. Its text has not been retrieved.", collection_id)


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")


def import_manual_text(database: Path, collection_id: str, text: str, complete: bool) -> ImportResult:
    """Store researcher-supplied article text as a new version when permitted."""
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        return save_manual_text(connection, collection_id, text, complete, utc_now())


def save_manual_text(
    connection: sqlite3.Connection, collection_id: str, text: str, complete: bool, now: str,
) -> ImportResult:
    """import_manual_text inside the caller's transaction."""
    row = connection.execute(
        "SELECT id, source_slug FROM articles WHERE project_id = 1 AND collection_id = ?",
        (collection_id,),
    ).fetchone()
    if row is None:
        return ImportResult("invalid", "That collection ID was not found.")
    article_id, source_slug = row
    route = find_route(connection, source_slug, MANUAL_ROUTE)
    try:
        if route is None:
            raise LookupError
        require(connection, route, "text_retention")
    except (OperationNotPermitted, LookupError):
        return ImportResult(
            "blocked",
            f"Saving article text for {source_name(connection, source_slug)} is waiting for "
            "permission guidance. Nothing was saved.",
            collection_id,
        )
    if not isinstance(text, str) or "\x00" in text or len(text) > MAX_TEXT_CHARACTERS:
        return ImportResult("invalid", "The text could not be accepted. Nothing was saved.", collection_id)
    body = normalize_text(text)
    if not body.strip():
        return ImportResult("invalid", "The text is empty. Nothing was saved.", collection_id)
    status = store_version(connection, article_id, route, body, complete, "manual_text", now)
    if status == "unchanged":
        return ImportResult("unchanged", f"{collection_id} already has this exact text, marked the same way.",
                            collection_id)
    state = "complete" if complete else "marked incomplete"
    return ImportResult("added", f"Saved text for {collection_id} ({state}).", collection_id)


def store_version(
    connection: sqlite3.Connection, article_id: int, route: Route, body: str, complete: bool,
    origin: str, now: str,
) -> str:
    digest = sha256(body.encode("utf-8")).hexdigest()
    completeness = "complete" if complete else "incomplete"
    latest = connection.execute(
        "SELECT content_sha256, completeness FROM article_versions WHERE article_id = ? ORDER BY revision DESC LIMIT 1",
        (article_id,),
    ).fetchone()
    if latest == (digest, completeness):
        return "unchanged"
    revision = connection.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 FROM article_versions WHERE article_id = ?", (article_id,)
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO article_versions (article_id, revision, body_text, content_sha256, completeness,
               origin, route_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (article_id, revision, body, digest, completeness, origin, route.id, now),
    )
    connection.execute(
        "UPDATE articles SET retrieval_state = ?, retrieval_detail = NULL WHERE id = ?",
        ("text_available" if complete else "text_incomplete", article_id),
    )
    record_event(connection, article_id, f"version_{revision}_{origin}", route, None, completeness, now)
    return "added"


def retrieve_article(database: Path, collection_id: str, route_key: str, adapter: RetrievalAdapter) -> str:
    """Retrieve one article through a route. Returns the resulting retrieval state.

    The permission check and network check happen before the adapter is
    called. Failures leave the article unresolved, never excluded.
    """
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT id, source_slug, canonical_url FROM articles WHERE project_id = 1 AND collection_id = ?",
            (collection_id,),
        ).fetchone()
        if row is None:
            raise LookupError("unknown collection ID")
        article_id, source_slug, url = row
        route = find_route(connection, source_slug, route_key)
        if route is None or route.kind != "retrieval" or url is None:
            raise LookupError("no retrieval route for this article")
        try:
            require(connection, route, "retrieval", "text_retention")
        except OperationNotPermitted as error:
            set_state(connection, article_id, route, "retrieval_blocked",
                      f"{error.decision.operation} is {error.decision.state}", now)
            return "retrieval_blocked"
        if adapter.network != route.network or adapter.network != "none":
            set_state(connection, article_id, route, "retrieval_blocked",
                      "network retrieval is not available in this build", now)
            return "retrieval_blocked"
        set_state(connection, article_id, route, "retrieval_pending", None, now)

    try:
        result = adapter.retrieve(url)
        body = normalize_text(result.body_text)
        if not body.strip():
            raise AdapterError("parser_failure", "No article text was found.")
    except AdapterError as error:
        outcome, detail = "retrieval_failed", f"{error.error_class}: {error.detail}"
    except Exception as error:  # adapter defects are recorded, not raised into the UI
        outcome, detail = "retrieval_failed", f"internal: {unexpected(database, error).detail}"
    else:
        outcome, detail = None, None

    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        route = route_by_id(connection, route.id)
        if outcome:
            set_state(connection, article_id, route, outcome, detail, now)
            return outcome
        store_version(connection, article_id, route, body, result.complete, "retrieval", now)
        return "text_available" if result.complete else "text_incomplete"


def set_state(
    connection: sqlite3.Connection, article_id: int, route: Route, state: str, detail: str | None, now: str,
) -> None:
    connection.execute(
        "UPDATE articles SET retrieval_state = ?, retrieval_detail = ? WHERE id = ?", (state, detail, article_id)
    )
    record_event(connection, article_id, state, route, None, detail, now)


def mark_manual_resolution(database: Path, collection_id: str, note: str) -> None:
    """Route an unreadable or unavailable article to the researcher. It stays in the collection."""
    now = utc_now()
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT id FROM articles WHERE project_id = 1 AND collection_id = ?", (collection_id,)
        ).fetchone()
        if row is None:
            raise LookupError("unknown collection ID")
        connection.execute(
            "UPDATE articles SET retrieval_state = 'manual_resolution', retrieval_detail = ? WHERE id = ?",
            (note, row[0]),
        )
        record_event(connection, row[0], "manual_resolution", None, None, note, now)


def article_state(database: Path, collection_id: str) -> tuple[str, str | None, int]:
    """Return (retrieval state, detail, number of stored versions)."""
    with closing(connect(database)) as connection:
        row = connection.execute(
            """SELECT article.retrieval_state, article.retrieval_detail, COUNT(version.id)
               FROM articles AS article LEFT JOIN article_versions AS version ON version.article_id = article.id
               WHERE article.project_id = 1 AND article.collection_id = ? GROUP BY article.id""",
            (collection_id,),
        ).fetchone()
    if row is None:
        raise LookupError("unknown collection ID")
    return row
