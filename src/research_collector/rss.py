"""CBC news feed (RSS) discovery, built but switched off.

CBC's terms of use allow its RSS feeds for private purposes, while forbidding
automated scraping of its site without written permission (terms of use
review, November 27, 2026). A feed only lists recent articles, so this route
can help find new 2026 articles but not the 2023 to 2025 back catalogue.

The route stays off on three independent gates until Void approves it:
1. its discovery and link-saving permissions stay "waiting for guidance"
   until Void's decision is recorded with its basis;
2. the job runner refuses every adapter that uses the network in this build;
3. this adapter is not registered with the Collect page.

Only links, headlines and publication dates are read from the feed. Article
text is never fetched by this route.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import socket
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

from . import __version__
from .adapters import AdapterError, Candidate, DiscoveryPage

# CBC's New Brunswick feed. Verify the address with CBC's own feed list before
# the route is switched on; it has not been requested by this project.
CBC_NB_FEED = "https://www.cbc.ca/webfeed/rss/rss-canada-newbrunswick"
FEED_HOSTS = frozenset({"www.cbc.ca", "cbc.ca"})
MAX_FEED_BYTES = 2_000_000
TIMEOUT_SECONDS = 20
USER_AGENT = f"ResearchCollector/{__version__} (private academic research; reads the RSS feed only)"
ATOM = "{http://www.w3.org/2005/Atom}"


@dataclass(frozen=True)
class FeedItem:
    url: str
    title: str | None
    published: date | None


def parse_feed(data: bytes) -> list[FeedItem]:
    """Read an RSS 2.0 or Atom feed. Feeds with a document type are refused, so no entity is ever expanded."""
    if len(data) > MAX_FEED_BYTES:
        raise AdapterError("invalid_data", "The feed is larger than expected.")
    head = data[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in data.lower():
        raise AdapterError("invalid_data", "The feed contains a document type, which is not accepted.")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise AdapterError("parser_failure", "The feed could not be read.") from error
    items: list[FeedItem] = []
    if root.tag == "rss":
        for item in root.iter("item"):
            link = (item.findtext("link") or "").strip()
            if link:
                items.append(FeedItem(link, _text(item.findtext("title")), _rfc822(item.findtext("pubDate"))))
    elif root.tag == f"{ATOM}feed":
        for entry in root.iter(f"{ATOM}entry"):
            link = next((element.get("href", "").strip() for element in entry.iter(f"{ATOM}link")
                         if element.get("rel", "alternate") == "alternate"), "")
            if link:
                published = entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated")
                items.append(FeedItem(link, _text(entry.findtext(f"{ATOM}title")), _iso(published)))
    else:
        raise AdapterError("parser_failure", "This is not an RSS or Atom feed.")
    return items


def _text(value: str | None) -> str | None:
    value = " ".join((value or "").split())
    return value[:500] or None


def _rfc822(value: str | None) -> date | None:
    try:
        return parsedate_to_datetime(value.strip()).date() if value else None
    except (TypeError, ValueError, IndexError):
        return None


def _iso(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value.strip()[:10]) if value else None
    except ValueError:
        return None


class _RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 30x then arrives as an HTTPError and nothing else is requested


urlopen = build_opener(_RefuseRedirects).open


def fetch_feed(url: str) -> bytes:
    """One polite request for one feed, with classified failures. Never follows a link to another site."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in FEED_HOSTS:
        raise AdapterError("invalid_data", "Only CBC's own feed address is accepted.")
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml"})
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = response.read(MAX_FEED_BYTES + 1)
    except HTTPError as error:
        if error.code == 429:
            retry = error.headers.get("Retry-After") if error.headers else None
            raise AdapterError("rate_limited", "CBC asked the app to slow down.",
                               float(retry) if retry and retry.isdigit() else None) from error
        if 300 <= error.code < 400:
            raise AdapterError("access_denied", "The feed moved to another address, so it was not read.") from error
        if error.code in (401, 403):
            raise AdapterError("access_denied", "CBC refused the request. The route was stopped.") from error
        if error.code >= 500:
            raise AdapterError("server_error", f"CBC's server had a problem (HTTP {error.code}).") from error
        raise AdapterError("invalid_data", f"The feed was not available (HTTP {error.code}).") from error
    except (socket.timeout, TimeoutError) as error:
        raise AdapterError("timeout", "The feed took too long to answer.") from error
    except (URLError, HTTPException, OSError) as error:
        raise AdapterError("network_unavailable", "The feed could not be reached. Check the internet connection.") from error
    if len(data) > MAX_FEED_BYTES:
        raise AdapterError("invalid_data", "The feed is larger than expected.")
    return data


@dataclass
class CbcRssDiscovery:
    """Discovery adapter for one CBC feed. A feed is a single page: checkpoint 0 only."""

    feed_url: str = CBC_NB_FEED
    fetch: Callable[[str], bytes] = fetch_feed
    version: str = "cbc-rss-v1"
    network: str = "public_internet"

    def discover(self, checkpoint: int) -> DiscoveryPage:
        if checkpoint != 0:
            raise AdapterError("invalid_data", "A feed has only one page.")
        items = parse_feed(self.fetch(self.feed_url))
        return DiscoveryPage(tuple(Candidate(item.url, item.title, item.published) for item in items), None)
