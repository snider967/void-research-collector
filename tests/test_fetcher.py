"""The polite fetcher: robots.txt, pacing per site, honest identity and stops. No network.

robots.txt rules here are invented, in the shape of RFC 9309 examples.
"""

import unittest

from research_collector.adapters import AdapterError
from research_collector.fetcher import PoliteFetcher, Response, Robots, USER_AGENT

ROBOTS = b"""User-agent: *
Disallow: /wp-admin/
Disallow: /rss/
Disallow: /*-1.*
Allow: /wp-admin/public/
Crawl-delay: 2

User-agent: SomeOtherBot
Disallow: /
"""


class FakeSite:
    """Serves fixed responses by URL and records every request and when it was made."""

    def __init__(self, pages, robots=ROBOTS, robots_status=200, robots_location=None):
        self.pages = pages
        self.robots = robots
        self.robots_status = robots_status
        self.robots_location = robots_location
        self.requests = []
        self.now = 1000.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def transport(self, url, headers, timeout):
        self.requests.append((self.now, url, headers))
        if url.endswith("/robots.txt") and self.robots_location and url != self.robots_location:
            return Response(self.robots_status, {"Location": self.robots_location}, b"", url)
        if url.endswith("/robots.txt"):
            if self.robots_location:
                return Response(200, {}, self.robots, url)
            return Response(self.robots_status, {}, self.robots if self.robots_status == 200 else b"", url)
        page = self.pages.get(url)
        if page is None:
            return Response(404, {}, b"", url)
        if isinstance(page, Exception):
            raise page
        return page


def ok(body, url="https://news.example/x"):
    return Response(200, {"Content-Type": "text/html"}, body, url)


def fetcher(site, **options):
    return PoliteFetcher({"news.example", "www.news.example"}, transport=site.transport, clock=site.clock,
                         sleep=site.sleep, **options)


class RobotsTest(unittest.TestCase):
    def setUp(self):
        self.robots = Robots.parse(ROBOTS, "ResearchCollector")

    def test_prefix_wildcard_and_longest_match(self):
        cases = {
            "/news/story/": True,
            "/wp-admin/settings": False,
            "/wp-admin/public/page": True,  # the longer Allow wins
            "/rss/feed": False,
            "/story-name-1.123456": False,  # wildcard pattern
            "/story-name-2.123456": True,
        }
        for path, allowed in cases.items():
            with self.subTest(path=path):
                self.assertEqual(self.robots.allowed(path), allowed)

    def test_a_group_naming_another_bot_does_not_apply(self):
        self.assertTrue(self.robots.allowed("/news/"))

    def test_a_group_naming_this_app_replaces_the_star_group(self):
        robots = Robots.parse(b"User-agent: *\nDisallow:\n\nUser-agent: researchcollector\nDisallow: /private/\n",
                              "ResearchCollector")
        self.assertFalse(robots.allowed("/private/a"))
        self.assertTrue(robots.allowed("/public/a"))

    def test_end_anchor(self):
        robots = Robots.parse(b"User-agent: *\nDisallow: /*.pdf$\n", "ResearchCollector")
        self.assertFalse(robots.allowed("/files/a.pdf"))
        self.assertTrue(robots.allowed("/files/a.pdf?x=1"))

    def test_crawl_delay_is_read(self):
        self.assertEqual(self.robots.crawl_delay, 2.0)


class FetcherTest(unittest.TestCase):
    def test_reads_robots_first_and_identifies_itself_honestly(self):
        site = FakeSite({"https://news.example/a": ok(b"A")})
        self.assertEqual(fetcher(site).get("https://news.example/a"), b"A")
        self.assertEqual([url for _, url, _ in site.requests],
                         ["https://news.example/robots.txt", "https://news.example/a"])
        for _, _, headers in site.requests:
            self.assertEqual(headers["User-Agent"], USER_AGENT)
            self.assertIn("ResearchCollector", USER_AGENT)
            self.assertNotIn("Mozilla", USER_AGENT)

    def test_waits_between_requests_to_the_same_site(self):
        site = FakeSite({f"https://news.example/{n}": ok(b"x") for n in range(3)})
        polite = fetcher(site, min_delay=5.0)
        for n in range(3):
            polite.get(f"https://news.example/{n}")
        times = [when for when, url, _ in site.requests]
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        self.assertTrue(all(gap >= 5.0 for gap in gaps), gaps)

    def test_a_longer_crawl_delay_is_honoured(self):
        site = FakeSite({"https://news.example/a": ok(b"x"), "https://news.example/b": ok(b"x")},
                        robots=b"User-agent: *\nCrawl-delay: 12\n")
        polite = fetcher(site, min_delay=5.0)
        polite.get("https://news.example/a")
        polite.get("https://news.example/b")
        self.assertGreaterEqual(site.requests[-1][0] - site.requests[-2][0], 12.0)

    def test_robots_is_read_once_per_run_and_again_for_a_new_run(self):
        site = FakeSite({"https://news.example/a": ok(b"x")})
        polite = fetcher(site)
        polite.get("https://news.example/a")
        polite.get("https://news.example/a")
        polite.start_run()
        polite.get("https://news.example/a")
        robots_reads = [url for _, url, _ in site.requests if url.endswith("robots.txt")]
        self.assertEqual(len(robots_reads), 2)

    def test_a_disallowed_address_is_never_requested(self):
        site = FakeSite({"https://news.example/rss/feed": ok(b"x")})
        with self.assertRaises(AdapterError) as caught:
            fetcher(site).get("https://news.example/rss/feed")
        self.assertEqual(caught.exception.error_class, "not_allowed")
        self.assertNotIn("https://news.example/rss/feed", [url for _, url, _ in site.requests])

    def test_a_missing_robots_file_allows_everything(self):
        site = FakeSite({"https://news.example/a": ok(b"A")}, robots_status=404)
        self.assertEqual(fetcher(site).get("https://news.example/a"), b"A")

    def test_a_refused_robots_file_stops_the_site(self):
        site = FakeSite({"https://news.example/a": ok(b"A")}, robots_status=403)
        with self.assertRaises(AdapterError) as caught:
            fetcher(site).get("https://news.example/a")
        self.assertEqual(caught.exception.error_class, "access_denied")
        self.assertEqual(len(site.requests), 1)

    def test_other_sites_and_plain_http_are_refused_without_a_request(self):
        site = FakeSite({})
        for url in ("https://elsewhere.example/a", "http://news.example/a", "ftp://news.example/a"):
            with self.subTest(url=url), self.assertRaises(AdapterError):
                fetcher(site).get(url)
        self.assertEqual(site.requests, [])

    def test_status_codes_are_classified(self):
        cases = {401: "access_denied", 403: "access_denied", 404: "not_found", 410: "not_found",
                 429: "rate_limited", 500: "server_error", 503: "server_error", 418: "invalid_data"}
        for status, error_class in cases.items():
            site = FakeSite({"https://news.example/a": Response(status, {"Retry-After": "120"}, b"", "x")})
            with self.subTest(status=status), self.assertRaises(AdapterError) as caught:
                fetcher(site).get("https://news.example/a")
            self.assertEqual(caught.exception.error_class, error_class)
            if status == 429:
                self.assertEqual(caught.exception.retry_after, 120.0)

    def test_being_asked_to_slow_down_doubles_the_wait_for_that_site(self):
        pages = {"https://news.example/a": Response(429, {}, b"", "x"), "https://news.example/b": ok(b"x"),
                 "https://news.example/c": ok(b"x")}
        site = FakeSite(pages, robots=b"User-agent: *\n")
        polite = fetcher(site, min_delay=5.0)
        with self.assertRaises(AdapterError):
            polite.get("https://news.example/a")
        polite.get("https://news.example/b")
        polite.get("https://news.example/c")
        self.assertGreaterEqual(site.requests[-1][0] - site.requests[-2][0], 10.0)

    def test_network_failures_are_classified(self):
        for error, error_class in ((TimeoutError(), "timeout"), (OSError("down"), "network_unavailable")):
            site = FakeSite({"https://news.example/a": error})
            with self.subTest(error=error), self.assertRaises(AdapterError) as caught:
                fetcher(site).get("https://news.example/a")
            self.assertEqual(caught.exception.error_class, error_class)

    def test_redirects_within_the_site_are_followed_and_checked(self):
        pages = {
            "https://news.example/old": Response(301, {"Location": "https://www.news.example/new"}, b"", "x"),
            "https://www.news.example/new": ok(b"NEW"),
        }
        site = FakeSite(pages)
        self.assertEqual(fetcher(site).get("https://news.example/old"), b"NEW")

    def test_redirects_to_another_site_or_a_disallowed_path_are_not_followed(self):
        for target, error_class in (("https://elsewhere.example/x", "access_denied"),
                                    ("https://news.example/rss/x", "not_allowed")):
            site = FakeSite({"https://news.example/old": Response(302, {"Location": target}, b"", "x")})
            with self.subTest(target=target), self.assertRaises(AdapterError) as caught:
                fetcher(site).get("https://news.example/old")
            self.assertEqual(caught.exception.error_class, error_class)
            self.assertNotIn(target, [url for _, url, _ in site.requests])

    def test_a_redirected_robots_file_is_followed_and_obeyed(self):
        site = FakeSite({"https://news.example/rss/feed": ok(b"x")}, robots_status=301,
                        robots_location="https://www.news.example/robots.txt")
        with self.assertRaises(AdapterError) as caught:
            fetcher(site).get("https://news.example/rss/feed")
        self.assertEqual(caught.exception.error_class, "not_allowed")
        self.assertNotIn("https://news.example/rss/feed", [url for _, url, _ in site.requests])

    def test_a_robots_file_redirected_off_the_route_stops_the_site_for_now(self):
        site = FakeSite({"https://news.example/a": ok(b"A")}, robots_status=302,
                        robots_location="https://elsewhere.example/robots.txt")
        with self.assertRaises(AdapterError) as caught:
            fetcher(site).get("https://news.example/a")
        self.assertEqual(caught.exception.error_class, "server_error")
        self.assertEqual([url for _, url, _ in site.requests], ["https://news.example/robots.txt"])

    def test_after_a_refusal_the_site_is_not_asked_again_this_run(self):
        pages = {"https://news.example/a": Response(403, {}, b"", "x"), "https://www.news.example/b": ok(b"B")}
        site = FakeSite(pages)
        polite = fetcher(site)
        with self.assertRaises(AdapterError):
            polite.get("https://news.example/a")
        asked = len(site.requests)
        with self.assertRaises(AdapterError) as caught:
            polite.get("https://www.news.example/b")
        self.assertEqual(caught.exception.error_class, "access_denied")
        self.assertEqual(len(site.requests), asked)

    def test_one_site_is_paced_as_one_whatever_its_host_name(self):
        pages = {"https://news.example/a": ok(b"x"), "https://www.news.example/b": ok(b"x")}
        site = FakeSite(pages, robots=b"User-agent: *\n")
        polite = fetcher(site, min_delay=5.0)
        polite.get("https://news.example/a")
        polite.get("https://www.news.example/b")
        times = [when for when, url, _ in site.requests]
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        self.assertTrue(all(gap >= 5.0 for gap in gaps), gaps)

    def test_a_route_reaches_only_its_own_hosts_even_by_redirect(self):
        pages = {"https://news.example/old": Response(301, {"Location": "https://www.news.example/new"}, b"", "x"),
                 "https://www.news.example/new": ok(b"NEW")}
        site = FakeSite(pages)
        scoped = fetcher(site).for_hosts({"news.example"})
        with self.assertRaises(AdapterError) as caught:
            scoped.get("https://news.example/old")
        self.assertEqual(caught.exception.error_class, "access_denied")
        self.assertNotIn("https://www.news.example/new", [url for _, url, _ in site.requests])
        with self.assertRaises(AdapterError):
            scoped.get("https://www.news.example/new")

    def test_robots_is_read_again_after_a_day_in_a_long_run(self):
        site = FakeSite({"https://news.example/a": ok(b"x")})
        polite = fetcher(site)
        polite.get("https://news.example/a")
        site.now += 24 * 3600 + 1
        polite.get("https://news.example/a")
        robots_reads = [url for _, url, _ in site.requests if url.endswith("robots.txt")]
        self.assertEqual(len(robots_reads), 2)

    def test_oversized_answers_are_refused(self):
        site = FakeSite({"https://news.example/a": ok(b"x" * 101)})
        with self.assertRaises(AdapterError) as caught:
            fetcher(site, max_bytes=100).get("https://news.example/a")
        self.assertEqual(caught.exception.error_class, "invalid_data")


class StopTest(unittest.TestCase):
    """Stop must not wait out the pacing: a request that has not been sent yet is never sent."""

    def test_stop_wakes_a_paced_wait_and_nothing_more_is_sent(self):
        import threading
        import time
        from research_collector.adapters import RunStopped
        site = FakeSite({"https://news.example/a": ok(b"a")})
        polite = PoliteFetcher({"news.example"}, transport=site.transport, min_delay=5.0)
        outcome = []

        def fetch():
            try:
                polite.get("https://news.example/a")  # robots.txt now, then 5 s of pacing before the page
            except RunStopped as error:
                outcome.append(error)
        worker = threading.Thread(target=fetch)
        started = time.monotonic()
        worker.start()
        time.sleep(0.3)
        polite.stop_run()
        worker.join(5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(outcome), 1)
        self.assertEqual([url for _, url, _ in site.requests], ["https://news.example/robots.txt"])

    def test_a_stopped_fetcher_sends_nothing_until_the_next_run(self):
        from research_collector.adapters import RunStopped
        site = FakeSite({"https://news.example/a": ok(b"a")})
        polite = fetcher(site)
        polite.stop_run()
        with self.assertRaises(RunStopped):
            polite.get("https://news.example/a")
        self.assertEqual(site.requests, [])
        polite.start_run()
        self.assertEqual(polite.get("https://news.example/a"), b"a")


if __name__ == "__main__":
    unittest.main()
