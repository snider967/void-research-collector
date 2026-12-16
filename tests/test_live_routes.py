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
