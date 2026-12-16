"""Offline v0.2.0 collection tests: migration, jobs, permissions, identity, import and coverage.

All data is synthetic. No test makes a network request.
"""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from research_collector.adapters import (
    AdapterError, Candidate, DiscoveryPage, RetrievedText, SampleDiscovery, SampleRetrieval,
)
from research_collector.articles import (
    add_manual_url, article_state, import_manual_text, mark_manual_resolution, retrieve_article,
)
from research_collector.collection import current_rehearsal, process_page, start_rehearsal
from research_collector.coverage import (
    ReferenceItem, coverage_matrix, job_status, reference_sensitivity, study_months,
)
from research_collector.database import (
    SCHEMA_V2, SCHEMA_VERSION, connect, initialize, install_foundation, iso, upgrade_to_v3,
)
from research_collector.jobs import (
    backoff_delay, change_state, create_job, load_job, recover_interrupted, run_step,
)
from research_collector.permissions import decide, find_route, record_permission, require
from research_collector.urls import InvalidUrl, normalize_url

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Base(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        initialize(self.database)

    def route(self, source="synthetic", key="sample-pages"):
        with closing(connect(self.database)) as connection:
            return find_route(connection, source, key)

    def new_job(self, route=None, key="job-1", window=None, max_attempts=4, max_pages=500):
        route = route or self.route()
        with closing(connect(self.database)) as connection, connection:
            run = connection.execute(
                "INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                "VALUES (1, 'synthetic', 'synthetic-v1', ?)", (iso(T0),),
            ).lastrowid
            return create_job(connection, run, route.id, key, T0, window, max_attempts, max_pages)

    def job(self, job_id):
        with closing(connect(self.database)) as connection:
            return load_job(connection, job_id)

    def count(self, sql, *parameters):
        with closing(connect(self.database)) as connection:
            return connection.execute(sql, parameters).fetchone()[0]


class MigrationTest(unittest.TestCase):
    def test_v2_database_with_rehearsal_upgrades_without_loss(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "v2.sqlite3"
            with closing(connect(database)) as connection, connection:
                install_foundation(connection)
                for statement in SCHEMA_V2:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version = 2")
                connection.execute(
                    "INSERT INTO collection_runs VALUES (1, 1, 'synthetic', 'synthetic-v1', '2026-11-25T00:00:00')"
                )
                connection.execute("INSERT INTO collection_jobs VALUES (1, 'paused', 1, '2026-11-25T00:00:00')")
                connection.executemany(
                    "INSERT INTO discovery_records VALUES (1, ?, ?, 0, '2026-11-25T00:00:00')",
                    (("https://examples.invalid/story/a", "A"), ("https://examples.invalid/story/b", "B")),
                )
            initialize(database)
            run = current_rehearsal(database)
            self.assertEqual((run.run_id, run.state, run.checkpoint, run.candidates, run.observations),
                             (1, "paused", 1, 2, 2))
            with closing(connect(database)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            # The migrated paused job resumes with the new job model.
            change_state(database, 1, "resume", T0)
            self.assertEqual(process_page(database, 1, 1), "complete")

    def test_v3_database_upgrades_to_v4_with_link_decision_and_history(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "v3.sqlite3"
            with closing(connect(database)) as connection:
                connection.execute("PRAGMA foreign_keys = OFF")
                with connection:
                    install_foundation(connection)
                    for statement in SCHEMA_V2:
                        connection.execute(statement)
                    upgrade_to_v3(connection)
                    connection.execute("PRAGMA user_version = 3")
            self.assertEqual(add_manual_url(database, "ctv", "https://www.ctvnews.ca/a").status, "blocked")
            initialize(database)
            self.assertEqual(add_manual_url(database, "ctv", "https://www.ctvnews.ca/a").status, "added")
            with closing(connect(database)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM permission_events WHERE state = 'permitted' "
                    "AND evidence_ref LIKE '%manual-link-saving%'").fetchone()[0], 3)

    def test_failed_v3_upgrade_leaves_v2_database_unchanged(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "v2.sqlite3"
            with closing(connect(database)) as connection, connection:
                install_foundation(connection)
                for statement in SCHEMA_V2:
                    connection.execute(statement)
                connection.execute("CREATE TABLE routes (sentinel TEXT)")
                connection.execute("PRAGMA user_version = 2")
            with self.assertRaises(sqlite3.OperationalError):
                initialize(database)
            with closing(connect(database)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
                columns = [row[1] for row in connection.execute("PRAGMA table_info(sources)")]
                self.assertNotIn("kind", columns)


class PermissionTest(Base):
    def test_publisher_permissions_come_only_from_the_two_client_decisions(self):
        with closing(connect(self.database)) as connection:
            permitted = connection.execute(
                """SELECT r.source_slug, r.route_key, p.operation, p.evidence_ref
                   FROM route_permissions AS p JOIN routes AS r ON r.id = p.route_id
                   JOIN sources AS s ON s.slug = r.source_slug
                   WHERE s.kind = 'publisher' AND p.state <> 'unknown'
                     AND r.route_key = 'manual-entry' ORDER BY 1"""
            ).fetchall()
            evidence = {row[0] for row in connection.execute(
                """SELECT p.evidence_ref FROM route_permissions AS p JOIN routes AS r ON r.id = p.route_id
                   JOIN sources AS s ON s.slug = r.source_slug WHERE s.kind = 'publisher' AND p.state <> 'unknown'""")}
        self.assertEqual(evidence, {"docs/decisions/2026-11-25-manual-link-saving.md",
                                    "docs/decisions/2026-12-15-automated-retrieval-where-allowed.md"})
        self.assertEqual(
            permitted,
            [(slug, "manual-entry", "metadata_retention", "docs/decisions/2026-11-25-manual-link-saving.md")
             for slug in ("cbc", "ctv", "global")],
        )
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "global", "rss-feeds")
            self.assertFalse(decide(connection, route, "discovery").permitted)

    def test_unapproved_network_route_cannot_be_permitted(self):
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "global", "site-pages")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "not approved for automated collection"):
                with connection:
                    record_permission(connection, route, "retrieval", "permitted", "basis", "evidence")
            self.assertEqual(decide(connection, route, "retrieval").state, "unknown")  # site-pages stays off

    def test_permitted_requires_basis_and_evidence(self):
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "global", "manual-entry")
            with self.assertRaises(sqlite3.IntegrityError), connection:
                record_permission(connection, route, "metadata_retention", "permitted", "", "")

    def test_permission_changes_are_recorded_in_history(self):
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "cbc", "manual-entry")
            before = connection.execute("SELECT COUNT(*) FROM permission_events").fetchone()[0]
            with connection:
                record_permission(connection, route, "export", "denied", "Example denial", "test")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM permission_events").fetchone()[0], before + 1)
            self.assertEqual(decide(connection, route, "export").state, "denied")

    def test_a_route_cannot_be_moved_off_the_internet_by_editing_it(self):
        with closing(connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError), connection:
                connection.execute("UPDATE routes SET network = 'none' WHERE network <> 'none'")

    def test_permission_history_is_append_only(self):
        with closing(connect(self.database)) as connection:
            for statement in ("UPDATE permission_events SET state = 'permitted'", "DELETE FROM permission_events"):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError), connection:
                    connection.execute(statement)

    def test_discovery_job_on_unpermitted_route_is_restricted_without_calling_adapter(self):
        route = self.route("global", "rss-feeds")
        job_id = self.new_job(route)
        adapter = SampleDiscovery()
        result = run_step(self.database, job_id, adapter, T0)
        self.assertEqual(result.outcome, "restricted")
        self.assertEqual(result.job.error_class, "permission_pending")
        self.assertEqual(adapter.calls, 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 0)

    def test_revoked_permission_stops_a_queued_job(self):
        job_id = self.new_job()
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), T0).outcome, "saved")
        with closing(connect(self.database)) as connection, connection:
            record_permission(connection, self.route(), "discovery", "denied", "Test revocation", "test")
        adapter = SampleDiscovery()
        self.assertEqual(run_step(self.database, job_id, adapter, T0).outcome, "restricted")
        self.assertEqual(adapter.calls, 0)

    def test_network_adapter_is_refused_even_on_permitted_route(self):
        job_id = self.new_job()
        adapter = SampleDiscovery(network="public_internet")
        self.assertEqual(run_step(self.database, job_id, adapter, T0).outcome, "restricted")
        self.assertEqual(adapter.calls, 0)


class JobTest(Base):
    def test_job_completes_and_counts_distinct_candidates(self):
        job_id = self.new_job()
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), T0).outcome, "saved")
        result = run_step(self.database, job_id, SampleDiscovery(), T0)
        self.assertEqual((result.outcome, result.job.state, result.job.checkpoint), ("complete", "complete", 2))
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 4)
        self.assertEqual(self.count("SELECT COUNT(DISTINCT article_id) FROM discovery_records"), 3)
        self.assertEqual(self.count("SELECT COUNT(*) FROM articles WHERE origin = 'discovery'"), 3)
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), T0).outcome, "not_runnable")

    def test_idempotency_key_and_one_active_job_per_route(self):
        self.assertIsNotNone(self.new_job(key="a"))
        self.assertIsNone(self.new_job(key="a"))
        self.assertIsNone(self.new_job(key="b"))  # route already has an active job

    def test_stale_checkpoint_submission_is_ignored(self):
        job_id = self.new_job()
        run_step(self.database, job_id, SampleDiscovery(), T0)
        adapter = SampleDiscovery()
        self.assertEqual(run_step(self.database, job_id, adapter, T0, expected_checkpoint=0).outcome, "not_runnable")
        self.assertEqual(adapter.calls, 0)

    def test_transient_failure_retries_with_backoff_then_succeeds(self):
        job_id = self.new_job()
        adapter = SampleDiscovery(failures={0: [AdapterError("timeout", "Timed out")]})
        result = run_step(self.database, job_id, adapter, T0, rng=random.Random(1))
        self.assertEqual((result.outcome, result.job.attempts, result.job.error_class), ("retry_wait", 1, "timeout"))
        retry_at = datetime.fromisoformat(result.job.next_attempt_at)
        self.assertGreaterEqual(retry_at - T0, timedelta(seconds=15))
        self.assertLessEqual(retry_at - T0, timedelta(seconds=30))
        # Not yet due: nothing runs.
        self.assertEqual(run_step(self.database, job_id, adapter, T0 + timedelta(seconds=1)).outcome, "not_runnable")
        result = run_step(self.database, job_id, adapter, retry_at)
        self.assertEqual((result.outcome, result.job.attempts, result.job.error_class), ("saved", 0, None))

    def test_retries_are_bounded_then_job_fails_without_losing_saved_pages(self):
        job_id = self.new_job(max_attempts=3)
        run_step(self.database, job_id, SampleDiscovery(), T0)
        adapter = SampleDiscovery(failures={1: [AdapterError("server_error", "HTTP 503")] * 3})
        moment = T0
        outcomes = []
        for _ in range(3):
            result = run_step(self.database, job_id, adapter, moment, rng=random.Random(2))
            outcomes.append(result.outcome)
            moment = datetime.fromisoformat(result.job.next_attempt_at) if result.job.next_attempt_at else moment
        self.assertEqual(outcomes, ["retry_wait", "retry_wait", "failed"])
        job = self.job(job_id)
        self.assertEqual((job.state, job.checkpoint, job.attempts, job.error_class), ("failed", 1, 3, "server_error"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 2)
        self.assertTrue(change_state(self.database, job_id, "retry", moment))
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), moment).outcome, "complete")

    def test_retry_after_is_honoured_and_recurring_rate_limit_pauses(self):
        job_id = self.new_job(max_attempts=2)
        adapter = SampleDiscovery(failures={0: [AdapterError("rate_limited", "HTTP 429", retry_after=900)] * 2})
        result = run_step(self.database, job_id, adapter, T0, rng=random.Random(3))
        self.assertGreaterEqual(datetime.fromisoformat(result.job.next_attempt_at) - T0, timedelta(seconds=900))
        result = run_step(self.database, job_id, adapter, T0 + timedelta(seconds=901))
        self.assertEqual((result.outcome, result.job.state, result.job.error_class), ("paused", "paused", "rate_limited"))

    def test_access_denied_restricts_route_without_retry(self):
        job_id = self.new_job()
        adapter = SampleDiscovery(failures={0: [AdapterError("access_denied", "HTTP 403")]})
        result = run_step(self.database, job_id, adapter, T0)
        self.assertEqual((result.outcome, result.job.attempts), ("restricted", 0))
        self.assertEqual(run_step(self.database, job_id, adapter, T0 + timedelta(days=1)).outcome, "not_runnable")

    def test_parser_failure_and_adapter_defects_fail_without_retry(self):
        job_id = self.new_job()
        adapter = SampleDiscovery(failures={0: [AdapterError("parser_failure", "Unexpected layout")]})
        self.assertEqual(run_step(self.database, job_id, adapter, T0).outcome, "failed")

        class Broken(SampleDiscovery):
            def discover(self, checkpoint):
                raise KeyError("defect")

        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE collection_jobs SET state = 'cancelled' WHERE state = 'failed'")
        job_id = self.new_job(key="job-2")
        result = run_step(self.database, job_id, Broken(), T0)
        self.assertEqual((result.outcome, result.job.error_class), ("failed", "internal"))
        self.assertNotIn("KeyError", result.job.error_detail)
        self.assertTrue(list((self.database.parent / "logs").glob("*")))

    def test_malformed_candidates_are_rejected_and_counted(self):
        pages = ((
            Candidate("https://examples.invalid/story/ok", "OK"),
            Candidate("javascript:alert(1)", "bad scheme"),
            Candidate("https://evil.example/story", "other host"),
            Candidate("https://user:pw@examples.invalid/x", "credentials"),
            Candidate("https://examples.invalid/story/ok#comments", "same article"),
            Candidate(None, "missing"),
        ),)
        job_id = self.new_job()
        result = run_step(self.database, job_id, SampleDiscovery(pages=pages), T0)
        self.assertEqual((result.outcome, result.job.rejected_candidates), ("complete", 4))
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 1)

    def test_pagination_that_does_not_advance_fails_as_invalid_data(self):
        class Looping(SampleDiscovery):
            def discover(self, checkpoint):
                return DiscoveryPage((), checkpoint)

        job_id = self.new_job()
        result = run_step(self.database, job_id, Looping(), T0)
        self.assertEqual((result.outcome, result.job.error_class), ("failed", "invalid_data"))

    def test_page_limit_stops_runaway_pagination(self):
        pages = tuple((Candidate(f"https://examples.invalid/story/{n}"),) for n in range(10))
        job_id = self.new_job(max_pages=3)
        outcomes = [run_step(self.database, job_id, SampleDiscovery(pages=pages), T0).outcome for _ in range(3)]
        self.assertEqual(outcomes, ["saved", "saved", "failed"])
        self.assertEqual(self.job(job_id).error_class, "invalid_data")

    def test_pause_or_cancel_during_fetch_discards_the_in_flight_page(self):
        job_id = self.new_job()
        database = self.database

        class PausesMidway(SampleDiscovery):
            def discover(self, checkpoint):
                change_state(database, job_id, "pause", T0)
                return super().discover(checkpoint)

        result = run_step(self.database, job_id, PausesMidway(), T0)
        self.assertEqual((result.outcome, result.job.state, result.job.checkpoint), ("discarded", "paused", 0))
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 0)
        change_state(self.database, job_id, "resume", T0)
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), T0).outcome, "saved")

    def test_interrupted_job_recovers_at_saved_checkpoint(self):
        job_id = self.new_job()
        run_step(self.database, job_id, SampleDiscovery(), T0)
        database = self.database

        class Crashes(SampleDiscovery):
            def discover(self, checkpoint):
                raise SystemExit  # simulates the process stopping mid-request

        with self.assertRaises(SystemExit):
            run_step(self.database, job_id, Crashes(), T0)
        self.assertEqual(self.job(job_id).state, "running")
        # Before the lease expires, a periodic recovery leaves it alone.
        self.assertEqual(recover_interrupted(database, T0 + timedelta(minutes=1)), 0)
        self.assertEqual(recover_interrupted(database, T0 + timedelta(minutes=1), all_running=True), 1)
        job = self.job(job_id)
        self.assertEqual((job.state, job.checkpoint), ("queued", 1))
        self.assertEqual(run_step(self.database, job_id, SampleDiscovery(), T0).outcome, "complete")
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 4)

    def test_failed_page_commit_rolls_back_and_releases_job(self):
        job_id = self.new_job()
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""CREATE TRIGGER fail_commit BEFORE UPDATE OF checkpoint ON collection_jobs
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            run_step(self.database, job_id, SampleDiscovery(), T0)
        job = self.job(job_id)
        self.assertEqual((job.state, job.checkpoint), ("queued", 0))
        self.assertEqual(self.count("SELECT COUNT(*) FROM discovery_records"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM articles WHERE origin = 'discovery'"), 0)

    def test_backoff_is_bounded(self):
        rng = random.Random(4)
        for attempt in range(1, 30):
            self.assertLessEqual(backoff_delay(attempt, rng), 3600)
        self.assertEqual(backoff_delay(1, rng, retry_after=10**9), 6 * 3600)

    def test_rehearsal_web_flow_still_uses_one_page_at_a_time(self):
        start_rehearsal(self.database, 0)
        run = current_rehearsal(self.database)
        self.assertEqual(process_page(self.database, run.run_id, 0), "saved")
        self.assertEqual(process_page(self.database, run.run_id, 0), "not_runnable")
        self.assertEqual(process_page(self.database, run.run_id, 1), "complete")


class IdentityAndImportTest(Base):
    def test_url_normalization(self):
        hosts = {"globalnews.ca", "www.globalnews.ca"}
        self.assertEqual(
            normalize_url("HTTP://www.GlobalNews.ca/news/1/story/?utm_source=x&id=7&fbclid=y#top", hosts),
            "https://globalnews.ca/news/1/story/?id=7",
        )
        self.assertEqual(normalize_url("https://globalnews.ca", hosts), "https://globalnews.ca/")
        for bad in (
            "ftp://globalnews.ca/x", "https://globalnews.ca:8443/x", "https://127.0.0.1/x",
            "https://[::1]/x", "https://a@globalnews.ca/x", "https://globalnews.ca/a b",
            "https://notglobalnews.ca/x", " https://globalnews.ca/x", "", "https://globalnews.ca/" + "a" * 3000,
        ):
            with self.subTest(bad=bad), self.assertRaises(InvalidUrl):
                normalize_url(bad, hosts)

    def test_manual_url_for_publisher_is_saved_but_its_text_is_not(self):
        result = add_manual_url(self.database, "global", "https://www.globalnews.ca/news/1/x/?utm_source=a")
        self.assertEqual((result.status, result.collection_id), ("added", "ART-000001"))
        self.assertEqual(
            self.count("SELECT synthetic || origin || canonical_url FROM articles WHERE collection_id = 'ART-000001'"),
            "0manual_urlhttps://globalnews.ca/news/1/x/",
        )
        text = import_manual_text(self.database, "ART-000001", "Article text", True)
        self.assertEqual(text.status, "blocked")
        self.assertEqual(self.count("SELECT COUNT(*) FROM article_versions"), 0)

    def test_manual_url_is_blocked_when_link_saving_is_revoked(self):
        with closing(connect(self.database)) as connection, connection:
            record_permission(connection, self.route("cbc", "manual-entry"), "metadata_retention",
                              "denied", "Test revocation", "test")
        before = self.count("SELECT COUNT(*) FROM articles")
        result = add_manual_url(self.database, "cbc", "https://www.cbc.ca/news/1")
        self.assertEqual(result.status, "blocked")
        self.assertIn("Nothing was saved", result.message)
        self.assertEqual(self.count("SELECT COUNT(*) FROM articles"), before)

    def test_manual_url_added_deduplicated_and_provenance_recorded(self):
        added = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/a?utm_medium=e", "  A  story ")
        self.assertEqual((added.status, added.collection_id), ("added", "ART-000001"))
        again = add_manual_url(self.database, "synthetic", "http://www.examples.invalid/story/a")
        self.assertEqual((again.status, again.collection_id), ("invalid", None))  # www host not listed
        again = add_manual_url(self.database, "synthetic", "http://examples.invalid/story/a#x")
        self.assertEqual((again.status, again.collection_id), ("duplicate", "ART-000001"))
        self.assertEqual(self.count("SELECT headline FROM articles WHERE collection_id = 'ART-000001'"), "A story")
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM article_events WHERE event IN ('identified', 'manual_url_repeated')"), 2,
        )
        self.assertEqual(article_state(self.database, "ART-000001"), ("discovered", None, 0))

    def test_discovery_and_manual_import_share_article_identity(self):
        add_manual_url(self.database, "synthetic", "https://examples.invalid/story/classroom")
        job_id = self.new_job()
        run_step(self.database, job_id, SampleDiscovery(), T0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM articles WHERE source_slug = 'synthetic'"), 2)
        self.assertEqual(
            self.count("SELECT origin FROM articles WHERE canonical_url LIKE '%classroom'"), "manual_url",
        )

    def test_collection_ids_are_never_reused(self):
        first = add_manual_url(self.database, "synthetic", "https://examples.invalid/1").collection_id
        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE articles SET canonical_url = NULL WHERE collection_id = ?", (first,))
        second = add_manual_url(self.database, "synthetic", "https://examples.invalid/2").collection_id
        self.assertEqual((first, second), ("ART-000001", "ART-000002"))

    def test_article_events_are_append_only(self):
        add_manual_url(self.database, "synthetic", "https://examples.invalid/1")
        with closing(connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError), connection:
                connection.execute("DELETE FROM article_events")
            with self.assertRaises(sqlite3.IntegrityError), connection:
                connection.execute("UPDATE article_events SET detail = 'x'")

    def test_same_text_can_be_marked_complete_and_an_earlier_text_restored(self):
        cid = add_manual_url(self.database, "synthetic", "https://examples.invalid/1").collection_id
        self.assertEqual(import_manual_text(self.database, cid, "Text A", False).status, "added")
        self.assertEqual(import_manual_text(self.database, cid, "Text A", True).status, "added")
        self.assertEqual(article_state(self.database, cid), ("text_available", None, 2))
        self.assertEqual(import_manual_text(self.database, cid, "Text B", True).status, "added")
        self.assertEqual(import_manual_text(self.database, cid, "Text A", True).status, "added")  # back to A
        self.assertEqual(import_manual_text(self.database, cid, "Text A", True).status, "unchanged")
        self.assertEqual(self.count("SELECT body_text FROM article_versions ORDER BY revision DESC LIMIT 1"), "Text A")

    def test_manual_text_versions_and_incomplete_text_stays_unresolved(self):
        cid = add_manual_url(self.database, "synthetic", "https://examples.invalid/1").collection_id
        result = import_manual_text(self.database, cid, "First paragraph.\r\n\r\nSecond", complete=False)
        self.assertEqual(result.status, "added")
        self.assertEqual(article_state(self.database, cid), ("text_incomplete", None, 1))
        self.assertEqual(import_manual_text(self.database, cid, "First paragraph.\n\nSecond\n", False).status, "unchanged")
        self.assertEqual(import_manual_text(self.database, cid, "First paragraph.\n\nSecond paragraph.", True).status, "added")
        self.assertEqual(article_state(self.database, cid), ("text_available", None, 2))
        self.assertEqual(
            self.count("SELECT origin FROM article_versions WHERE revision = 2"), "manual_text",
        )
        for bad in ("", "   \n ", "nul\x00byte", "x" * 1_000_001):
            with self.subTest(length=len(bad)):
                self.assertEqual(import_manual_text(self.database, cid, bad, True).status, "invalid")
        self.assertEqual(import_manual_text(self.database, "ART-999999", "text", True).status, "invalid")

    def test_manual_text_for_publisher_article_is_blocked(self):
        # The foundation demo record belongs to a publisher source with unknown permissions.
        result = import_manual_text(self.database, "DEMO-000001", "Some text", True)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(self.count("SELECT COUNT(*) FROM article_versions"), 0)

    def test_retrieval_is_gated_and_failures_stay_unresolved(self):
        cid = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/a").collection_id
        adapter = SampleRetrieval({"https://examples.invalid/story/a": RetrievedText("Body text.", True)})
        self.assertEqual(retrieve_article(self.database, cid, "sample-articles", adapter), "text_available")
        self.assertEqual(self.count("SELECT origin FROM article_versions"), "retrieval")

        missing = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/b").collection_id
        self.assertEqual(retrieve_article(self.database, missing, "sample-articles", adapter), "retrieval_failed")
        state, detail, versions = article_state(self.database, missing)
        self.assertEqual((state, versions), ("retrieval_failed", 0))
        self.assertIn("parser_failure", detail)
        mark_manual_resolution(self.database, missing, "Check the original page.")
        self.assertEqual(article_state(self.database, missing)[0], "manual_resolution")

        partial = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/c").collection_id
        adapter.texts["https://examples.invalid/story/c"] = RetrievedText("Only the first half", False)
        self.assertEqual(retrieve_article(self.database, partial, "sample-articles", adapter), "text_incomplete")

        with closing(connect(self.database)) as connection, connection:
            record_permission(connection, self.route("synthetic", "sample-articles"), "text_retention",
                              "denied", "Test denial", "test")
        blocked = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/d").collection_id
        calls = adapter.calls
        self.assertEqual(retrieve_article(self.database, blocked, "sample-articles", adapter), "retrieval_blocked")
        self.assertEqual(adapter.calls, calls)
        self.assertIn("text_retention is denied", article_state(self.database, blocked)[1])

    def test_retrieval_never_runs_a_network_adapter(self):
        cid = add_manual_url(self.database, "synthetic", "https://examples.invalid/story/a").collection_id
        adapter = SampleRetrieval({"https://examples.invalid/story/a": RetrievedText("Body", True)},
                                  network="public_internet")
        self.assertEqual(retrieve_article(self.database, cid, "sample-articles", adapter), "retrieval_blocked")
        self.assertEqual(adapter.calls, 0)

    def test_no_article_state_means_excluded(self):
        with closing(connect(self.database)) as connection:
            sql = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'articles'").fetchone()[0]
        self.assertNotIn("exclud", sql.lower())
        self.assertNotIn("reject", sql.lower())


class CoverageTest(Base):
    def test_study_months_clamp_to_today(self):
        months = study_months(date(2023, 1, 1), date(2026, 12, 31), date(2026, 11, 25))
        self.assertEqual((months[0], months[-1], len(months)), ("2023-01", "2026-11", 47))

    def test_job_status_mapping(self):
        self.assertEqual(job_status("complete", 3, 5), "pass_complete")
        self.assertEqual(job_status("complete", 3, 0), "no_candidates")
        self.assertEqual(job_status("cancelled", 0, 0), "not_run")
        self.assertEqual(job_status("cancelled", 2, 1), "partial")
        self.assertEqual(job_status("retry_wait", 1, 0), "in_progress")
        self.assertEqual(job_status("restricted", 0, 0), "restricted")

    def test_matrix_reports_restricted_window_and_not_run_elsewhere(self):
        job_id = self.new_job(self.route("global", "rss-feeds"), window=("2023-01-01", "2023-02-28"))
        run_step(self.database, job_id, SampleDiscovery(), T0)
        cells = [c for c in coverage_matrix(self.database, date(2023, 4, 15))
                 if (c.source_slug, c.route_key) == ("global", "rss-feeds")]
        self.assertEqual([(c.month, c.status) for c in cells],
                         [("2023-01", "restricted"), ("2023-02", "restricted"),
                          ("2023-03", "not_run"), ("2023-04", "not_run")])
        self.assertTrue(all(c.source_slug != "synthetic" for c in coverage_matrix(self.database, date(2023, 1, 2))))

    def test_reference_sensitivity_keeps_denominators_separate(self):
        items = [
            ReferenceItem("Global", 2023, "https://examples.invalid/a", True),
            ReferenceItem("Global", 2023, "https://examples.invalid/b", True),
            ReferenceItem("Global", 2023, "https://examples.invalid/c", True, testable=False),
            ReferenceItem("Global", 2023, "https://examples.invalid/n", False),
            ReferenceItem("CBC", 2024, "https://examples.invalid/d", True),
        ]
        rows = reference_sensitivity(items, ["https://examples.invalid/a", "https://examples.invalid/n"])
        global_2023 = rows[("Global", 2023)]
        self.assertEqual((global_2023.denominator, global_2023.found, global_2023.untestable,
                          global_2023.negative_controls, global_2023.missed),
                         (2, 1, 1, 1, ["https://examples.invalid/b"]))
        self.assertEqual(global_2023.sensitivity, 0.5)
        self.assertEqual(rows[("CBC", 2024)].sensitivity, 0.0)
        self.assertIsNone(reference_sensitivity([items[2]], [])[("Global", 2023)].sensitivity)


if __name__ == "__main__":
    unittest.main()
