"""CBC RSS discovery: parsing, failures and the gates that keep it off. Every feed here is invented."""

from contextlib import closing
from datetime import UTC, date, datetime
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from research_collector.adapters import AdapterError
from research_collector.database import connect
from research_collector.jobs import create_job, run_step
from research_collector.permissions import find_route, record_permission
from research_collector.rss import CbcRssDiscovery, fetch_feed, parse_feed

from test_app_pages import PageTest

RSS = b"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Invented feed</title>
<item><title>Invented school story</title><link>https://www.cbc.ca/news/canada/new-brunswick/invented-1.100</link>
<pubDate>Tue, 05 Mar 2024 14:00:00 EST</pubDate></item>
<item><title>  Second   story </title><link> https://www.cbc.ca/news/invented-2.200 </link><pubDate>not a date</pubDate></item>
<item><title>No link</title></item></channel></rss>"""
ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom story</title>
<link rel="alternate" href="https://www.cbc.ca/news/invented-3.300"/><published>2026-01-02T10:00:00Z</published></entry></feed>"""


class ParseFeedTest(unittest.TestCase):
    def test_rss_and_atom(self):
        first, second = parse_feed(RSS)
        self.assertEqual((first.title, first.published), ("Invented school story", date(2024, 3, 5)))
        self.assertEqual((second.url, second.title, second.published),
                         ("https://www.cbc.ca/news/invented-2.200", "Second story", None))
        [atom] = parse_feed(ATOM)
        self.assertEqual((atom.url, atom.published), ("https://www.cbc.ca/news/invented-3.300", date(2026, 1, 2)))

    def test_document_types_and_junk_are_refused(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel></channel></rss>'
        for data, error_class in ((bomb, "invalid_data"), (b"<html>", "parser_failure"),
                                  (b"<html></html>", "parser_failure"), (b"x" * 2_000_001, "invalid_data")):
            with self.subTest(data=data[:20]), self.assertRaises(AdapterError) as caught:
                parse_feed(data)
            self.assertEqual(caught.exception.error_class, error_class)


class FetchFeedTest(unittest.TestCase):
    def test_only_cbc_https_addresses(self):
        for url in ("http://www.cbc.ca/feed", "https://example.com/feed", "https://cbc.ca.example.com/x"):
            with self.subTest(url=url), self.assertRaises(AdapterError):
                fetch_feed(url)

    def test_failures_are_classified(self):
        cases = ((HTTPError("u", 429, "", {"Retry-After": "120"}, None), "rate_limited"),
                 (HTTPError("u", 403, "", {}, None), "access_denied"),
                 (HTTPError("u", 503, "", {}, None), "server_error"),
                 (URLError("down"), "network_unavailable"), (TimeoutError(), "timeout"))
        for raised, error_class in cases:
            with self.subTest(error_class=error_class), patch("research_collector.rss.urlopen", side_effect=raised), \
                    self.assertRaises(AdapterError) as caught:
                fetch_feed("https://www.cbc.ca/webfeed/rss/rss-canada-newbrunswick")
            self.assertEqual(caught.exception.error_class, error_class)
        self.assertEqual(caught.exception.error_class, "timeout")

    def test_a_redirect_is_refused_not_followed(self):
        with patch("research_collector.rss.urlopen", side_effect=HTTPError("u", 302, "", {}, None)), \
                self.assertRaises(AdapterError) as caught:
            fetch_feed("https://www.cbc.ca/webfeed/rss/rss-canada-newbrunswick")
        self.assertEqual(caught.exception.error_class, "access_denied")

    def test_the_opener_does_not_follow_redirects(self):
        import http.server
        import threading

        from research_collector import rss

        requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        try:
            server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        except OSError:
            self.skipTest("this host does not permit localhost TCP")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(HTTPError) as caught:
            rss.urlopen(f"http://127.0.0.1:{server.server_port}/feed", timeout=5)
        self.assertEqual((caught.exception.code, requested), (302, ["/feed"]))

    def test_adapter_uses_the_injected_fetch_and_has_one_page(self):
        adapter = CbcRssDiscovery(fetch=lambda url: RSS)
        page = adapter.discover(0)
        self.assertIsNone(page.next_checkpoint)
        self.assertEqual(len(page.candidates), 2)
        self.assertEqual(page.candidates[0].published_hint, date(2024, 3, 5))
        with self.assertRaises(AdapterError):
            adapter.discover(1)


class RouteStaysOffTest(PageTest):
    def test_the_database_refuses_publisher_collection_runs(self):
        import sqlite3
        with closing(connect(self.database)) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                               "VALUES (1, 'publisher', 'cbc-rss-v1', ?)", (datetime.now(UTC).isoformat(),))

    def test_network_adapters_are_refused_even_on_a_permitted_route(self):
        calls = []
        adapter = CbcRssDiscovery(fetch=lambda url: calls.append(url) or RSS)
        with closing(connect(self.database)) as connection, connection:
            route = find_route(connection, "synthetic", "sample-pages")  # permitted, offline
            run = connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                                     "VALUES (1, 'synthetic', 'cbc-rss-v1', ?)",
                                     (datetime.now(UTC).isoformat(),)).lastrowid
            job = create_job(connection, run, route.id, "rss-network-test", datetime.now(UTC))
        result = run_step(self.database, job, adapter, datetime.now(UTC))
        self.assertEqual(result.outcome, "restricted")
        self.assertIn("not available in this build", result.job.error_detail)
        self.assertEqual(calls, [])

    def test_rss_route_may_find_and_save_links_but_never_read_articles(self):
        states = dict(self.sql("""SELECT p.operation, p.state FROM route_permissions p JOIN routes r ON r.id = p.route_id
                                  WHERE r.source_slug = 'cbc' AND r.route_key = 'rss-new-brunswick'"""))
        self.assertEqual((states["discovery"], states["metadata_retention"]), ("permitted", "permitted"))
        self.assertNotEqual(states["retrieval"], "permitted")
        self.assertNotEqual(states["text_retention"], "permitted")


class DateHintTest(PageTest):
    def test_a_stated_date_is_kept_as_a_hint_only(self):
        from research_collector.adapters import Candidate, SampleDiscovery
        pages = ((Candidate("https://examples.invalid/story/hinted", "Hinted", date(2024, 3, 5)),),)
        with closing(connect(self.database)) as connection, connection:
            route = find_route(connection, "synthetic", "sample-pages")
            run = connection.execute("INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) "
                                     "VALUES (1, 'synthetic', 'synthetic-v1', ?)",
                                     (datetime.now(UTC).isoformat(),)).lastrowid
            job = create_job(connection, run, route.id, "hint-test", datetime.now(UTC))
        self.assertEqual(run_step(self.database, job, SampleDiscovery(pages=pages), datetime.now(UTC)).outcome,
                         "complete")
        self.assertEqual(self.sql("SELECT published_date, published_date_source FROM articles WHERE headline = 'Hinted'"),
                         [("2024-03-05", "hint")])
