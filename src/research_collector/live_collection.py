"""Live collection: per-route switches, and (below) the background collector.

Each approved live route has its own switch, off in a new install
(condition 7 of the December 15 decision). A route runs only when it is
approved in schema 11, its permissions are recorded as permitted, and its
switch is on. Switching it off stops a queued job at its next step.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import sqlite3
import threading
from typing import Callable

from .database import ACTIVE_JOB_STATES, LIVE_ROUTE_APPROVALS, connect, iso
from .errorlog import log_error


def switch_key(source_slug: str, route_key: str) -> str:
    return f"live:{source_slug}:{route_key}"


def set_live_route(database: Path, source_slug: str, route_key: str, on: bool, now: datetime | None = None) -> None:
    if (source_slug, route_key) not in LIVE_ROUTE_APPROVALS:
        raise LookupError("only approved live routes have a switch")
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (switch_key(source_slug, route_key), "on" if on else "off", iso(now or datetime.now(UTC))),
        )


def live_route_on(connection: sqlite3.Connection, source_slug: str, route_key: str) -> bool:
    if (source_slug, route_key) not in LIVE_ROUTE_APPROVALS:
        return False
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (switch_key(source_slug, route_key),)).fetchone()
    return row is not None and row[0] == "on"


DOWNLOAD_SCOPES = ("nb_likely", "all")
SCOPE_KEY = "live:download_scope"


def set_download_scope(database: Path, scope: str, now: datetime | None = None) -> None:
    """nb_likely: download New Brunswick likely links only (the default). all: other articles too. Never videos."""
    if scope not in DOWNLOAD_SCOPES:
        raise ValueError("unknown download scope")
    with closing(connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (SCOPE_KEY, scope, iso(now or datetime.now(UTC))),
        )


def download_tiers(connection: sqlite3.Connection) -> tuple[int, ...]:
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (SCOPE_KEY,)).fetchone()
    return (0, 1) if row and row[0] == "all" else (0,)


# The background collector. It runs only while the app is open and only when
# Void presses Start; closing the app or pressing Stop ends it between steps.
# Each lane is one site (or Common Crawl's index) and runs in its own thread,
# so sites are collected side by side while each sees one slow visitor; the
# polite fetcher enforces the pacing per site.

LANES = {
    "ctv": (("ctv", "sitemap"), ("ctv", "article-pages")),
    "global": (("global", "news-sitemap"), ("global", "article-pages")),
    "commoncrawl": (("global", "common-crawl-index"), ("ctv", "common-crawl-index"), ("cbc", "common-crawl-index")),
    "cbc": (("cbc", "rss-new-brunswick"),),
}
LANE_NAMES = {"ctv": "CTV News", "global": "Global News", "commoncrawl": "Common Crawl index", "cbc": "CBC feed"}
CC_PATTERNS = {"global": "globalnews.ca/news/*", "ctv": "*.ctvnews.ca", "cbc": "www.cbc.ca/news/canada/new-brunswick/*"}
CC_RERUN_DAYS = 30
MAX_JOB_PAGES = 10_000_000
BLOCKED = object()  # _job_for: the route's last job was refused by the site


@dataclass
class LaneStatus:
    state: str = "idle"  # idle, off, running, waiting, finished, stopped, stopped by you
    message: str = ""
    steps: int = 0


def default_adapter_factory(fetcher):
    from .live_sources import (
        CTV_FIRST_DAY, ArticlePageRetrieval, CommonCrawlDiscovery, CtvSitemapDiscovery, GlobalNewsSitemapDiscovery,
    )
    from .rss import CbcRssDiscovery

    from .live_sources import CC_HOSTS, CTV_HOSTS, GLOBAL_HOSTS
    from .rss import FEED_HOSTS

    publisher = {"ctv": fetcher.for_hosts(CTV_HOSTS), "global": fetcher.for_hosts(GLOBAL_HOSTS)}
    index, feed = fetcher.for_hosts(CC_HOSTS), fetcher.for_hosts(FEED_HOSTS)

    def factory(source: str, key: str, window_start: str | None):
        # Each route reaches only its own hosts, even by redirect: a CTV page
        # that redirects to cbc.ca is refused, as CBC articles stay off.
        if key == "sitemap":
            return CtvSitemapDiscovery(publisher["ctv"],
                                       date.fromisoformat(window_start) if window_start else CTV_FIRST_DAY)
        if key == "news-sitemap":
            return GlobalNewsSitemapDiscovery(publisher["global"])
        if key == "article-pages":
            return ArticlePageRetrieval(publisher[source], source)
        if key == "common-crawl-index":
            return CommonCrawlDiscovery(index, CC_PATTERNS[source])
        if key == "rss-new-brunswick":
            return CbcRssDiscovery(fetch=lambda url: feed.get(url, "application/rss+xml, application/xml"))
        raise LookupError(f"no live adapter for {source}/{key}")
    return factory


def live_hosts() -> frozenset[str]:
    from .live_sources import CC_HOSTS, CTV_HOSTS, GLOBAL_HOSTS
    from .rss import FEED_HOSTS
    return CTV_HOSTS | GLOBAL_HOSTS | CC_HOSTS | FEED_HOSTS


class LiveCollector:
    def __init__(self, database: Path, *, adapter_factory: Callable | None = None, fetcher=None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 today: Callable[[], date] = lambda: datetime.now(UTC).date(), idle_wait: float = 5.0) -> None:
        self.database = database
        if adapter_factory is None:
            from .fetcher import PoliteFetcher
            self.fetcher = fetcher or PoliteFetcher(live_hosts())
            adapter_factory = default_adapter_factory(self.fetcher)
        else:
            self.fetcher = fetcher
        self.adapter_factory = adapter_factory
        self.now, self.today, self.idle_wait = now, today, idle_wait
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._status = {lane: LaneStatus() for lane in LANES}
        self._lock = threading.Lock()
        self._discovery_done: set[tuple[str, str]] = set()
        self._adapters: dict = {}

    # Control, from the Collect page.
    def running(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def start(self) -> bool:
        if self.running():
            return False
        self._stop.clear()
        self._discovery_done.clear()
        self._adapters.clear()
        if self.fetcher is not None and hasattr(self.fetcher, "start_run"):
            self.fetcher.start_run()  # robots.txt is read again for this run
        from .jobs import recover_interrupted
        recover_interrupted(self.database, self.now())
        self._threads = [threading.Thread(target=self.run_lane, args=(lane,), name=f"collect-{lane}", daemon=True)
                         for lane in LANES]
        for thread in self._threads:
            thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self.fetcher is not None and hasattr(self.fetcher, "stop_run"):
            self.fetcher.stop_run()  # wakes a lane waiting out a site's pace; nothing more is sent

    def status(self) -> dict[str, LaneStatus]:
        with self._lock:
            return {lane: LaneStatus(s.state, s.message, s.steps) for lane, s in self._status.items()}

    def _set(self, lane: str, state: str, message: str = "", step: bool = False) -> None:
        with self._lock:
            status = self._status[lane]
            status.state, status.message = state, message
            status.steps += step

    # One lane.
    def run_lane(self, lane: str) -> None:
        try:
            self._run_lane(lane)
        except Exception as error:  # a defect must not stop the other lanes or the app
            log_error(self.database, error)
            if isinstance(error, sqlite3.OperationalError) and ("full" in str(error) or "disk I/O" in str(error)):
                self._set(lane, "stopped", "The disk could not be written to; it may be full. Nothing was lost. "
                                           "Free some space, then press Start to carry on.")
                return
            self._set(lane, "stopped", "An unexpected problem stopped this site. Nothing was lost; "
                                       "the details are in the error log.")

    def _run_lane(self, lane: str) -> None:
        with closing(connect(self.database)) as connection:
            routes = [route for route in LANES[lane] if live_route_on(connection, *route)]
        if not routes:
            self._set(lane, "off", "Switched off.")
            return
        finished: dict[tuple[str, str], str] = {}
        self._set(lane, "running")
        while not self._stop.is_set():
            progressed = False
            for route in routes:
                if route in finished or self._stop.is_set():
                    continue
                try:
                    job_id = self._job_for(route)
                    if job_id not in (None, BLOCKED):
                        outcome, detail = self._step(route, job_id)
                except sqlite3.OperationalError as error:
                    if "locked" not in str(error):
                        raise
                    # Another task (Check all, a backup) holds the library past the 30 s
                    # timeout. Nothing was saved from this step; try again shortly.
                    self._set(lane, "waiting", "Waiting for another task in the app to finish.")
                    self._stop.wait(self.idle_wait)
                    progressed = True
                    continue
                if job_id is BLOCKED:
                    finished[route] = self._refusal(route)
                    self._discovery_finished(route)
                    continue
                if job_id is None:
                    if route[1] != "article-pages" or self._sources_discovery_done(route[0]):
                        finished[route] = ""
                        self._discovery_finished(route)
                    continue
                progressed = progressed or outcome not in ("not_runnable", "retry_wait")
                if outcome in ("complete",):
                    if route[1] != "article-pages":
                        finished[route] = ""
                        self._discovery_finished(route)
                elif outcome in ("restricted", "failed", "paused"):
                    finished[route] = detail or outcome
                    self._discovery_finished(route)
                if outcome not in ("not_runnable", "discarded"):
                    self._set(lane, "running", step=True)
            if all(route in finished for route in routes):
                break
            if not progressed:
                self._set(lane, "waiting", "Waiting before trying again.")
                self._stop.wait(self.idle_wait)
        if self._stop.is_set() and not all(route in finished for route in routes):
            self._pause_active(routes)
            self._set(lane, "stopped by you", "Stopped. Press Start to carry on where it left off.")
            return
        problems = [f"{ROUTE_LABELS[route]}: {message}" for route, message in finished.items() if message]
        self._set(lane, "stopped" if problems else "finished", "; ".join(problems) or "Done for now.")

    def _refusal(self, route) -> str:
        from .permissions import find_route
        with closing(connect(self.database)) as connection:
            detail = connection.execute(
                "SELECT error_detail FROM collection_jobs WHERE route_id = ? ORDER BY id DESC LIMIT 1",
                (find_route(connection, *route).id,)).fetchone()[0]
        return (detail or "The site refused access.") + " Switch the route off and on to try again."

    def _sources_discovery_done(self, source: str) -> bool:
        with closing(connect(self.database)) as connection:
            discovering = [(s, k) for lane in LANES.values() for s, k in lane
                           if s == source and k != "article-pages" and live_route_on(connection, s, k)]
        done = [route in self._discovery_done for route in discovering]
        lane = self._lane_of((source, "article-pages"))
        own_lane = [route in self._discovery_done for route in discovering if self._lane_of(route) == lane]
        # The lane's own discovery must finish first; another lane's (Common
        # Crawl) only while that lane is still running.
        return all(own_lane) and (all(done) or not self.running_other_lanes())

    @staticmethod
    def _lane_of(route) -> str:
        return next(lane for lane, routes in LANES.items() if route in routes)

    def running_other_lanes(self) -> bool:
        current = threading.current_thread()
        return any(thread.is_alive() and thread is not current for thread in self._threads)

    def _discovery_finished(self, route) -> None:
        with self._lock:
            self._discovery_done.add(route)

    def _step(self, route, job_id: int):
        from .jobs import load_job, run_step
        with closing(connect(self.database)) as connection:
            job = load_job(connection, job_id)
            window = connection.execute("SELECT window_start FROM collection_jobs WHERE id = ?", (job_id,)).fetchone()[0]
        # One adapter per route and window for the whole run, so what it learns
        # (Common Crawl's crawl list and page counts) is not fetched again.
        cache_key = (route, window)
        adapter = self._adapters.get(cache_key)
        if adapter is None:
            adapter = self._adapters[cache_key] = self.adapter_factory(route[0], route[1], window)
        now = self.now()
        if route[1] == "article-pages":
            from .retrieval import run_retrieval_step
            result = run_retrieval_step(self.database, job.id, adapter, now)
        else:
            result = run_step(self.database, job.id, adapter, now)
        detail = result.job.error_detail if result.job else ""
        return result.outcome, detail

    def _job_for(self, route) -> int | None:
        """The route's active job, or a new one when there is work to do; None when there is none."""
        from .jobs import create_job
        from .permissions import find_route
        source, key = route
        now = self.now()
        with closing(connect(self.database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            found = find_route(connection, source, key)
            latest = connection.execute(
                "SELECT id, state, window_end, updated_at FROM collection_jobs WHERE route_id = ? "
                "ORDER BY id DESC LIMIT 1", (found.id,)).fetchone()
            if latest and latest[1] == "restricted":
                switched_on = connection.execute("SELECT updated_at FROM settings WHERE key = ?",
                                                 (switch_key(source, key),)).fetchone()[0]
                if latest[3] >= switched_on:
                    return BLOCKED  # a refusal stands until Void switches the route off and on again
                if key == "article-pages":  # switched on again: the refused articles may be tried once more
                    from .articles import set_state
                    for (article_id,) in connection.execute(
                            "SELECT id FROM articles WHERE project_id = 1 AND source_slug = ? "
                            "AND retrieval_state = 'retrieval_blocked'", (source,)).fetchall():
                        set_state(connection, article_id, found, "retrieval_pending",
                                  "Void switched the route on again.", iso(now))
            if latest and latest[1] in ACTIVE_JOB_STATES:
                if latest[1] == "paused":
                    connection.execute("UPDATE collection_jobs SET state = 'queued', updated_at = ? WHERE id = ?",
                                       (iso(now), latest[0]))
                return latest[0]
            window = None
            if key == "article-pages":
                tiers = download_tiers(connection)
                pending = connection.execute(
                    f"""SELECT COUNT(*) FROM articles WHERE project_id = 1 AND source_slug = ?
                        AND canonical_url IS NOT NULL AND download_tier IN ({", ".join("?" for _ in tiers)})
                        AND retrieval_state IN ('discovered', 'metadata_available', 'retrieval_pending')""",
                    (source, *tiers)).fetchone()[0]
                if not pending:
                    return None
            elif key == "sitemap":
                from .live_sources import CTV_FIRST_DAY
                done = connection.execute(
                    "SELECT MAX(window_end) FROM collection_jobs WHERE route_id = ? AND state = 'complete'",
                    (found.id,)).fetchone()[0]
                start = max(CTV_FIRST_DAY, date.fromisoformat(done) - timedelta(days=1)) if done else CTV_FIRST_DAY
                window = (start.isoformat(), self.today().isoformat())
            elif key == "common-crawl-index":
                recent = connection.execute(
                    "SELECT MAX(updated_at) FROM collection_jobs WHERE route_id = ? AND state = 'complete'",
                    (found.id,)).fetchone()[0]
                if recent and datetime.fromisoformat(recent) > now - timedelta(days=CC_RERUN_DAYS):
                    return None
                from .live_sources import STUDY_START
                # A pass searches the index's captures from the study start on, so it
                # counts towards every study month on the Sources page.
                window = (STUDY_START.isoformat(), self.today().isoformat())
            run_id = connection.execute(
                "INSERT INTO collection_runs (project_id, mode, adapter_version, created_at) VALUES (1, 'live', ?, ?)",
                (f"{source}-{key}", iso(now))).lastrowid
            return create_job(connection, run_id, found.id, f"live:{source}:{key}:{run_id}", now, window,
                              max_pages=MAX_JOB_PAGES)

    def _pause_active(self, routes) -> None:
        from .jobs import change_state
        from .permissions import find_route
        with closing(connect(self.database)) as connection:
            for source, key in routes:
                found = find_route(connection, source, key)
                row = connection.execute(
                    "SELECT id FROM collection_jobs WHERE route_id = ? AND state IN ('queued', 'retry_wait') "
                    "ORDER BY id DESC LIMIT 1", (found.id,)).fetchone()
                if row:
                    change_state(self.database, row[0], "pause", self.now())


ROUTE_LABELS = {
    ("ctv", "sitemap"): "CTV News: find links in CTV's daily sitemaps (from November 2024; few links before mid-2025)",
    ("ctv", "article-pages"): "CTV News: download article text",
    ("global", "news-sitemap"): "Global News: find links in the news sitemap (the last two days or so)",
    ("global", "article-pages"): "Global News: download article text",
    ("global", "common-crawl-index"): "Global News: find links in Common Crawl's index (2023 onward)",
    ("ctv", "common-crawl-index"): "CTV News: find links in Common Crawl's index (2023 onward)",
    ("cbc", "common-crawl-index"): "CBC News: find New Brunswick links in Common Crawl's index (links only)",
    ("cbc", "rss-new-brunswick"): "CBC News: find links in CBC's New Brunswick feed (links only)",
}


def route_switches(database: Path) -> list[tuple[str, str, str, bool]]:
    """(source, route key, label, on) for every approved live route, in lane order."""
    with closing(connect(database)) as connection:
        return [(source, key, ROUTE_LABELS[(source, key)], live_route_on(connection, source, key))
                for lane in LANES.values() for source, key in lane]


def download_scope(database: Path) -> str:
    with closing(connect(database)) as connection:
        return "all" if download_tiers(connection) == (0, 1) else "nb_likely"


def download_counts(database: Path) -> dict[str, dict[str, int]]:
    """Per outlet: links by download tier and whether their text is saved. Nothing is left out."""
    counts: dict[str, dict[str, int]] = {}
    with closing(connect(database)) as connection:
        for source, tier, state, count in connection.execute(
            """SELECT source_slug, download_tier, retrieval_state, COUNT(*) FROM articles
               WHERE project_id = 1 AND origin != 'foundation_demo' AND source_slug IN ('cbc', 'ctv', 'global')
               GROUP BY 1, 2, 3"""):
            bucket = counts.setdefault(source, {})
            done = state in ("text_available", "text_incomplete", "manual_resolution")
            key = ("not_article" if tier == 2 else ("nb" if tier == 0 else "other") + ("_done" if done else
                   "_failed" if state in ("retrieval_failed", "retrieval_blocked") else "_waiting"))
            bucket[key] = bucket.get(key, 0) + count
    return counts
