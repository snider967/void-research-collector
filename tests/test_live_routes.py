"""Approved live routes (decision of December 15, 2026): permissions, guards and switches.

All data is synthetic. No test makes a network request.
"""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from research_collector.database import connect, initialize, iso
from research_collector.permissions import decide, find_route, record_permission

DECISION = "docs/decisions/2026-12-15-automated-retrieval-where-allowed.md"
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

APPROVED = {
    ("ctv", "sitemap"): ("discovery", "metadata_retention"),
    ("global", "news-sitemap"): ("discovery", "metadata_retention"),
    ("ctv", "article-pages"): ("retrieval", "text_retention", "metadata_retention"),
    ("global", "article-pages"): ("retrieval", "text_retention", "metadata_retention"),
    ("cbc", "rss-new-brunswick"): ("discovery", "metadata_retention"),
    ("cbc", "common-crawl-index"): ("discovery", "metadata_retention"),
    ("ctv", "common-crawl-index"): ("discovery", "metadata_retention"),
    ("global", "common-crawl-index"): ("discovery", "metadata_retention"),
}
STILL_OFF = [
    ("cbc", "article-pages"), ("cbc", "site-pages"), ("ctv", "site-pages"),
    ("global", "site-pages"), ("global", "rss-feeds"),
]


class Base(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        initialize(self.database)

    def route(self, source, key):
        with closing(connect(self.database)) as connection:
            return find_route(connection, source, key)

    def state(self, source, key, operation):
        with closing(connect(self.database)) as connection:
            return decide(connection, find_route(connection, source, key), operation)


class ApprovedRoutePermissionTest(Base):
    def test_each_approved_route_is_permitted_with_the_decision_as_evidence(self):
        for (source, key), operations in APPROVED.items():
            for operation in operations:
                with self.subTest(source=source, key=key, operation=operation):
                    decision = self.state(source, key, operation)
                    self.assertEqual(decision.state, "permitted")
                    with closing(connect(self.database)) as connection:
                        evidence = connection.execute(
                            "SELECT evidence_ref FROM route_permissions WHERE route_id = ? AND operation = ?",
                            (decision.route.id, operation)).fetchone()[0]
                    self.assertEqual(evidence, DECISION)

    def test_approved_routes_never_keep_web_pages_or_export_text(self):
        for source, key in APPROVED:
            for operation in ("html_retention", "export"):
                with self.subTest(source=source, key=key, operation=operation):
                    self.assertNotEqual(self.state(source, key, operation).state, "permitted")

    def test_routes_outside_the_decision_stay_off(self):
        for source, key in STILL_OFF:
            with closing(connect(self.database)) as connection:
                states = {row[0] for row in connection.execute(
                    "SELECT p.state FROM route_permissions p JOIN routes r ON r.id = p.route_id "
                    "WHERE r.source_slug = ? AND r.route_key = ?", (source, key))}
            with self.subTest(source=source, key=key):
                self.assertTrue(states)
                self.assertNotIn("permitted", states)

    def test_unapproved_internet_route_still_cannot_be_permitted(self):
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "cbc", "article-pages")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "not approved for automated collection"):
                with connection:
                    record_permission(connection, route, "retrieval", "permitted", "basis", "evidence")

    def test_an_approval_cannot_be_added_or_removed_by_editing_the_database(self):
        with closing(connect(self.database)) as connection:
            route = find_route(connection, "cbc", "article-pages")
            for statement, parameters in (
                ("INSERT INTO live_route_approvals (route_id, evidence_ref, approved_at) VALUES (?, 'x', 'y')",
                 (route.id,)),
                ("DELETE FROM live_route_approvals", ()),
                ("UPDATE live_route_approvals SET evidence_ref = 'x'", ()),
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError), connection:
                    connection.execute(statement, parameters)

    def test_an_approved_route_can_still_be_revoked(self):
        with closing(connect(self.database)) as connection, connection:
            route = find_route(connection, "ctv", "article-pages")
            record_permission(connection, route, "retrieval", "denied", "Void withdrew it", "test")
        self.assertEqual(self.state("ctv", "article-pages", "retrieval").state, "denied")

    def test_the_decision_is_in_the_permission_history(self):
        with closing(connect(self.database)) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM permission_events WHERE evidence_ref = ? AND state = 'permitted'",
                (DECISION,)).fetchone()[0]
        self.assertEqual(count, sum(len(operations) for operations in APPROVED.values()))

    def test_live_runs_can_be_recorded(self):
        with closing(connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                               "VALUES (1, 'live', 'ctv-sitemap-v1', ?)", (iso(T0),))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                                   "VALUES (1, 'publisher', 'x', ?)", (iso(T0),))


if __name__ == "__main__":
    unittest.main()


from research_collector.adapters import Candidate, DiscoveryPage, SampleDiscovery  # noqa: E402
from research_collector.jobs import create_job, run_step  # noqa: E402
from research_collector.live_collection import set_live_route  # noqa: E402


class FakeLiveDiscovery:
    network = "public_internet"
    version = "fake-live-v1"

    def __init__(self, candidates):
        self.candidates = candidates
        self.calls = 0

    def discover(self, checkpoint):
        self.calls += 1
        return DiscoveryPage(tuple(self.candidates), None)


class LiveJobTest(Base):
    def live_job(self, source, key, name="live-1"):
        route = self.route(source, key)
        with closing(connect(self.database)) as connection, connection:
            run = connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                                     "VALUES (1, 'live', 'fake-live-v1', ?)", (iso(T0),)).lastrowid
            return create_job(connection, run, route.id, name, T0)

    def test_an_approved_route_is_off_until_switched_on(self):
        adapter = FakeLiveDiscovery([])
        result = run_step(self.database, self.live_job("ctv", "sitemap"), adapter, T0)
        self.assertEqual(result.outcome, "restricted")
        self.assertIn("switched off", result.job.error_detail)
        self.assertEqual(adapter.calls, 0)

    def test_a_switched_on_route_saves_links_with_their_download_tier(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        adapter = FakeLiveDiscovery([
            Candidate("https://www.ctvnews.ca/atlantic/new-brunswick/article/invented-council-story/"),
            Candidate("https://www.ctvnews.ca/calgary/article/invented-calgary-story/"),
            Candidate("https://www.ctvnews.ca/atlantic/new-brunswick/video/invented-clip/"),
        ])
        result = run_step(self.database, self.live_job("ctv", "sitemap"), adapter, T0)
        self.assertEqual(result.outcome, "complete")
        with closing(connect(self.database)) as connection:
            tiers = dict(connection.execute("SELECT canonical_url, download_tier FROM articles WHERE source_slug = 'ctv'"))
        self.assertEqual(sorted(tiers.values()), [0, 1, 2])
        self.assertEqual(tiers["https://ctvnews.ca/atlantic/new-brunswick/article/invented-council-story/"], 0)

    def test_switching_off_stops_a_queued_job(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        job = self.live_job("ctv", "sitemap")
        set_live_route(self.database, "ctv", "sitemap", False)
        adapter = FakeLiveDiscovery([])
        self.assertEqual(run_step(self.database, job, adapter, T0).outcome, "restricted")
        self.assertEqual(adapter.calls, 0)

    def test_an_offline_adapter_cannot_run_on_a_live_route_or_the_reverse(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        offline = SampleDiscovery()
        self.assertEqual(run_step(self.database, self.live_job("ctv", "sitemap"), offline, T0).outcome, "restricted")
        self.assertEqual(offline.calls, 0)

    def test_only_approved_routes_have_a_switch(self):
        with self.assertRaises(LookupError):
            set_live_route(self.database, "cbc", "article-pages", True)


from datetime import date  # noqa: E402

from research_collector.adapters import AdapterError, RetrievedText  # noqa: E402
from research_collector.live_collection import set_download_scope  # noqa: E402
from research_collector.retrieval import create_retrieval_job, run_retrieval_step  # noqa: E402

BODY = "Invented article text about a school board in Moncton. " * 10


class FakeLiveRetrieval:
    network = "public_internet"
    version = "fake-live-v1"

    def __init__(self, failures=None):
        self.requested = []
        self.failures = failures or {}

    def retrieve(self, url):
        self.requested.append(url)
        if url in self.failures:
            raise self.failures[url]
        return RetrievedText(BODY, True, "Invented page headline", date(2025, 7, 1), "Invented Reporter")


class LiveRetrievalTest(Base):
    NB = "https://www.ctvnews.ca/atlantic/new-brunswick/article/invented-a/"
    OTHER = "https://www.ctvnews.ca/calgary/article/invented-b/"
    VIDEO = "https://www.ctvnews.ca/atlantic/new-brunswick/video/invented-c/"

    def setUp(self):
        super().setUp()
        set_live_route(self.database, "ctv", "sitemap", True)
        set_live_route(self.database, "ctv", "article-pages", True)
        LiveJobTest.live_job(self, "ctv", "sitemap", "discover")
        with closing(connect(self.database)) as connection:
            job = connection.execute("SELECT MAX(id) FROM collection_jobs").fetchone()[0]
        # The other link is listed first, so the order below comes from the tier, not discovery order.
        run_step(self.database, job, FakeLiveDiscovery(
            [Candidate(self.OTHER), Candidate(self.VIDEO), Candidate(self.NB)]), T0)

    def run_all(self, adapter, key="r1"):
        job = create_retrieval_job(self.database, "ctv", "article-pages", key, T0, adapter_version=adapter.version,
                                   mode="live")
        outcomes = []
        for _ in range(10):
            result = run_retrieval_step(self.database, job, adapter, T0)
            outcomes.append(result.outcome)
            if result.outcome == "complete":
                break
        return outcomes

    def test_only_nb_likely_links_are_downloaded_by_default(self):
        adapter = FakeLiveRetrieval()
        self.run_all(adapter)
        self.assertEqual(adapter.requested, ["https://ctvnews.ca/atlantic/new-brunswick/article/invented-a/"])

    def test_other_links_follow_when_asked_and_videos_never(self):
        set_download_scope(self.database, "all")
        adapter = FakeLiveRetrieval()
        self.run_all(adapter)
        self.assertEqual([url.split("/")[-2] for url in adapter.requested], ["invented-a", "invented-b"])

    def test_page_metadata_fills_what_the_article_lacks(self):
        self.run_all(FakeLiveRetrieval())
        with closing(connect(self.database)) as connection:
            row = connection.execute(
                "SELECT headline, published_date, published_date_source, byline, retrieval_state FROM articles "
                "WHERE canonical_url LIKE '%invented-a/'").fetchone()
        self.assertEqual(row, ("Invented page headline", "2025-07-01", "extracted", "Invented Reporter",
                               "text_available"))

    def test_a_missing_or_disallowed_page_is_set_aside_and_the_run_goes_on(self):
        set_download_scope(self.database, "all")
        for error_class in ("not_found", "not_allowed"):
            with self.subTest(error_class=error_class):
                failing = "https://ctvnews.ca/atlantic/new-brunswick/article/invented-a/"
                adapter = FakeLiveRetrieval({failing: AdapterError(error_class, "gone")})
                with closing(connect(self.database)) as connection, connection:
                    connection.execute("UPDATE articles SET retrieval_state = 'discovered' WHERE source_slug = 'ctv'")
                outcomes = self.run_all(adapter, key=f"r-{error_class}")
                self.assertEqual(outcomes[-1], "complete")
                self.assertEqual(len(adapter.requested), 2)
                with closing(connect(self.database)) as connection:
                    state = connection.execute("SELECT retrieval_state FROM articles WHERE canonical_url = ?",
                                               (failing,)).fetchone()[0]
                self.assertEqual(state, "retrieval_failed")
