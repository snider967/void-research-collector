"""Queued retrieval job tests. All data is synthetic. No test makes a network request."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from research_collector.adapters import AdapterError, RetrievedText, SampleRetrieval
from research_collector.articles import add_manual_url, article_state
from research_collector.database import connect, initialize
from research_collector.jobs import change_state, load_job, recover_interrupted
from research_collector.permissions import find_route, record_permission
from research_collector.retrieval import create_retrieval_job, run_retrieval_step

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
URL = "https://examples.invalid/story/{}"


class Scripted:
    """Retrieval adapter that raises scripted errors per URL before succeeding."""

    network = "none"

    def __init__(self, texts, errors=None):
        self.texts = texts
        self.errors = {url: list(queue) for url, queue in (errors or {}).items()}
        self.calls = []

    def retrieve(self, url):
        self.calls.append(url)
        queue = self.errors.get(url)
        if queue:
            raise queue.pop(0)
        if url not in self.texts:
            raise AdapterError("parser_failure", "No sample text exists for this address.")
        return self.texts[url]


class RetrievalJobTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        initialize(self.database)
        self.rng = random.Random(7)

    def articles(self, *names):
        return [add_manual_url(self.database, "synthetic", URL.format(name)).collection_id for name in names]

    def job(self, key="retrieval-1", max_attempts=4):
        return create_retrieval_job(self.database, "synthetic", "sample-articles", key, T0, max_attempts=max_attempts)

    def step(self, job_id, adapter, now=T0, owner="app"):
        return run_retrieval_step(self.database, job_id, adapter, now, owner=owner, rng=self.rng)

    def drain(self, job_id, adapter, now=T0, limit=50):
        outcomes = []
        for _ in range(limit):
            result = self.step(job_id, adapter, now)
            outcomes.append(result.outcome)
            if result.job.state == "retry_wait":
                now = datetime.fromisoformat(result.job.next_attempt_at)
            elif result.job.state != "queued":
                return outcomes, result.job
        self.fail("job did not finish")

    def test_retrieves_each_article_once_in_order_then_completes(self):
        a, b, c = self.articles("a", "b", "c")
        adapter = Scripted({
            URL.format("a"): RetrievedText("Alpha body.", True),
            URL.format("b"): RetrievedText("Beta body, first half", False),
            URL.format("c"): RetrievedText("Gamma body.", True),
        })
        job_id = self.job()
        outcomes, job = self.drain(job_id, adapter)
        self.assertEqual(outcomes, ["saved", "saved", "saved", "complete"])
        self.assertEqual(job.state, "complete")
        self.assertEqual(adapter.calls, [URL.format(n) for n in "abc"])
        self.assertEqual(article_state(self.database, a)[0], "text_available")
        self.assertEqual(article_state(self.database, b)[0], "text_incomplete")
        self.assertEqual(article_state(self.database, c)[2], 1)

    def test_articles_with_text_are_skipped(self):
        a, b = self.articles("a", "b")
        adapter = Scripted({URL.format("a"): RetrievedText("Alpha.", True), URL.format("b"): RetrievedText("Beta.", True)})
        self.drain(self.job("first"), adapter)
        adapter.calls.clear()
        outcomes, job = self.drain(self.job("second"), adapter)
        self.assertEqual((outcomes, adapter.calls), (["complete"], []))

    def test_duplicate_key_and_second_active_job_are_refused(self):
        self.assertIsNotNone(self.job("k1"))
        self.assertIsNone(self.job("k1"))
        self.assertIsNone(self.job("k2"))  # one active job per route
        with self.assertRaises(LookupError):
            create_retrieval_job(self.database, "synthetic", "sample-pages", "k3", T0)

    def test_transient_failure_retries_with_backoff_then_succeeds(self):
        (a,) = self.articles("a")
        adapter = Scripted(
            {URL.format("a"): RetrievedText("Alpha.", True)},
            {URL.format("a"): [AdapterError("timeout", "Timed out"), AdapterError("server_error", "502")]},
        )
        job_id = self.job()
        first = self.step(job_id, adapter)
        self.assertEqual((first.outcome, first.job.attempts), ("retry_wait", 1))
        self.assertEqual(self.step(job_id, adapter).outcome, "not_runnable")  # not due yet
        due = datetime.fromisoformat(first.job.next_attempt_at)
        self.assertGreaterEqual(due - T0, timedelta(seconds=15))
        self.assertEqual(self.step(job_id, adapter, due).outcome, "retry_wait")
        later = datetime.fromisoformat(load_job_(self.database, job_id).next_attempt_at)
        saved = self.step(job_id, adapter, later)
        self.assertEqual((saved.outcome, saved.job.attempts), ("saved", 0))
        self.assertEqual(article_state(self.database, a)[0], "text_available")

    def test_retry_after_is_honoured(self):
        self.articles("a")
        adapter = Scripted({URL.format("a"): RetrievedText("A.", True)},
                           {URL.format("a"): [AdapterError("rate_limited", "429", retry_after=900)]})
        result = self.step(self.job(), adapter)
        self.assertGreaterEqual(datetime.fromisoformat(result.job.next_attempt_at) - T0, timedelta(seconds=900))

    def test_exhausted_transient_failure_marks_article_failed_and_moves_on(self):
        a, b = self.articles("a", "b")
        adapter = Scripted({URL.format("b"): RetrievedText("Beta.", True)},
                           {URL.format("a"): [AdapterError("timeout", "Timed out")] * 3})
        outcomes, job = self.drain(self.job(max_attempts=3), adapter)
        self.assertEqual(outcomes, ["retry_wait", "retry_wait", "article_failed", "saved", "complete"])
        state, detail, versions = article_state(self.database, a)
        self.assertEqual((state, versions), ("retrieval_failed", 0))
        self.assertIn("timeout", detail)
        self.assertEqual(article_state(self.database, b)[0], "text_available")

    def test_repeated_rate_limiting_pauses_the_job(self):
        (a,) = self.articles("a")
        adapter = Scripted({URL.format("a"): RetrievedText("A.", True)},
                           {URL.format("a"): [AdapterError("rate_limited", "429")] * 2})
        outcomes, job = self.drain(self.job(max_attempts=2), adapter)
        self.assertEqual((outcomes[-1], job.state), ("paused", "paused"))
        self.assertNotIn(article_state(self.database, a)[0], ("retrieval_failed", "retrieval_blocked"))
        self.assertTrue(change_state(self.database, job.id, "resume", T0))
        outcomes, job = self.drain(job.id, adapter)
        self.assertEqual(job.state, "complete")
        self.assertEqual(article_state(self.database, a)[0], "text_available")

    def test_unreadable_article_is_marked_and_skipped(self):
        a, b = self.articles("a", "b")
        adapter = Scripted({URL.format("a"): RetrievedText("   \n ", True), URL.format("b"): RetrievedText("B.", True)})
        outcomes, job = self.drain(self.job(), adapter)
        self.assertEqual(outcomes, ["article_failed", "saved", "complete"])
        self.assertEqual(article_state(self.database, a)[0], "retrieval_failed")

    def test_access_denied_restricts_job_without_retry(self):
        a, b = self.articles("a", "b")
        adapter = Scripted({URL.format("b"): RetrievedText("B.", True)},
                           {URL.format("a"): [AdapterError("access_denied", "403")]})
        result = self.step(self.job(), adapter)
        self.assertEqual((result.outcome, result.job.state), ("restricted", "restricted"))
        self.assertEqual(article_state(self.database, a)[0], "retrieval_blocked")
        self.assertEqual(self.step(result.job.id, adapter).outcome, "not_runnable")
        self.assertEqual(adapter.calls, [URL.format("a")])

    def test_adapter_defect_fails_the_job(self):
        self.articles("a")

        class Broken:
            network = "none"

            def retrieve(self, url):
                raise KeyError(url)

        result = self.step(self.job(), Broken())
        self.assertEqual((result.outcome, result.job.error_class), ("failed", "internal"))
        # Review 2026-12-15: no Python class name is shown, and the error log records the defect.
        self.assertNotIn("KeyError", result.job.error_detail)
        self.assertIn("error log", result.job.error_detail)
        self.assertTrue(list((self.database.parent / "logs").glob("*")))

    def test_permission_is_checked_before_every_article(self):
        self.articles("a", "b")
        adapter = Scripted({URL.format("a"): RetrievedText("A.", True), URL.format("b"): RetrievedText("B.", True)})
        job_id = self.job()
        self.assertEqual(self.step(job_id, adapter).outcome, "saved")
        with closing(connect(self.database)) as connection, connection:
            route = find_route(connection, "synthetic", "sample-articles")
            record_permission(connection, route, "retrieval", "denied", "Test denial", "test")
        result = self.step(job_id, adapter)
        self.assertEqual(result.outcome, "restricted")
        self.assertIn("retrieval permission is denied", result.job.error_detail)
        self.assertEqual(len(adapter.calls), 1)

    def test_network_adapter_is_refused(self):
        self.articles("a")
        adapter = SampleRetrieval({URL.format("a"): RetrievedText("A.", True)}, network="public_internet")
        result = self.step(self.job(), adapter)
        self.assertEqual(result.outcome, "restricted")
        self.assertEqual(adapter.calls, 0)

    def test_publisher_route_is_refused(self):
        # Publisher retrieval routes have unknown permissions in this build.
        with closing(connect(self.database)) as connection:
            route = connection.execute(
                "SELECT source_slug, route_key FROM routes WHERE kind = 'retrieval' AND source_slug != 'synthetic'"
                " LIMIT 1"
            ).fetchone()
        if route is None:
            self.skipTest("no publisher retrieval route defined")
        job_id = create_retrieval_job(self.database, *route, "publisher", T0)
        result = self.step(job_id, Scripted({}))
        self.assertEqual(result.outcome, "restricted")

    def test_pause_during_request_discards_result(self):
        (a,) = self.articles("a")
        database = self.database
        job_holder = {}

        class PausesMidway:
            network = "none"

            def retrieve(self, url):
                change_state(database, job_holder["id"], "pause", T0)
                return RetrievedText("A.", True)

        job_holder["id"] = self.job()
        result = self.step(job_holder["id"], PausesMidway())
        self.assertEqual((result.outcome, result.job.state), ("discarded", "paused"))
        self.assertEqual(article_state(self.database, a)[2], 0)

    def test_interrupted_job_resumes_after_last_finished_article(self):
        self.articles("a", "b")
        adapter = Scripted({URL.format("a"): RetrievedText("A.", True), URL.format("b"): RetrievedText("B.", True)})
        job_id = self.job()
        self.step(job_id, adapter)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE collection_jobs SET state = 'running', lease_owner = 'gone', "
                               "lease_expires_at = '2026-11-25T13:00:00+00:00' WHERE id = ?",
                               (job_id,))
        self.assertEqual(recover_interrupted(self.database, T0, all_running=True), 1)
        adapter.calls.clear()
        outcomes, job = self.drain(job_id, adapter)
        self.assertEqual((outcomes, adapter.calls), (["saved", "complete"], [URL.format("b")]))


def load_job_(database, job_id):
    with closing(connect(database)) as connection:
        return load_job(connection, job_id)


if __name__ == "__main__":
    unittest.main()
