"""Transactional SQLite migrations for the local development database."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

from . import __version__

SCHEMA_VERSION = 11

SCHEMA_V1 = (
    """CREATE TABLE projects (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        timezone TEXT NOT NULL,
        CHECK (start_date <= end_date)
    )""",
    """CREATE TABLE sources (
        slug TEXT PRIMARY KEY NOT NULL,
        display_name TEXT NOT NULL,
        permission_state TEXT NOT NULL CHECK (permission_state = 'disabled')
    )""",
    """CREATE TABLE articles (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        collection_id TEXT NOT NULL,
        headline TEXT NOT NULL,
        synthetic INTEGER NOT NULL CHECK (synthetic = 1),
        UNIQUE (project_id, collection_id)
    )""",
)


SCHEMA_V2 = (
    """CREATE TABLE collection_runs (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        mode TEXT NOT NULL CHECK (mode = 'synthetic'),
        adapter_version TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE collection_jobs (
        run_id INTEGER PRIMARY KEY REFERENCES collection_runs(id),
        state TEXT NOT NULL CHECK (state IN ('queued', 'paused', 'complete', 'cancelled')),
        checkpoint INTEGER NOT NULL DEFAULT 0 CHECK (checkpoint >= 0),
        updated_at TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX collection_one_active_job
        ON collection_jobs ((1)) WHERE state IN ('queued', 'paused')""",
    """CREATE TABLE discovery_records (
        run_id INTEGER NOT NULL REFERENCES collection_jobs(run_id),
        discovered_url TEXT NOT NULL,
        title_hint TEXT NOT NULL,
        page INTEGER NOT NULL CHECK (page >= 0),
        discovered_at TEXT NOT NULL,
        PRIMARY KEY (run_id, page, discovered_url)
    )""",
)

JOB_STATES = (
    "queued", "running", "paused", "retry_wait",
    "complete", "failed", "restricted", "cancelled",
)
ACTIVE_JOB_STATES = ("queued", "running", "paused", "retry_wait")
ERROR_CLASSES = (
    "network_unavailable", "timeout", "server_error", "rate_limited",
    "access_denied", "permission_pending", "parser_failure", "invalid_data", "internal",
)
OPERATIONS = (
    "discovery", "retrieval", "metadata_retention", "text_retention",
    "html_retention", "export", "backup",
)
RETRIEVAL_STATES = (
    "discovered", "metadata_available", "retrieval_pending", "retrieval_blocked",
    "retrieval_failed", "text_incomplete", "text_available", "manual_resolution",
)
ARTICLE_ORIGINS = ("foundation_demo", "discovery", "manual_url", "manual_text")


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in values) + ")"


# Version 3 adds source routes with per-operation permissions, a retrying job
# state machine, article identity separate from discovery, permitted text
# versions and an append-only article event log.
SCHEMA_V3 = (
    """ALTER TABLE sources ADD COLUMN kind TEXT NOT NULL DEFAULT 'publisher'
        CHECK (kind IN ('publisher', 'synthetic'))""",
    """CREATE TABLE source_hosts (
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        host TEXT NOT NULL CHECK (host = lower(host) AND length(host) > 0),
        PRIMARY KEY (source_slug, host)
    )""",
    """CREATE TABLE routes (
        id INTEGER PRIMARY KEY,
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        route_key TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('discovery', 'retrieval', 'import')),
        network TEXT NOT NULL CHECK (network IN ('none', 'public_internet')),
        description TEXT NOT NULL,
        UNIQUE (source_slug, route_key)
    )""",
    f"""CREATE TABLE route_permissions (
        route_id INTEGER NOT NULL REFERENCES routes(id),
        operation TEXT NOT NULL CHECK (operation IN {_in(OPERATIONS)}),
        state TEXT NOT NULL CHECK (state IN ('unknown', 'denied', 'permitted')),
        basis TEXT NOT NULL DEFAULT '',
        evidence_ref TEXT NOT NULL DEFAULT '',
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (route_id, operation),
        CHECK (state <> 'permitted' OR (length(basis) > 0 AND length(evidence_ref) > 0))
    )""",
    """CREATE TABLE permission_events (
        id INTEGER PRIMARY KEY,
        route_id INTEGER NOT NULL REFERENCES routes(id),
        operation TEXT NOT NULL,
        state TEXT NOT NULL,
        basis TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    # This build cannot permit any operation on a route that reaches the
    # internet. Lifting this guard requires a reviewed migration once the
    # route-specific guidance is recorded.
    """CREATE TRIGGER route_permissions_offline_insert
        BEFORE INSERT ON route_permissions
        WHEN NEW.state = 'permitted'
            AND (SELECT network FROM routes WHERE id = NEW.route_id) <> 'none'
        BEGIN SELECT RAISE(ABORT, 'network routes cannot be permitted in this build'); END""",
    """CREATE TRIGGER route_permissions_offline_update
        BEFORE UPDATE ON route_permissions
        WHEN NEW.state = 'permitted'
            AND (SELECT network FROM routes WHERE id = NEW.route_id) <> 'none'
        BEGIN SELECT RAISE(ABORT, 'network routes cannot be permitted in this build'); END""",
    """CREATE TABLE id_counters (
        project_id INTEGER NOT NULL REFERENCES projects(id),
        kind TEXT NOT NULL,
        next_value INTEGER NOT NULL CHECK (next_value >= 1),
        PRIMARY KEY (project_id, kind)
    )""",
    f"""CREATE TABLE articles_v3 (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        collection_id TEXT NOT NULL,
        origin TEXT NOT NULL CHECK (origin IN {_in(ARTICLE_ORIGINS)}),
        synthetic INTEGER NOT NULL CHECK (synthetic IN (0, 1)),
        headline TEXT,
        canonical_url TEXT,
        retrieval_state TEXT NOT NULL CHECK (retrieval_state IN {_in(RETRIEVAL_STATES)}),
        retrieval_detail TEXT,
        first_seen_at TEXT NOT NULL,
        UNIQUE (project_id, collection_id),
        UNIQUE (project_id, source_slug, canonical_url)
    )""",
    f"""CREATE TABLE collection_jobs_v3 (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES collection_runs(id),
        route_id INTEGER NOT NULL REFERENCES routes(id),
        idempotency_key TEXT NOT NULL UNIQUE,
        window_start TEXT,
        window_end TEXT,
        state TEXT NOT NULL CHECK (state IN {_in(JOB_STATES)}),
        checkpoint INTEGER NOT NULL DEFAULT 0 CHECK (checkpoint >= 0),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 4 CHECK (max_attempts >= 1),
        max_pages INTEGER NOT NULL DEFAULT 500 CHECK (max_pages >= 1),
        next_attempt_at TEXT,
        lease_owner TEXT,
        lease_expires_at TEXT,
        error_class TEXT CHECK (error_class IS NULL OR error_class IN {_in(ERROR_CLASSES)}),
        error_detail TEXT,
        rejected_candidates INTEGER NOT NULL DEFAULT 0 CHECK (rejected_candidates >= 0),
        updated_at TEXT NOT NULL,
        CHECK ((state = 'retry_wait') = (next_attempt_at IS NOT NULL)),
        CHECK ((state = 'running') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)),
        CHECK (window_start IS NULL OR window_end IS NULL OR window_start <= window_end)
    )""",
    """CREATE TABLE discovery_records_v3 (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES collection_runs(id),
        job_id INTEGER NOT NULL REFERENCES collection_jobs(id),
        route_id INTEGER NOT NULL REFERENCES routes(id),
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        discovered_url TEXT NOT NULL,
        normalized_url TEXT NOT NULL,
        title_hint TEXT,
        page INTEGER NOT NULL CHECK (page >= 0),
        discovered_at TEXT NOT NULL,
        article_id INTEGER REFERENCES articles(id),
        UNIQUE (job_id, page, normalized_url)
    )""",
    """CREATE TABLE article_versions (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        body_text TEXT NOT NULL CHECK (length(body_text) > 0),
        content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
        completeness TEXT NOT NULL CHECK (completeness IN ('complete', 'incomplete')),
        origin TEXT NOT NULL CHECK (origin IN ('manual_text', 'retrieval')),
        route_id INTEGER NOT NULL REFERENCES routes(id),
        recorded_at TEXT NOT NULL,
        UNIQUE (article_id, revision),
        UNIQUE (article_id, content_sha256)
    )""",
    """CREATE TABLE article_events (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        event TEXT NOT NULL,
        route_id INTEGER REFERENCES routes(id),
        original_url TEXT,
        detail TEXT,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE TRIGGER article_events_append_only_update BEFORE UPDATE ON article_events
        BEGIN SELECT RAISE(ABORT, 'article events are append-only'); END""",
    """CREATE TRIGGER article_events_append_only_delete BEFORE DELETE ON article_events
        BEGIN SELECT RAISE(ABORT, 'article events are append-only'); END""",
)

# Candidate routes from docs/sources/PUBLISHER_FEASIBILITY.md. All stay
# unknown until the route-specific guidance is recorded.
PUBLISHER_HOSTS = {
    "cbc": ("cbc.ca", "www.cbc.ca"),
    "ctv": ("ctvnews.ca", "www.ctvnews.ca", "atlantic.ctvnews.ca"),
    "global": ("globalnews.ca", "www.globalnews.ca"),
}
PUBLISHER_ROUTES = {
    "cbc": (
        ("rss-new-brunswick", "discovery", "public_internet", "CBC New Brunswick RSS feed"),
        ("site-pages", "discovery", "public_internet", "CBC regional and national pages"),
        ("article-pages", "retrieval", "public_internet", "CBC article pages"),
    ),
    "ctv": (
        ("sitemap", "discovery", "public_internet", "CTV News sitemaps"),
        ("site-pages", "discovery", "public_internet", "CTV regional and national pages"),
        ("article-pages", "retrieval", "public_internet", "CTV article pages"),
    ),
    "global": (
        ("rss-feeds", "discovery", "public_internet", "Global News New Brunswick and national RSS"),
        ("site-pages", "discovery", "public_internet", "Global News regional, national and topic pages"),
        ("article-pages", "retrieval", "public_internet", "Global News article pages"),
    ),
}
SHARED_PUBLISHER_ROUTES = (
    ("common-crawl-index", "discovery", "public_internet", "Common Crawl URL index (metadata only)"),
    ("manual-entry", "import", "none", "Links and text entered by the researcher"),
)
SYNTHETIC_ROUTES = (
    ("sample-pages", "discovery", "none", "Offline sample discovery pages"),
    ("sample-articles", "retrieval", "none", "Offline sample article text"),
    ("manual-entry", "import", "none", "Sample links and text entered in tests"),
)
PENDING_BASIS = "Awaiting route-specific guidance from the UNB copyright librarian."
PENDING_EVIDENCE = "docs/sources/UNB_COPYRIGHT_INQUIRY.md"
SYNTHETIC_BASIS = "Project-made offline sample with no third-party content."
SYNTHETIC_EVIDENCE = "docs/TECHNICAL_SPECIFICATION.md#offline-collection-implementation"
LINK_DECISION_BASIS = (
    "Client decision (Void, relayed by Vivian, 2026-11-25): the researcher may save links "
    "they found and entered by hand. Covers link metadata only, not article text."
)
LINK_DECISION_EVIDENCE = "docs/decisions/2026-11-25-manual-link-saving.md"


def utc_now() -> str:
    return iso(datetime.now(UTC))


def iso(moment: datetime) -> str:
    """Return a fixed-width UTC timestamp, so stored values compare as text."""
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=30)  # the live lanes and the pages share the file
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def schema_of(path: Path) -> int:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute("PRAGMA user_version").fetchone()[0]


def app_version_of(path: Path) -> str | None:
    """The app version that last opened this database, or None if none was recorded."""
    with closing(connect(path)) as connection:
        try:
            row = connection.execute("SELECT value FROM settings WHERE key = 'app_version'").fetchone()
        except sqlite3.OperationalError:  # schema 5 and earlier have no settings table
            return None
    return row[0] if row else None


def _record_app_version(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('app_version', ?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at "
        "WHERE value <> excluded.value", (__version__, utc_now()))


def initialize(path: Path, *, backup_before_upgrade: bool = True) -> None:
    """Create or upgrade the database. An existing database is copied to the
    backups folder before any upgrade, so the previous app version can be
    restored with matching data."""
    if backup_before_upgrade and path.exists() and path.stat().st_size:
        version = schema_of(path)
        previous = app_version_of(path) if version else None
        if 0 < version < SCHEMA_VERSION or version == SCHEMA_VERSION and previous != __version__:
            from .backup import create_backup

            create_backup(path, "pre_upgrade", note=f"Before the update from version {previous or 'unknown'} "
                                                    f"(schema {version}) to {__version__} (schema {SCHEMA_VERSION}).")
    with closing(connect(path)) as connection:
        # Table rebuilds in v3 follow SQLite's documented procedure, which
        # needs foreign key enforcement off outside the transaction and a
        # foreign key check before commit.
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == SCHEMA_VERSION:
                    _record_app_version(connection)
                    return
                if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10):
                    raise RuntimeError(f"Unsupported proof database schema {version}.")
                if version == 0:
                    install_foundation(connection)
                if version <= 1:
                    for statement in SCHEMA_V2:
                        connection.execute(statement)
                if version <= 2:
                    upgrade_to_v3(connection)
                if version <= 3:
                    upgrade_to_v4(connection)
                if version <= 4:
                    upgrade_to_v5(connection)
                if version <= 5:
                    upgrade_to_v6(connection)
                if version <= 6:
                    upgrade_to_v7(connection)
                if version <= 7:
                    upgrade_to_v8(connection)
                if version <= 8:
                    upgrade_to_v9(connection)
                if version <= 9:
                    upgrade_to_v10(connection)
                upgrade_to_v11(connection)
                if connection.execute("PRAGMA foreign_key_check").fetchall():
                    raise RuntimeError("The database upgrade failed its integrity check.")
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                _record_app_version(connection)
        finally:
            connection.execute("PRAGMA foreign_keys = ON")


def install_foundation(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V1:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO projects VALUES (?, ?, ?, ?, ?)",
        (1, "New Brunswick research preset", "2023-01-01", "2026-12-31", "America/Moncton"),
    )
    connection.executemany(
        "INSERT INTO sources VALUES (?, ?, 'disabled')",
        (("cbc", "CBC News"), ("ctv", "CTV News"), ("global", "Global News")),
    )
    connection.execute(
        "INSERT INTO articles VALUES (?, ?, ?, ?, ?, 1)",
        (1, 1, "global", "DEMO-000001", "Synthetic sample article"),
    )


def upgrade_to_v3(connection: sqlite3.Connection) -> None:
    now = utc_now()
    for statement in SCHEMA_V3:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO sources (slug, display_name, permission_state, kind) "
        "VALUES ('synthetic', 'Sample source (offline)', 'disabled', 'synthetic')"
    )
    hosts = [(slug, host) for slug, names in PUBLISHER_HOSTS.items() for host in names]
    hosts.append(("synthetic", "examples.invalid"))
    connection.executemany("INSERT INTO source_hosts VALUES (?, ?)", hosts)

    for slug, routes in PUBLISHER_ROUTES.items():
        for route in routes + SHARED_PUBLISHER_ROUTES:
            route_id = _insert_route(connection, slug, route)
            connection.executemany(
                "INSERT INTO route_permissions VALUES (?, ?, 'unknown', ?, ?, ?)",
                ((route_id, operation, PENDING_BASIS, PENDING_EVIDENCE, now) for operation in OPERATIONS),
            )
    for route in SYNTHETIC_ROUTES:
        route_id = _insert_route(connection, "synthetic", route)
        connection.executemany(
            "INSERT INTO route_permissions VALUES (?, ?, 'permitted', ?, ?, ?)",
            ((route_id, operation, SYNTHETIC_BASIS, SYNTHETIC_EVIDENCE, now) for operation in OPERATIONS),
        )
    connection.execute(
        "INSERT INTO permission_events (route_id, operation, state, basis, evidence_ref, recorded_at) "
        "SELECT route_id, operation, state, basis, evidence_ref, recorded_at FROM route_permissions"
    )
    connection.execute("INSERT INTO id_counters VALUES (1, 'ART', 1)")

    connection.execute(
        """INSERT INTO articles_v3 (id, project_id, source_slug, collection_id, origin, synthetic,
               headline, canonical_url, retrieval_state, retrieval_detail, first_seen_at)
           SELECT id, project_id, source_slug, collection_id, 'foundation_demo', 1,
               headline, NULL, 'metadata_available', NULL, ?
           FROM articles""",
        (now,),
    )
    connection.execute("DROP TABLE articles")
    connection.execute("ALTER TABLE articles_v3 RENAME TO articles")

    sample_route = connection.execute(
        "SELECT id FROM routes WHERE source_slug = 'synthetic' AND route_key = 'sample-pages'"
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO collection_jobs_v3 (id, run_id, route_id, idempotency_key, state,
               checkpoint, updated_at)
           SELECT run_id, run_id, ?, 'rehearsal:' || run_id, state, checkpoint, updated_at
           FROM collection_jobs""",
        (sample_route,),
    )
    connection.execute(
        """INSERT INTO discovery_records_v3 (run_id, job_id, route_id, source_slug, discovered_url,
               normalized_url, title_hint, page, discovered_at)
           SELECT run_id, run_id, ?, 'synthetic', discovered_url, discovered_url, title_hint,
               page, discovered_at
           FROM discovery_records""",
        (sample_route,),
    )
    connection.execute("DROP TABLE discovery_records")
    connection.execute("DROP TABLE collection_jobs")
    connection.execute("ALTER TABLE collection_jobs_v3 RENAME TO collection_jobs")
    connection.execute("ALTER TABLE discovery_records_v3 RENAME TO discovery_records")
    connection.execute(
        f"""CREATE UNIQUE INDEX collection_one_active_job_per_route
            ON collection_jobs (route_id) WHERE state IN {_in(ACTIVE_JOB_STATES)}"""
    )
    connection.execute("CREATE INDEX collection_jobs_run ON collection_jobs (run_id)")
    connection.execute("CREATE INDEX discovery_records_article ON discovery_records (article_id)")
    connection.execute("CREATE INDEX article_events_article ON article_events (article_id)")


def upgrade_to_v4(connection: sqlite3.Connection) -> None:
    """Record the client's decision that hand-entered publisher links may be saved."""
    now = utc_now()
    routes = [
        row[0] for row in connection.execute(
            """SELECT route.id FROM routes AS route JOIN sources AS source ON source.slug = route.source_slug
               WHERE source.kind = 'publisher' AND route.route_key = 'manual-entry' AND route.network = 'none'"""
        )
    ]
    for route_id in routes:
        connection.execute(
            """UPDATE route_permissions SET state = 'permitted', basis = ?, evidence_ref = ?, recorded_at = ?
               WHERE route_id = ? AND operation = 'metadata_retention'""",
            (LINK_DECISION_BASIS, LINK_DECISION_EVIDENCE, now, route_id),
        )
        connection.execute(
            "INSERT INTO permission_events (route_id, operation, state, basis, evidence_ref, recorded_at) "
            "VALUES (?, 'metadata_retention', 'permitted', ?, ?, ?)",
            (route_id, LINK_DECISION_BASIS, LINK_DECISION_EVIDENCE, now),
        )


EXCLUSION_REASONS = (
    "outside_date_range", "not_english", "keyword_criteria", "not_nb_focus", "duplicate", "video_only", "other",
)
SCREENING_STAGES = ("initial", "fulltext")
SCREENING_ACTIONS = ("include", "exclude", "defer", "undo")
ASSESSMENT_STATUSES = ("meets_criteria", "needs_review", "mismatch", "unresolved")


def _append_only(table: str) -> tuple[str, str]:
    return (
        f"""CREATE TRIGGER {table}_append_only_update BEFORE UPDATE ON {table}
            BEGIN SELECT RAISE(ABORT, '{table} rows are append-only'); END""",
        f"""CREATE TRIGGER {table}_append_only_delete BEFORE DELETE ON {table}
            BEGIN SELECT RAISE(ABORT, '{table} rows are append-only'); END""",
    )


SCHEMA_V5 = (
    """CREATE TABLE config_versions (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        sequence INTEGER NOT NULL CHECK (sequence >= 1),
        criteria_json TEXT NOT NULL,
        criteria_sha256 TEXT NOT NULL CHECK (length(criteria_sha256) = 64),
        reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
        created_at TEXT NOT NULL,
        UNIQUE (project_id, sequence),
        UNIQUE (project_id, criteria_sha256)
    )""",
    *_append_only("config_versions"),
    """ALTER TABLE articles ADD COLUMN published_date TEXT
        CHECK (published_date IS NULL OR published_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')""",
    """ALTER TABLE articles ADD COLUMN published_date_source TEXT
        CHECK (published_date_source IS NULL OR published_date_source IN ('researcher', 'extracted', 'hint'))""",
    """CREATE TABLE version_word_counts (
        version_id INTEGER NOT NULL REFERENCES article_versions(id),
        algorithm TEXT NOT NULL,
        word_count INTEGER NOT NULL CHECK (word_count >= 0),
        PRIMARY KEY (version_id, algorithm)
    )""",
    *_append_only("version_word_counts"),
    f"""CREATE TABLE assessments (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        version_id INTEGER REFERENCES article_versions(id),
        config_id INTEGER NOT NULL REFERENCES config_versions(id),
        algorithms TEXT NOT NULL,
        inputs_sha256 TEXT NOT NULL CHECK (length(inputs_sha256) = 64),
        date_result TEXT NOT NULL CHECK (date_result IN ('in_period', 'out_of_period', 'unknown')),
        language_result TEXT NOT NULL CHECK (language_result IN ('english', 'not_english', 'uncertain', 'no_text')),
        content_result TEXT NOT NULL CHECK (content_result IN ('complete', 'incomplete', 'no_text')),
        gender_result TEXT NOT NULL CHECK (gender_result IN ('met', 'review', 'not_met')),
        education_result TEXT NOT NULL CHECK (education_result IN ('met', 'review', 'not_met')),
        automated_status TEXT NOT NULL CHECK (automated_status IN {_in(ASSESSMENT_STATUSES)}),
        reasons_json TEXT NOT NULL,
        language_json TEXT NOT NULL,
        geography_json TEXT NOT NULL,
        word_count INTEGER CHECK (word_count IS NULL OR word_count >= 0),
        evaluated_at TEXT NOT NULL,
        UNIQUE (article_id, inputs_sha256)
    )""",
    *_append_only("assessments"),
    """CREATE TABLE keyword_matches (
        id INTEGER PRIMARY KEY,
        assessment_id INTEGER NOT NULL REFERENCES assessments(id),
        term_group TEXT NOT NULL,
        source_entry TEXT NOT NULL,
        term TEXT NOT NULL,
        field TEXT NOT NULL CHECK (field IN ('headline', 'subtitle', 'body')),
        start_offset INTEGER NOT NULL CHECK (start_offset >= 0),
        end_offset INTEGER NOT NULL CHECK (end_offset > start_offset),
        surface TEXT NOT NULL,
        method TEXT NOT NULL CHECK (method IN ('exact', 'normalized', 'alias', 'fuzzy')),
        status TEXT NOT NULL CHECK (status IN ('accepted', 'review')),
        note TEXT
    )""",
    *_append_only("keyword_matches"),
    """CREATE TABLE duplicate_candidates (
        id INTEGER PRIMARY KEY,
        article_a INTEGER NOT NULL REFERENCES articles(id),
        article_b INTEGER NOT NULL REFERENCES articles(id),
        method TEXT NOT NULL CHECK (method IN ('exact', 'near')),
        score REAL NOT NULL,
        evidence TEXT NOT NULL,
        algorithm TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('proposed', 'confirmed', 'rejected')),
        detected_at TEXT NOT NULL,
        decided_at TEXT,
        CHECK (article_a < article_b),
        UNIQUE (article_a, article_b, method)
    )""",
    """CREATE TABLE duplicate_groups (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        status TEXT NOT NULL CHECK (status IN ('active', 'dissolved')),
        representative_article_id INTEGER REFERENCES articles(id),
        representative_basis TEXT CHECK (representative_basis IS NULL
            OR representative_basis IN ('earliest_date', 'researcher')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE duplicate_members (
        article_id INTEGER PRIMARY KEY REFERENCES articles(id),
        group_id INTEGER NOT NULL REFERENCES duplicate_groups(id),
        basis TEXT NOT NULL,
        joined_at TEXT NOT NULL
    )""",
    """CREATE TABLE duplicate_events (
        id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL REFERENCES duplicate_groups(id),
        article_id INTEGER REFERENCES articles(id),
        event TEXT NOT NULL,
        detail TEXT,
        recorded_at TEXT NOT NULL
    )""",
    *_append_only("duplicate_events"),
    f"""CREATE TABLE screening_events (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        version_id INTEGER REFERENCES article_versions(id),
        assessment_id INTEGER REFERENCES assessments(id),
        stage TEXT NOT NULL CHECK (stage IN {_in(SCREENING_STAGES)}),
        action TEXT NOT NULL CHECK (action IN {_in(SCREENING_ACTIONS)}),
        reason_code TEXT CHECK (reason_code IS NULL OR reason_code IN {_in(EXCLUSION_REASONS)}),
        detail TEXT,
        prior_event_id INTEGER REFERENCES screening_events(id),
        actor TEXT NOT NULL CHECK (actor = 'researcher'),
        recorded_at TEXT NOT NULL,
        CHECK ((action = 'exclude') = (reason_code IS NOT NULL)),
        CHECK ((action = 'undo') = (prior_event_id IS NOT NULL)),
        CHECK (reason_code IS NOT 'other' OR length(trim(coalesce(detail, ''))) > 0)
    )""",
    *_append_only("screening_events"),
    """CREATE TABLE screening_notes (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        note TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    *_append_only("screening_notes"),
    """CREATE TABLE research_ids (
        article_id INTEGER PRIMARY KEY REFERENCES articles(id),
        research_id TEXT NOT NULL UNIQUE,
        assigned_event_id INTEGER NOT NULL REFERENCES screening_events(id),
        assigned_at TEXT NOT NULL
    )""",
    *_append_only("research_ids"),
)


def upgrade_to_v5(connection: sqlite3.Connection) -> None:
    """Add the research engine tables and record criteria version 1 from the source lists."""
    from .research.criteria import criteria_hash, criteria_json

    for statement in SCHEMA_V5:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO config_versions (project_id, sequence, criteria_json, criteria_sha256, reason, created_at) "
        "VALUES (1, 1, ?, ?, ?, ?)",
        (criteria_json(), criteria_hash(),
         "Initial criteria: the exact keyword lists and rules from the client's Data Collection Plan.", utc_now()),
    )
    connection.execute("INSERT INTO id_counters VALUES (1, 'NB', 1)")


def _insert_route(connection: sqlite3.Connection, slug: str, route: tuple[str, str, str, str]) -> int:
    key, kind, network, description = route
    return connection.execute(
        "INSERT INTO routes (source_slug, route_key, kind, network, description) VALUES (?, ?, ?, ?, ?)",
        (slug, key, kind, network, description),
    ).lastrowid


def read_foundation(path: Path) -> tuple[list[str], tuple[str, str]]:
    with closing(connect(path)) as connection:
        outlets = [
            row[0]
            for row in connection.execute(
                "SELECT display_name FROM sources WHERE kind = 'publisher' ORDER BY display_name"
            )
        ]
        article = connection.execute(
            "SELECT collection_id, headline FROM articles WHERE origin = 'foundation_demo'"
        ).fetchone()
        return outlets, article


# Version 6 adds settings, scheduled pass records, corpus snapshots and export
# history. Snapshots and their members are immutable: a new snapshot never
# overwrites an old one.
SNAPSHOT_KINDS = ("preliminary", "final")
SCHEMA_V6 = (
    """CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE scheduled_passes (
        id INTEGER PRIMARY KEY,
        trigger TEXT NOT NULL CHECK (trigger IN ('scheduled', 'catch_up', 'manual')),
        due_at TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        outcome TEXT CHECK (outcome IS NULL OR outcome IN ('complete', 'failed')),
        summary TEXT
    )""",
    f"""CREATE TABLE corpus_snapshots (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        kind TEXT NOT NULL CHECK (kind IN {_in(SNAPSHOT_KINDS)}),
        created_at TEXT NOT NULL,
        config_id INTEGER NOT NULL REFERENCES config_versions(id),
        counting_algorithm TEXT NOT NULL,
        checks_json TEXT NOT NULL,
        acknowledgement TEXT,
        manifest_sha256 TEXT NOT NULL CHECK (length(manifest_sha256) = 64),
        article_total INTEGER NOT NULL CHECK (article_total >= 0),
        word_total INTEGER NOT NULL CHECK (word_total >= 0)
    )""",
    *_append_only("corpus_snapshots"),
    """CREATE TABLE snapshot_members (
        snapshot_id INTEGER NOT NULL REFERENCES corpus_snapshots(id),
        research_id TEXT NOT NULL,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        version_id INTEGER NOT NULL REFERENCES article_versions(id),
        source_slug TEXT NOT NULL REFERENCES sources(slug),
        word_count INTEGER NOT NULL CHECK (word_count >= 0),
        content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
        fulltext_event_id INTEGER NOT NULL REFERENCES screening_events(id),
        PRIMARY KEY (snapshot_id, research_id)
    )""",
    *_append_only("snapshot_members"),
    """CREATE TABLE export_history (
        id INTEGER PRIMARY KEY,
        snapshot_id INTEGER REFERENCES corpus_snapshots(id),
        format TEXT NOT NULL,
        label TEXT NOT NULL CHECK (label IN ('preliminary', 'final')),
        created_at TEXT NOT NULL,
        counts_json TEXT NOT NULL,
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64)
    )""",
    *_append_only("export_history"),
)


def upgrade_to_v6(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V6:
        connection.execute(statement)


# Schema 7 adds indexes only, for page speed at study scale. No table or
# stored value changes, so every result is the same as under schema 6.
SCHEMA_V7 = (
    "CREATE INDEX screening_events_article ON screening_events (article_id, stage, id)",
    "CREATE INDEX screening_notes_article ON screening_notes (article_id, id)",
    "CREATE INDEX assessments_article ON assessments (article_id, id)",
    "CREATE INDEX keyword_matches_assessment ON keyword_matches (assessment_id)",
    "CREATE INDEX keyword_matches_term ON keyword_matches (term, assessment_id)",
    "CREATE INDEX duplicate_members_group ON duplicate_members (group_id)",
)


def upgrade_to_v7(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V7:
        connection.execute(statement)


# Schema 8 makes the permission history append-only, like every other audit
# table. No row changes.
# The internet-route guard on route_permissions reads routes.network, so that
# column cannot be edited either. article_versions is rebuilt without its
# one-hash-per-article rule, so the same text can be saved again as a new
# revision: to mark it complete, or to go back to an earlier text.
SCHEMA_V8 = (
    """CREATE TABLE article_versions_v8 (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        body_text TEXT NOT NULL CHECK (length(body_text) > 0),
        content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
        completeness TEXT NOT NULL CHECK (completeness IN ('complete', 'incomplete')),
        origin TEXT NOT NULL CHECK (origin IN ('manual_text', 'retrieval')),
        route_id INTEGER NOT NULL REFERENCES routes(id),
        recorded_at TEXT NOT NULL,
        UNIQUE (article_id, revision)
    )""",
    """INSERT INTO article_versions_v8 (id, article_id, revision, body_text, content_sha256, completeness,
           origin, route_id, recorded_at)
       SELECT id, article_id, revision, body_text, content_sha256, completeness, origin, route_id, recorded_at
       FROM article_versions""",
    "DROP TABLE article_versions",
    "ALTER TABLE article_versions_v8 RENAME TO article_versions",
    *_append_only("permission_events"),
    """CREATE TRIGGER routes_network_fixed BEFORE UPDATE OF network ON routes
        BEGIN SELECT RAISE(ABORT, 'route networks cannot be changed in this build'); END""",
)


def upgrade_to_v8(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V8:
        connection.execute(statement)


# Schema 9 rebuilds assessments without its one-check-per-inputs rule. An
# article that goes back to an earlier state (a date cleared, an earlier text
# saved again) gets a new check, so its latest check is always its current one.
# Rows and ids are kept, so keyword matches still point at their checks.
SCHEMA_V9 = (
    f"""CREATE TABLE assessments_v9 (
        id INTEGER PRIMARY KEY,
        article_id INTEGER NOT NULL REFERENCES articles(id),
        version_id INTEGER REFERENCES article_versions(id),
        config_id INTEGER NOT NULL REFERENCES config_versions(id),
        algorithms TEXT NOT NULL,
        inputs_sha256 TEXT NOT NULL CHECK (length(inputs_sha256) = 64),
        date_result TEXT NOT NULL CHECK (date_result IN ('in_period', 'out_of_period', 'unknown')),
        language_result TEXT NOT NULL CHECK (language_result IN ('english', 'not_english', 'uncertain', 'no_text')),
        content_result TEXT NOT NULL CHECK (content_result IN ('complete', 'incomplete', 'no_text')),
        gender_result TEXT NOT NULL CHECK (gender_result IN ('met', 'review', 'not_met')),
        education_result TEXT NOT NULL CHECK (education_result IN ('met', 'review', 'not_met')),
        automated_status TEXT NOT NULL CHECK (automated_status IN {_in(ASSESSMENT_STATUSES)}),
        reasons_json TEXT NOT NULL,
        language_json TEXT NOT NULL,
        geography_json TEXT NOT NULL,
        word_count INTEGER CHECK (word_count IS NULL OR word_count >= 0),
        evaluated_at TEXT NOT NULL
    )""",
    """INSERT INTO assessments_v9 SELECT id, article_id, version_id, config_id, algorithms, inputs_sha256,
           date_result, language_result, content_result, gender_result, education_result, automated_status,
           reasons_json, language_json, geography_json, word_count, evaluated_at FROM assessments""",
    "DROP TABLE assessments",
    "ALTER TABLE assessments_v9 RENAME TO assessments",
    *_append_only("assessments"),
    "CREATE INDEX assessments_article ON assessments (article_id, id)",
)


def upgrade_to_v9(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V9:
        connection.execute(statement)


# Schema 10 keeps each snapshot's research log as it was when the snapshot was
# made (F09), so the log always matches that snapshot's counts. Snapshots made
# before schema 10 have no stored log. It also keeps the byline read from a
# saved page, for the research log's author column (TECH §6).
SCHEMA_V10 = (
    "ALTER TABLE articles ADD COLUMN byline TEXT",
    """CREATE TABLE snapshot_logs (
        snapshot_id INTEGER PRIMARY KEY REFERENCES corpus_snapshots(id),
        header_json TEXT NOT NULL,
        rows_json TEXT NOT NULL,
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64)
    )""",
    *_append_only("snapshot_logs"),
)


def upgrade_to_v10(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_V10:
        connection.execute(statement)


# Schema 11 records the client's December 15, 2026 decision approving
# automated collection where allowed (docs/decisions/2026-12-15-...). Only the
# routes named there may be permitted on the internet; every other internet
# route stays refused by the same kind of trigger as before. The approvals
# table is filled only here and cannot be edited, so the list can only grow
# through a reviewed migration. A permission can still be revoked at any time.
# collection_runs is rebuilt so live runs can be recorded beside synthetic ones.
# articles.download_tier orders downloads: 0 New Brunswick likely, or a link
# Void added themself (every article before schema 11, and any added by hand
# since), 1 other, 2 video or non-article pages. Discovery sets the tier of
# the links it finds.
LIVE_DECISION_EVIDENCE = "docs/decisions/2026-12-15-automated-retrieval-where-allowed.md"
LIVE_DECISION_BASIS = (
    "Client decision (Void, relayed by Vivian, 2026-12-15): automated collection approved where the UNB "
    "copyright librarian cleared it, the publisher's terms do not forbid it and robots.txt allows it. "
    "Slow, one request at a time per site, private text only."
)
LIVE_ROUTE_APPROVALS = {
    ("ctv", "sitemap"): ("discovery", "metadata_retention"),
    ("global", "news-sitemap"): ("discovery", "metadata_retention"),
    ("ctv", "article-pages"): ("retrieval", "text_retention", "metadata_retention"),
    ("global", "article-pages"): ("retrieval", "text_retention", "metadata_retention"),
    ("cbc", "rss-new-brunswick"): ("discovery", "metadata_retention"),
    ("cbc", "common-crawl-index"): ("discovery", "metadata_retention"),
    ("ctv", "common-crawl-index"): ("discovery", "metadata_retention"),
    ("global", "common-crawl-index"): ("discovery", "metadata_retention"),
}
RUN_MODES = ("synthetic", "live")
SCHEMA_V11 = (
    "DROP TRIGGER route_permissions_offline_insert",
    "DROP TRIGGER route_permissions_offline_update",
    """CREATE TABLE live_route_approvals (
        route_id INTEGER PRIMARY KEY REFERENCES routes(id),
        evidence_ref TEXT NOT NULL,
        approved_at TEXT NOT NULL
    )""",
    *_append_only("live_route_approvals"),
    """CREATE TRIGGER route_permissions_live_insert
        BEFORE INSERT ON route_permissions
        WHEN NEW.state = 'permitted'
            AND (SELECT network FROM routes WHERE id = NEW.route_id) <> 'none'
            AND NOT EXISTS (SELECT 1 FROM live_route_approvals WHERE route_id = NEW.route_id)
        BEGIN SELECT RAISE(ABORT, 'this internet route is not approved for automated collection'); END""",
    """CREATE TRIGGER route_permissions_live_update
        BEFORE UPDATE ON route_permissions
        WHEN NEW.state = 'permitted'
            AND (SELECT network FROM routes WHERE id = NEW.route_id) <> 'none'
            AND NOT EXISTS (SELECT 1 FROM live_route_approvals WHERE route_id = NEW.route_id)
        BEGIN SELECT RAISE(ABORT, 'this internet route is not approved for automated collection'); END""",
    f"""CREATE TABLE collection_runs_v11 (
        id INTEGER PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        mode TEXT NOT NULL CHECK (mode IN {_in(RUN_MODES)}),
        adapter_version TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "INSERT INTO collection_runs_v11 SELECT id, project_id, mode, adapter_version, created_at FROM collection_runs",
    "DROP TABLE collection_runs",
    "ALTER TABLE collection_runs_v11 RENAME TO collection_runs",
    "ALTER TABLE articles ADD COLUMN download_tier INTEGER NOT NULL DEFAULT 0 CHECK (download_tier IN (0, 1, 2))",
    "CREATE INDEX articles_download_queue ON articles (source_slug, retrieval_state, download_tier, id)",
)


def upgrade_to_v11(connection: sqlite3.Connection) -> None:
    now = utc_now()
    for statement in SCHEMA_V11:
        connection.execute(statement)
    if connection.execute("SELECT 1 FROM routes WHERE source_slug = 'global' AND route_key = 'news-sitemap'"
                          ).fetchone() is None:
        route_id = _insert_route(connection, "global", (
            "news-sitemap", "discovery", "public_internet", "Global News sitemap of recent articles"))
        connection.executemany(
            "INSERT INTO route_permissions VALUES (?, ?, 'unknown', ?, ?, ?)",
            ((route_id, operation, PENDING_BASIS, PENDING_EVIDENCE, now) for operation in OPERATIONS),
        )
    for (slug, key), operations in LIVE_ROUTE_APPROVALS.items():
        route_id = connection.execute(
            "SELECT id FROM routes WHERE source_slug = ? AND route_key = ?", (slug, key)).fetchone()[0]
        connection.execute("INSERT INTO live_route_approvals VALUES (?, ?, ?)", (route_id, LIVE_DECISION_EVIDENCE, now))
        for operation in operations:
            connection.execute(
                """UPDATE route_permissions SET state = 'permitted', basis = ?, evidence_ref = ?, recorded_at = ?
                   WHERE route_id = ? AND operation = ?""",
                (LIVE_DECISION_BASIS, LIVE_DECISION_EVIDENCE, now, route_id, operation),
            )
            connection.execute(
                "INSERT INTO permission_events (route_id, operation, state, basis, evidence_ref, recorded_at) "
                "VALUES (?, ?, 'permitted', ?, ?, ?)",
                (route_id, operation, LIVE_DECISION_BASIS, LIVE_DECISION_EVIDENCE, now),
            )
    connection.execute(
        """CREATE TRIGGER live_route_approvals_fixed BEFORE INSERT ON live_route_approvals
            BEGIN SELECT RAISE(ABORT, 'approved routes are set by a reviewed migration only'); END""")
