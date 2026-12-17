"""The polite fetcher used by every live route (decision of December 15, 2026).

Conditions it enforces, from docs/decisions/2026-12-15-automated-retrieval-where-allowed.md:
- one request at a time per site, with at least ``min_delay`` seconds between
  requests, longer if the site's robots.txt sets a crawl delay, and twice as
  long for the rest of the run after the site asks to slow down;
- robots.txt read at the start of each run and obeyed; a disallowed address
  is never requested, and a refused robots.txt stops the site;
- an honest user agent, never a browser's or another crawler's;
- https only, on the route's own hosts; redirects are followed only within
  them and are checked against robots.txt like any other address;
- no cookies, logins, proxies or retries around a block: 401 and 403 stop.

A site is its registered domain, so www.ctvnews.ca and atlantic.ctvnews.ca
share one lock and one pace. robots.txt is read per host, at the start of each
run and again when a day old. After a 401 or 403 the site is not asked again
in that run. Each route sees only its own hosts (``for_hosts``).

Different sites have separate locks, so CTV, Global, CBC and Common Crawl can
run side by side while each one sees a single, slow visitor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http.client import HTTPException
import re
import socket
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .adapters import AdapterError, RunStopped

PRODUCT = "ResearchCollector"
USER_AGENT = f"{PRODUCT}/{__version__} (private academic research tool; one request at a time; obeys robots.txt)"
MIN_DELAY = 5.0
MAX_CRAWL_DELAY = 60.0
TIMEOUT_SECONDS = 20.0
MAX_BYTES = 5_000_000
MAX_REDIRECTS = 3


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict
    body: bytes
    url: str


Transport = Callable[[str, dict, float], Response]


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = build_opener(_NoRedirects)


def urllib_transport(url: str, headers: dict, timeout: float) -> Response:
    """One plain GET with no redirects, cookies or proxies. HTTP errors come back as responses."""
    try:
        with _opener.open(Request(url, headers=headers), timeout=timeout) as answer:
            return Response(answer.status, dict(answer.headers), answer.read(MAX_BYTES + 1), url)
    except HTTPError as error:
        return Response(error.code, dict(error.headers or {}), b"", url)


# robots.txt, as RFC 9309: the group naming this product, else the * group;
# the longest matching rule wins and Allow wins a tie; * and $ in paths.
@dataclass(frozen=True)
class Robots:
    rules: tuple[tuple[bool, str], ...] = ()
    crawl_delay: float | None = None
    refused: bool = False

    @classmethod
    def parse(cls, data: bytes, product: str = PRODUCT) -> Robots:
        groups: list[tuple[list[str], list[tuple[bool, str]], list[float]]] = []
        current = None
        for raw in data.decode("utf-8", "replace").splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            name, value = (part.strip() for part in line.split(":", 1))
            name = name.lower()
            if name == "user-agent":
                if current is None or current[1] or current[2]:
                    current = ([], [], [])
                    groups.append(current)
                current[0].append(value.lower())
            elif current is not None and name in ("allow", "disallow"):
                if value:
                    current[1].append((name == "allow", value))
            elif current is not None and name == "crawl-delay":
                try:
                    current[2].append(float(value))
                except ValueError:
                    pass
        token = product.lower()
        chosen = [group for group in groups if token in group[0]] or [group for group in groups if "*" in group[0]]
        rules = tuple(rule for group in chosen for rule in group[1])
        delays = [delay for group in chosen for delay in group[2]]
        return cls(rules, max(delays) if delays else None)

    def allowed(self, path: str) -> bool:
        if self.refused:
            return False
        best: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if _matches(pattern, path):
                key = (len(pattern), allow)
                if best is None or key > best:
                    best = key
        return True if best is None else best[1]


def _matches(pattern: str, path: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    expression = ".*".join(re.escape(piece) for piece in body.split("*"))
    return re.match(expression + ("$" if anchored else ""), path) is not None


ROBOTS_MAX_AGE = 24 * 3600.0  # RFC 9309: a cached robots.txt is used for at most a day
MAX_ROBOTS_REDIRECTS = 5


def site_of(host: str) -> str:
    """The site a host belongs to: www.ctvnews.ca and atlantic.ctvnews.ca are both ctvnews.ca."""
    return ".".join(host.split(".")[-2:])


@dataclass
class _Site:
    lock: threading.Lock = field(default_factory=threading.Lock)
    robots: dict = field(default_factory=dict)  # host -> (Robots, read at)
    crawl_delay: float | None = None
    last_request: float | None = None
    slowdown: float = 1.0
    blocked: str | None = None


class _Scoped:
    """The fetcher as one route sees it: only that route's hosts, sharing the sites' pacing."""

    def __init__(self, fetcher: PoliteFetcher, hosts) -> None:
        self.fetcher = fetcher
        self.hosts = frozenset(hosts) & fetcher.hosts

    def get(self, url: str, accept: str = "text/html, application/xml;q=0.9") -> bytes:
        return self.fetcher.get(url, accept, hosts=self.hosts)


class PoliteFetcher:
    def __init__(self, hosts, *, transport: Transport = urllib_transport, clock=time.monotonic, sleep=None,
                 min_delay: float = MIN_DELAY, max_bytes: int = MAX_BYTES, timeout: float = TIMEOUT_SECONDS) -> None:
        self.hosts = frozenset(hosts)
        self.transport = transport
        self.clock = clock
        self._stopped = threading.Event()
        self.sleep = sleep or self._stopped.wait  # Stop wakes a pacing wait at once
        self.min_delay = min_delay
        self.max_bytes = max_bytes
        self.timeout = timeout
        self._sites: dict[str, _Site] = {}
        self._guard = threading.Lock()

    def start_run(self) -> None:
        """A new run reads every site's robots.txt again and forgets earlier slow-downs and refusals."""
        with self._guard:
            self._sites.clear()
            self._stopped.clear()

    def stop_run(self) -> None:
        """Stop pressed: nothing more is sent this run. A request already on its way still finishes."""
        self._stopped.set()

    def for_hosts(self, hosts) -> _Scoped:
        return _Scoped(self, hosts)

    def get(self, url: str, accept: str = "text/html, application/xml;q=0.9", *, hosts=None) -> bytes:
        allowed = self.hosts if hosts is None else frozenset(hosts) & self.hosts
        for _ in range(MAX_REDIRECTS + 1):
            response = self._request(url, accept, allowed)
            if 300 <= response.status < 400:
                location = response.headers.get("Location") or response.headers.get("location")
                if not location:
                    raise AdapterError("invalid_data", "The site sent an empty redirect.")
                url = urljoin(url, location)
                continue
            return response.body
        raise AdapterError("invalid_data", "The site redirected too many times.")

    def _request(self, url: str, accept: str, allowed) -> Response:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in allowed:
            raise AdapterError("access_denied", "The address is not on this route's site, so it was not opened.")
        with self._guard:
            site = self._sites.setdefault(site_of(host), _Site())
        with site.lock:  # one request at a time per site
            if site.blocked:
                raise AdapterError("access_denied", site.blocked)
            cached = site.robots.get(host)
            if cached is None or self.clock() - cached[1] > ROBOTS_MAX_AGE:
                robots = self._read_robots(site, host)
                site.robots[host] = (robots, self.clock())
                if robots.crawl_delay:
                    site.crawl_delay = max(site.crawl_delay or 0.0, robots.crawl_delay)
            else:
                robots = cached[0]
            if robots.refused:
                site.blocked = "The site refused to share its robots.txt. The route was stopped."
                raise AdapterError("access_denied", site.blocked)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            if not robots.allowed(path):
                raise AdapterError("not_allowed", "The site's robots.txt does not allow this address, so it was not opened.")
            response = self._paced(site, url, accept)
            self._check(site, response)
        return response

    def _read_robots(self, site: _Site, host: str) -> Robots:
        url = f"https://{host}/robots.txt"
        for _ in range(MAX_ROBOTS_REDIRECTS + 1):
            response = self._paced(site, url, "text/plain")
            if 300 <= response.status < 400:
                target = urljoin(url, response.headers.get("Location") or response.headers.get("location") or "")
                parts = urlsplit(target)
                if parts.scheme != "https" or (parts.hostname or "").lower() not in self.hosts:
                    raise AdapterError("server_error", "The site's robots.txt moved somewhere the app may not read.")
                url = target
                continue
            if response.status == 200:
                return Robots.parse(response.body[: self.max_bytes])
            if response.status in (401, 403):
                return Robots(refused=True)
            if response.status >= 500 or response.status == 429:
                raise AdapterError("server_error", "The site's robots.txt could not be read just now.")
            return Robots()  # no robots.txt: no rules
        raise AdapterError("server_error", "The site's robots.txt redirected too many times.")

    def _paced(self, site: _Site, url: str, accept: str) -> Response:
        delay = self.min_delay
        if site.crawl_delay:
            delay = max(delay, min(site.crawl_delay, MAX_CRAWL_DELAY))
        delay *= site.slowdown
        if site.last_request is not None:
            wait = site.last_request + delay - self.clock()
            if wait > 0 and not self._stopped.is_set():
                self.sleep(wait)
        if self._stopped.is_set():
            raise RunStopped()
        headers = {"User-Agent": USER_AGENT, "Accept": accept, "Accept-Language": "en-CA,en;q=0.8"}
        try:
            response = self.transport(url, headers, self.timeout)
        except (socket.timeout, TimeoutError) as error:
            raise AdapterError("timeout", "The site took too long to answer.") from error
        except (URLError, HTTPException, OSError) as error:
            raise AdapterError("network_unavailable", "The site could not be reached. Check the internet connection.") from error
        finally:
            site.last_request = self.clock()
        if len(response.body) > self.max_bytes:
            raise AdapterError("invalid_data", "The page was larger than expected, so it was not kept.")
        return response

    def _check(self, site: _Site, response: Response) -> None:
        status = response.status
        if 200 <= status < 400:
            return
        if status == 429:
            site.slowdown = min(site.slowdown * 2, 8.0)
            retry = response.headers.get("Retry-After") or response.headers.get("retry-after")
            raise AdapterError("rate_limited", "The site asked the app to slow down.",
                               float(retry) if retry and retry.isdigit() else None)
        if status in (401, 403):
            site.blocked = "The site refused the request. The route was stopped; nothing was bypassed."
            raise AdapterError("access_denied", site.blocked)
        if status in (404, 410):
            raise AdapterError("not_found", "The page is no longer on the site.")
        if status >= 500:
            raise AdapterError("server_error", f"The site had a problem (HTTP {status}).")
        raise AdapterError("invalid_data", f"The page was not available (HTTP {status}).")
