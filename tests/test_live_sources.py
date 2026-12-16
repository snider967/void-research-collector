"""Live discovery and retrieval adapters, on invented sitemaps, index lines and pages. No network."""

from datetime import date
import json
import unittest

from research_collector.adapters import AdapterError
from research_collector.live_sources import (
    CommonCrawlDiscovery, CtvSitemapDiscovery, GlobalNewsSitemapDiscovery, parse_sitemap,
)

CTV_DAY = b"""<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
<url><loc>https://www.ctvnews.ca/atlantic/new-brunswick/article/invented-council-story/</loc>
<lastmod>2025-07-01T12:00:00.000Z</lastmod></url>
<url><loc>https://www.ctvnews.ca/calgary/article/invented-calgary-story/</loc><lastmod>2025-07-01T11:00:00Z</lastmod></url>
</urlset>"""
EMPTY_DAY = b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>'
GLOBAL_NEWS = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
<url><loc>https://globalnews.ca/news/1000001/invented-story/</loc><news:news>
<news:publication><news:name>Globalnews.ca</news:name><news:language>en</news:language></news:publication>
<news:publication_date>2026-12-15T10:00:00+00:00</news:publication_date>
<news:title>Invented headline about Moncton</news:title></news:news></url>
</urlset>"""


class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url, accept=None):
        self.requested.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page


def ctv_url(day):
    return f"https://www.ctvnews.ca/arc/outboundfeeds/sitemap/{day}/?outputType=xml"


class SitemapTest(unittest.TestCase):
    def test_parse_reads_links_dates_and_news_titles(self):
        entries = parse_sitemap(GLOBAL_NEWS)
        self.assertEqual([(e.url, e.title, e.published) for e in entries],
                         [("https://globalnews.ca/news/1000001/invented-story/",
                           "Invented headline about Moncton", date(2026, 12, 15))])

    def test_parse_refuses_a_document_type(self):
        with self.assertRaises(AdapterError):
            parse_sitemap(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><urlset/>')

    def test_ctv_walks_one_day_per_page_and_stops_at_today(self):
        fetcher = FakeFetcher({ctv_url("2025-07-01"): CTV_DAY, ctv_url("2025-07-02"): EMPTY_DAY})
        adapter = CtvSitemapDiscovery(fetcher, first_day=date(2025, 7, 1), today=lambda: date(2025, 7, 2))
        first = adapter.discover(0)
        self.assertEqual(first.next_checkpoint, 1)
        self.assertEqual(len(first.candidates), 2)
        candidate = first.candidates[0]
        self.assertIsNone(candidate.title_hint)  # an address is not a headline
        self.assertEqual(candidate.published_hint, None)  # a sitemap's lastmod is not a publication date
        last = adapter.discover(1)
        self.assertEqual((last.candidates, last.next_checkpoint), ((), None))

    def test_ctv_day_that_is_missing_is_an_empty_day(self):
        fetcher = FakeFetcher({ctv_url("2025-07-01"): AdapterError("not_found", "gone")})
        adapter = CtvSitemapDiscovery(fetcher, first_day=date(2025, 7, 1), today=lambda: date(2025, 7, 1))
        self.assertEqual(adapter.discover(0).candidates, ())

    def test_global_news_sitemap_is_one_page_with_publication_dates(self):
        adapter = GlobalNewsSitemapDiscovery(FakeFetcher({"https://globalnews.ca/news-sitemap.xml": GLOBAL_NEWS}))
        page = adapter.discover(0)
        self.assertIsNone(page.next_checkpoint)
        self.assertEqual(page.candidates[0].published_hint, date(2026, 12, 15))
        self.assertEqual(page.candidates[0].title_hint, "Invented headline about Moncton")


COLLINFO = json.dumps([
    {"id": "CC-MAIN-2024-10", "from": "2024-02-20T00:00:00", "to": "2024-03-05T00:00:00"},
    {"id": "CC-MAIN-2022-05", "from": "2022-01-16T00:00:00", "to": "2022-01-29T00:00:00"},
    {"id": "CC-MAIN-2023-23", "from": "2023-05-27T00:00:00", "to": "2023-06-11T00:00:00"},
]).encode()
INDEX = "https://index.commoncrawl.org"


def cc_url(crawl, page=None, pages=False):
    query = f"{INDEX}/{crawl}-index?url=globalnews.ca%2Fnews%2F%2A&output=json&fl=url%2Ctimestamp&filter=status%3A200&filter=mime%3Atext%2Fhtml"
    return query + ("&showNumPages=true" if pages else f"&page={page}")


class CommonCrawlTest(unittest.TestCase):
    def fetcher(self):
        line = lambda url: json.dumps({"url": url, "timestamp": "20230601000000"}).encode()
        return FakeFetcher({
            f"{INDEX}/collinfo.json": COLLINFO,
            cc_url("CC-MAIN-2023-23", pages=True): b'{"pages": 2, "pageSize": 1, "blocks": 2}',
            cc_url("CC-MAIN-2023-23", 0): line("https://globalnews.ca/news/1000001/a/") + b"\n"
                                         + line("https://globalnews.ca/news/1000001/a/?utm=x") + b"\n",
            cc_url("CC-MAIN-2023-23", 1): line("https://globalnews.ca/news/1000002/b/"),
            cc_url("CC-MAIN-2024-10", pages=True): b'{"pages": 1, "pageSize": 1, "blocks": 1}',
            cc_url("CC-MAIN-2024-10", 0): AdapterError("not_found", "No captures"),
        })

    def test_walks_study_period_crawls_page_by_page_in_order(self):
        fetcher = self.fetcher()
        adapter = CommonCrawlDiscovery(fetcher, "globalnews.ca/news/*", start=date(2023, 1, 1))
        first = adapter.discover(0)
        self.assertEqual([c.url for c in first.candidates],
                         ["https://globalnews.ca/news/1000001/a/", "https://globalnews.ca/news/1000001/a/?utm=x"])
        second = adapter.discover(first.next_checkpoint)
        self.assertEqual([c.url for c in second.candidates], ["https://globalnews.ca/news/1000002/b/"])
        third = adapter.discover(second.next_checkpoint)  # the next crawl, which has no captures
        self.assertEqual((third.candidates, third.next_checkpoint), ((), None))
        self.assertFalse(any("2022-05" in url for url in fetcher.requested))

    def test_candidates_never_carry_a_capture_date_as_a_publication_date(self):
        page = CommonCrawlDiscovery(self.fetcher(), "globalnews.ca/news/*", start=date(2023, 1, 1)).discover(0)
        self.assertTrue(all(c.published_hint is None for c in page.candidates))


if __name__ == "__main__":
    unittest.main()
