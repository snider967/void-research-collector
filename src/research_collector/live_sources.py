"""Adapters for the approved live routes (decision of December 15, 2026).

Discovery adapters read links and dates only: CTV's daily sitemaps, Global
News's news sitemap and Common Crawl's URL index. Every request goes through
the polite fetcher. Sitemap and index content is never stored, only the
links and the hints the job runner keeps.

What the sitemaps cover (read by hand December 16, 2026, see the ADR):
CTV's daily sitemaps have links from about late 2024; Global's news sitemap
holds only the last two days or so. Earlier years rest on Common Crawl and
hand-entered links.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
import json
import re
from typing import Callable, Protocol
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from .adapters import AdapterError, Candidate, DiscoveryPage, RetrievedText
from .saved_pages import BLOCKS, MIN_WORDS, SKIP, SavedPageError, _json_ld, read_saved_page

SITEMAP = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
NEWS = "{http://www.google.com/schemas/sitemap-news/0.9}"
MAX_XML_BYTES = 10_000_000

CTV_HOSTS = frozenset({"www.ctvnews.ca", "ctvnews.ca", "atlantic.ctvnews.ca"})
GLOBAL_HOSTS = frozenset({"globalnews.ca", "www.globalnews.ca"})
CC_HOSTS = frozenset({"index.commoncrawl.org"})
CTV_DAY_SITEMAP = "https://www.ctvnews.ca/arc/outboundfeeds/sitemap/{day}/?outputType=xml"
# Earlier days were empty or nearly empty when checked on December 16, 2026.
CTV_FIRST_DAY = date(2024, 11, 1)
GLOBAL_NEWS_SITEMAP = "https://globalnews.ca/news-sitemap.xml"
CC_INDEX = "https://index.commoncrawl.org"
CC_PAGE_SPAN = 100_000  # checkpoint = crawl number * span + page
STUDY_START, STUDY_END = date(2023, 1, 1), date(2026, 12, 31)


class Fetcher(Protocol):
    def get(self, url: str, accept: str = ...) -> bytes: ...


@dataclass(frozen=True)
class SitemapEntry:
    url: str
    title: str | None
    published: date | None


def _safe_xml(data: bytes):
    if len(data) > MAX_XML_BYTES:
        raise AdapterError("invalid_data", "The sitemap is larger than expected.")
    lowered = data[:8192].lower()
    if b"<!doctype" in lowered or b"<!entity" in data.lower():
        raise AdapterError("invalid_data", "The sitemap contains a document type, which is not accepted.")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise AdapterError("parser_failure", "The sitemap could not be read.") from error


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value.strip()[:10]) if value else None
    except ValueError:
        return None


def parse_sitemap(data: bytes) -> list[SitemapEntry]:
    """Links in a sitemap. Only a news sitemap's own publication date is kept as a date hint."""
    root = _safe_xml(data)
    entries = []
    for url in root.iter(f"{SITEMAP}url"):
        loc = (url.findtext(f"{SITEMAP}loc") or "").strip()
        if not loc:
            continue
        title = " ".join((url.findtext(f"{NEWS}news/{NEWS}title") or "").split())[:500] or None
        entries.append(SitemapEntry(loc, title, _date(url.findtext(f"{NEWS}news/{NEWS}publication_date"))))
    return entries


def _candidates(entries) -> tuple[Candidate, ...]:
    return tuple(Candidate(entry.url, entry.title, entry.published) for entry in entries)


@dataclass
class CtvSitemapDiscovery:
    """One CTV day sitemap per page. Checkpoint n is first_day + n days."""

    fetcher: Fetcher
    first_day: date = CTV_FIRST_DAY
    today: Callable[[], date] = field(default=lambda: datetime.now(UTC).date())
    version: str = "ctv-sitemap-v1"
    network: str = "public_internet"

    def discover(self, checkpoint: int) -> DiscoveryPage:
        day = self.first_day + timedelta(days=checkpoint)
        last = self.today()
        if day > last:
            return DiscoveryPage((), None)
        try:
            entries = parse_sitemap(self.fetcher.get(CTV_DAY_SITEMAP.format(day=day.isoformat()), "application/xml"))
        except AdapterError as error:
            if error.error_class != "not_found":
                raise
            entries = []
        return DiscoveryPage(_candidates(entries), checkpoint + 1 if day < last else None)


@dataclass
class GlobalNewsSitemapDiscovery:
    """Global News's news sitemap: one page of recent articles with publication dates and headlines."""

    fetcher: Fetcher
    version: str = "global-news-sitemap-v1"
    network: str = "public_internet"

    def discover(self, checkpoint: int) -> DiscoveryPage:
        if checkpoint != 0:
            raise AdapterError("invalid_data", "The news sitemap has only one page.")
        return DiscoveryPage(_candidates(parse_sitemap(self.fetcher.get(GLOBAL_NEWS_SITEMAP, "application/xml"))), None)


@dataclass
class CommonCrawlDiscovery:
    """Common Crawl's URL index for one address pattern, crawl by crawl, page by page.

    Only addresses are read. A capture date is when Common Crawl visited, not
    when the article was published, so it is never kept as a date hint.
    Archived copies (WARC) are never requested.
    """

    fetcher: Fetcher
    pattern: str  # for example "globalnews.ca/news/*"
    start: date = STUDY_START
    end: date = STUDY_END
    version: str = "common-crawl-index-v1"
    network: str = "public_internet"
    _crawls: list[str] | None = None
    _pages: dict[str, int] = field(default_factory=dict)

    def crawls(self) -> list[str]:
        if self._crawls is None:
            try:
                listing = json.loads(self.fetcher.get(f"{CC_INDEX}/collinfo.json", "application/json"))
                chosen = [crawl["id"] for crawl in listing
                          if _date(crawl.get("to")) and _date(crawl.get("from"))
                          and _date(crawl["to"]) >= self.start and _date(crawl["from"]) <= self.end]
            except (ValueError, TypeError, KeyError) as error:
                raise AdapterError("invalid_data", "Common Crawl's list of crawls could not be read.") from error
            self._crawls = sorted(chosen)  # oldest first; new crawls join at the end, so checkpoints stay valid
        return self._crawls

    def _query(self, crawl: str) -> str:
        return (f"{CC_INDEX}/{crawl}-index?url={quote(self.pattern, safe='')}&output=json"
                f"&fl={quote('url,timestamp', safe='')}&filter={quote('status:200', safe='')}"
                f"&filter={quote('mime:text/html', safe='')}")

    def page_count(self, crawl: str) -> int:
        if crawl not in self._pages:
            try:
                answer = json.loads(self.fetcher.get(self._query(crawl) + "&showNumPages=true", "application/json"))
                self._pages[crawl] = max(0, int(answer.get("pages", 0)))
            except AdapterError as error:
                if error.error_class != "not_found":
                    raise
                self._pages[crawl] = 0
            except (ValueError, TypeError, AttributeError) as error:
                raise AdapterError("invalid_data", "Common Crawl's page count could not be read.") from error
        return self._pages[crawl]

    def discover(self, checkpoint: int) -> DiscoveryPage:
        crawls = self.crawls()
        number, page = divmod(checkpoint, CC_PAGE_SPAN)
        if number >= len(crawls):
            return DiscoveryPage((), None)
        crawl = crawls[number]
        candidates: tuple[Candidate, ...] = ()
        if page < self.page_count(crawl):
            try:
                data = self.fetcher.get(f"{self._query(crawl)}&page={page}", "application/json")
            except AdapterError as error:
                if error.error_class != "not_found":
                    raise
                data = b""
            candidates = tuple(Candidate(url) for url in _index_urls(data))
        following = self._next(number, page)
        return DiscoveryPage(candidates, following)

    def _next(self, number: int, page: int) -> int | None:
        crawls = self.crawls()
        if page + 1 < self.page_count(crawls[number]):
            return number * CC_PAGE_SPAN + page + 1
        return (number + 1) * CC_PAGE_SPAN if number + 1 < len(crawls) else None


def _index_urls(data: bytes) -> list[str]:
    urls = []
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            url = json.loads(line).get("url")
        except (ValueError, AttributeError):
            continue
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            urls.append(url)
    return urls


# Article pages (CTV and Global): the text Void screens, kept privately.
MAIN_HOST = {"ctvnews.ca": "www.ctvnews.ca", "www.globalnews.ca": "globalnews.ca"}
# The element holding the article's paragraphs, where the page has no article body data.
TEXT_CONTAINERS = ("l-article__text", "b-article-body", "article-body")
# Blocks inside the text that are not the article: carousels, related stories, promotions.
NOT_TEXT_CLASSES = ("carousel", "c-posts", "related", "promo", "newsletter", "c-video", "embed", "readmore")
SITE_NAMES = re.compile(r"\s+[|\-–]\s+(Globalnews\.ca|Global News|CTV News|CTVNews\.ca)\s*$", re.I)


def fetch_address(url: str) -> str:
    """The address to request: https, on the publisher's main host (saved links drop the www)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    rebuilt = parts._replace(scheme="https", netloc=MAIN_HOST.get(host, host))
    return rebuilt.geturl()


class _ContainerText(HTMLParser):
    """Paragraphs inside the first element whose class names a known article text container."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._stack: list[tuple[str, bool]] = []
        self._inside = 0
        self._skip = 0
        self._block: list[str] | None = None
        self._done = False

    def handle_starttag(self, tag, attrs):
        if self._done or tag in ("br", "img", "meta", "link", "input", "hr", "source", "wbr"):
            return
        classes = (dict(attrs).get("class") or "").split()
        opens = not self._inside and any(marker in classes for marker in TEXT_CONTAINERS)
        skip = tag in SKIP or any(c == "ad" or c.startswith(("ad-", "ad_", "c-ad")) or any(
            marker in c.lower() for marker in NOT_TEXT_CLASSES) for c in classes)
        self._stack.append((tag, opens, skip))
        self._inside += opens
        self._skip += skip
        if self._inside and tag in BLOCKS and not self._skip:
            self._flush()
            self._block = []

    def handle_endtag(self, tag):
        if self._done or not any(open_tag == tag for open_tag, _, _ in self._stack):
            return
        while self._stack:
            open_tag, opened, skipped = self._stack.pop()
            self._skip -= skipped
            if open_tag in BLOCKS:
                self._flush()
            if opened:
                self._inside -= 1
                self._flush()
                self._done = True
            if open_tag == tag:
                break

    def handle_data(self, data):
        if self._block is not None and self._inside and not self._skip:
            self._block.append(data)

    def _flush(self):
        if self._block is not None:
            text = " ".join("".join(self._block).split())
            if text:
                self.blocks.append(text)
        self._block = None


@dataclass
class ArticlePageRetrieval:
    """Download one CTV or Global article page and read its text.

    Text comes from the page's article data (articleBody) or, failing that,
    from its article text block. Either way it is marked complete only with
    at least MIN_WORDS words; any other reading is unreadable and the article
    waits for the researcher. The page itself is never kept.
    """

    fetcher: Fetcher
    source_slug: str
    version: str = "article-pages-v1"
    network: str = "public_internet"

    def retrieve(self, url: str) -> RetrievedText:
        data = self.fetcher.get(fetch_address(url), "text/html")
        markup = data.decode("utf-8", "replace")
        try:
            page = read_saved_page("downloaded.html", data)
        except SavedPageError as error:
            raise AdapterError("parser_failure", "The page could not be read.") from error
        body = self._article_body(markup)
        if len(body.split()) < MIN_WORDS:
            reader = _ContainerText()
            try:
                reader.feed(markup)
                reader.close()
            except Exception as error:
                raise AdapterError("parser_failure", "The page could not be read.") from error
            body = "\n\n".join(reader.blocks)
        if len(body.split()) < MIN_WORDS:
            raise AdapterError("parser_failure", "No article text was found on the page.")
        headline = SITE_NAMES.sub("", page.title) if page.title else None
        return RetrievedText(body, True, headline, page.published if page.date_confirmed else None, page.byline)

    @staticmethod
    def _article_body(markup: str) -> str:
        scripts = re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", markup, re.S | re.I)
        data = _json_ld(scripts)
        if data.get("isAccessibleForFree") in (False, "False", "false"):
            raise AdapterError("not_allowed", "The publisher marks this article as not free, so it was not read.")
        body = data.get("articleBody")
        if not isinstance(body, str):
            return ""
        paragraphs = [" ".join(part.split()) for part in body.replace("\r", "").split("\n")]
        return "\n\n".join(part for part in paragraphs if part)
