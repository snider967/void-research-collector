"""The background collector's lanes, run synchronously with invented adapters. No network."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_collector.adapters import AdapterError, Candidate, DiscoveryPage, RetrievedText
from research_collector.articles import add_manual_url
from research_collector.coverage import coverage_matrix
from research_collector.database import connect, initialize
from research_collector.live_collection import LiveCollector, set_live_route

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
NB = "https://www.ctvnews.ca/atlantic/new-brunswick/article/invented-a/"
OTHER = "https://www.ctvnews.ca/calgary/article/invented-b/"
BODY = "Invented text. " * 60


class Discovery:
    network, version = "public_internet", "fake-v1"

    def __init__(self, pages, log):
        self.pages, self.log = pages, log

    def discover(self, checkpoint):
        self.log.append(("discover", checkpoint))
        following = checkpoint + 1 if checkpoint + 1 < len(self.pages) else None
        return DiscoveryPage(tuple(Candidate(url) for url in self.pages[checkpoint]), following)


class Retrieval:
    network, version = "public_internet", "fake-v1"

    def __init__(self, log, error=None):
        self.log, self.error = log, error

    def retrieve(self, url):
        self.log.append(("retrieve", url))
        if self.error:
            raise self.error
        return RetrievedText(BODY, True)


class LaneTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        initialize(self.database)
        self.log = []
        self.windows = []

    def collector(self, pages=((NB, OTHER),), retrieval_error=None):
        def factory(source, key, window_start):
            self.windows.append((source, key, window_start))
            if key == "article-pages":
                return Retrieval(self.log, retrieval_error)
            return Discovery(list(pages), self.log)
        return LiveCollector(self.database, adapter_factory=factory, now=lambda: T0, today=lambda: date(2026, 12, 16),
                             idle_wait=0)

    def test_a_lane_finds_links_then_downloads_the_nb_likely_ones(self):
        for key in ("sitemap", "article-pages"):
            set_live_route(self.database, "ctv", key, True)
        collector = self.collector(pages=((NB, OTHER), ()))
        collector.run_lane("ctv")
        self.assertEqual([entry for entry in self.log if entry[0] == "retrieve"],
                         [("retrieve", "https://ctvnews.ca/atlantic/new-brunswick/article/invented-a/")])
        status = collector.status()["ctv"]
        self.assertEqual(status.state, "finished")

    def test_downloads_wait_for_the_lanes_own_discovery_to_finish(self):
        for key in ("sitemap", "article-pages"):
            set_live_route(self.database, "ctv", key, True)
        self.collector(pages=((), (), (NB,))).run_lane("ctv")  # the link turns up on the third page
        self.assertIn(("retrieve", "https://ctvnews.ca/atlantic/new-brunswick/article/invented-a/"), self.log)

    def test_finished_passes_count_towards_coverage_by_month(self):
        set_live_route(self.database, "ctv", "common-crawl-index", True)
        set_live_route(self.database, "ctv", "sitemap", True)
        self.collector().run_lane("commoncrawl")
        self.collector().run_lane("ctv")
        status = {(cell.route_key, cell.month): cell.status
                  for cell in coverage_matrix(self.database, date(2026, 12, 16)) if cell.source_slug == "ctv"}
        self.assertEqual(status["common-crawl-index", "2023-01"], "pass_complete")  # the index reaches back to 2023
        self.assertEqual(status["sitemap", "2024-12"], "pass_complete")
        self.assertEqual(status["sitemap", "2024-10"], "not_run")  # before CTV's first sitemap

    def test_routes_switched_off_are_not_run(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        collector = self.collector()
        collector.run_lane("ctv")
        self.assertFalse(any(entry[0] == "retrieve" for entry in self.log))
        collector.run_lane("global")
        self.assertEqual(collector.status()["global"].state, "off")

    def test_a_blocked_download_stops_that_route_and_says_so(self):
        for key in ("sitemap", "article-pages"):
            set_live_route(self.database, "ctv", key, True)
        collector = self.collector(retrieval_error=AdapterError("access_denied", "Refused."))
        collector.run_lane("ctv")
        status = collector.status()["ctv"]
        self.assertEqual(status.state, "stopped")
        self.assertIn("Refused", status.message)
        self.assertIn("CTV News: download article text", status.message)
        self.assertNotIn("article-pages", status.message)
        self.assertEqual(len([e for e in self.log if e[0] == "retrieve"]), 1)  # no retry around a block

    def test_a_blocked_route_stays_stopped_until_switched_off_and_on(self):
        set_live_route(self.database, "ctv", "article-pages", True, now=T0 - timedelta(hours=1))
        add_manual_url(self.database, "ctv", NB)
        collector = self.collector(retrieval_error=AdapterError("access_denied", "Refused."))
        collector.run_lane("ctv")
        collector.run_lane("ctv")  # pressing Start again does not ask the site again
        self.assertEqual(len([e for e in self.log if e[0] == "retrieve"]), 1)
        self.assertIn("Refused", collector.status()["ctv"].message)
        set_live_route(self.database, "ctv", "article-pages", False, now=T0 + timedelta(hours=1))
        set_live_route(self.database, "ctv", "article-pages", True, now=T0 + timedelta(hours=1))
        collector.run_lane("ctv")
        self.assertEqual(len([e for e in self.log if e[0] == "retrieve"]), 2)

    def test_links_void_adds_by_hand_are_downloaded_by_default(self):
        set_live_route(self.database, "ctv", "article-pages", True)
        add_manual_url(self.database, "ctv", OTHER)  # no New Brunswick hint, but Void chose it
        self.collector().run_lane("ctv")
        self.assertIn(("retrieve", "https://ctvnews.ca/calgary/article/invented-b/"), self.log)

    def test_the_next_run_starts_the_day_before_the_last_finished_day(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        self.collector().run_lane("ctv")
        self.collector().run_lane("ctv")
        starts = [window for source, key, window in self.windows if key == "sitemap"]
        self.assertEqual(starts[0], "2024-11-01")
        self.assertEqual(starts[-1], "2026-12-15")

    def test_a_stop_request_ends_the_lane_between_steps(self):
        set_live_route(self.database, "ctv", "sitemap", True)
        collector = self.collector(pages=((NB,),) * 50)
        original = collector._step

        def step_then_stop(*args):
            collector.stop()
            return original(*args)
        collector._step = step_then_stop
        collector.run_lane("ctv")
        self.assertEqual(len(self.log), 1)
        self.assertEqual(collector.status()["ctv"].state, "stopped by you")
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM collection_jobs").fetchone()[0], "paused")

    def test_stop_while_waiting_for_a_site_pauses_the_job_without_an_error(self):
        from research_collector.adapters import RunStopped
        set_live_route(self.database, "ctv", "sitemap", True)
        collector = self.collector(pages=((NB,),) * 5)

        class StoppedMidWait(Discovery):
            def discover(inner, checkpoint):
                collector.stop()  # what the fetcher raises when Stop wakes its pacing wait
                raise RunStopped()
        collector.adapter_factory = lambda source, key, window: StoppedMidWait([], self.log)
        collector.run_lane("ctv")
        self.assertEqual(collector.status()["ctv"].state, "stopped by you")
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT state, attempts, error_class FROM collection_jobs").fetchone(),
                             ("paused", 0, None))
        self.assertFalse((self.database.parent / "logs" / "errors.log").exists())

    def test_stop_before_a_download_is_sent_leaves_the_article_waiting(self):
        from research_collector.adapters import RunStopped
        set_live_route(self.database, "ctv", "sitemap", True)
        set_live_route(self.database, "ctv", "article-pages", True)
        collector = self.collector()

        class StoppedMidWait(Retrieval):
            def retrieve(inner, url):
                collector.stop()
                raise RunStopped()
        factory = collector.adapter_factory
        collector.adapter_factory = lambda s, k, w: StoppedMidWait(self.log) if k == "article-pages" else factory(s, k, w)
        collector.run_lane("ctv")
        self.assertEqual(collector.status()["ctv"].state, "stopped by you")
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT j.state, j.attempts, j.error_class FROM collection_jobs j JOIN routes r ON r.id = j.route_id "
                "WHERE r.route_key = 'article-pages'").fetchone(), ("paused", 0, None))
            states = {state for (state,) in connection.execute("SELECT retrieval_state FROM articles")}
            self.assertTrue(states and states <= {"discovered", "metadata_available"}, states)

    def test_a_full_disk_stops_the_lane_with_a_plain_message(self):
        import sqlite3
        set_live_route(self.database, "ctv", "sitemap", True)
        collector = self.collector()

        for message in ("database or disk is full", "disk I/O error"):  # macOS's ENOSPC, and a failed write
            def full(*args):
                raise sqlite3.OperationalError(message)
            collector._step = full
            collector.run_lane("ctv")
            status = collector.status()["ctv"]
            self.assertEqual(status.state, "stopped")
            self.assertIn("it may be full", status.message)
            self.assertIn("Nothing was lost", status.message)

    def test_stop_also_stops_the_fetcher(self):
        from research_collector.adapters import RunStopped
        from research_collector.fetcher import PoliteFetcher
        polite = PoliteFetcher({"www.ctvnews.ca"}, transport=lambda *a: self.fail("nothing may be sent"))
        collector = LiveCollector(self.database, fetcher=polite, idle_wait=0)
        collector.stop()
        with self.assertRaises(RunStopped):
            polite.get("https://www.ctvnews.ca/x/")

    def test_a_busy_library_makes_the_lane_wait_instead_of_stopping(self):
        import sqlite3
        set_live_route(self.database, "ctv", "sitemap", True)
        collector = self.collector(pages=((NB,),) * 3)
        original, calls = collector._step, []

        def busy_once(*args):
            calls.append(args)
            if len(calls) == 2:  # "Check all" on thousands of new articles holds the library past the 30 s timeout
                raise sqlite3.OperationalError("database is locked")
            return original(*args)
        collector._step = busy_once
        collector.run_lane("ctv")
        self.assertEqual(collector.status()["ctv"].state, "finished")
        self.assertEqual([entry for entry in self.log if entry[0] == "discover"],
                         [("discover", 0), ("discover", 1), ("discover", 2)])


if __name__ == "__main__":
    unittest.main()
