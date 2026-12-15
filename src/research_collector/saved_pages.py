"""Import article pages that the researcher saved from the browser.

Hand-saving the articles Void reads is the one collection route all three
publishers' terms of use clearly allow (terms of use review, November 27).
This module reads a page saved by Safari (Web Archive or Page Source), Chrome
or Firefox (HTML), and pulls out the article's link, headline, publication
date, byline and paragraphs. Nothing is fetched from the internet and the page
file itself is never stored: only the extracted text is kept, as a manual text
version, and only where the route permits keeping text.

Extraction is checked by the researcher: the preview shows how each page was
read, and text is marked complete only when the researcher confirms it.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from html.parser import HTMLParser
import json
from pathlib import Path
import plistlib
import re
import sqlite3
from zoneinfo import ZoneInfo

from .articles import MANUAL_ROUTE, ImportResult, save_manual_text, save_manual_url
from .database import connect, utc_now
from .permissions import OperationNotPermitted, find_route, require
from .research.assessment import record_publication_date
from .urls import InvalidUrl, normalize_url

MAX_FILES = 50
MAX_TOTAL_BYTES = 40_000_000
MAX_PAGE_BYTES = 15_000_000
MIN_WORDS = 40  # fewer words than this is almost certainly not the article body
EXTENSIONS = (".html", ".htm", ".webarchive")
SKIP = {"script", "style", "noscript", "template", "svg", "nav", "aside", "footer", "header", "form", "button",
        "figcaption", "iframe", "select", "textarea"}
BLOCKS = {"p", "h2", "h3", "h4", "li", "blockquote"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
SAVED_FROM = re.compile(r"<!--\s*saved from url=\(\d+\)(\S+?)\s*-->", re.I)
CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_-]+)""", re.I)


class SavedPageError(ValueError):
    """The file is not a saved web page the app can read."""


@dataclass
class SavedPage:
    filename: str
    url: str | None = None
    title: str | None = None
    published: date | None = None
    date_confirmed: bool = True  # False when the date came from a generic tag: saved as a hint
    byline: str | None = None
    text: str = ""
    problems: list[str] = field(default_factory=list)
    source_slug: str | None = None
    source_name: str | None = None
    normalized_url: str | None = None
    text_blocked: bool = False  # keeping text from this outlet is not permitted yet

    @property
    def words(self) -> int:
        return len(self.text.split())

    @property
    def ready(self) -> bool:
        return self.source_slug is not None and self.normalized_url is not None and self.words >= MIN_WORDS


class _Reader(HTMLParser):
    """Collect metadata and text blocks in one pass, inside and outside <article>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.canonical: str | None = None
        self.title = ""
        self.h1 = ""
        self.times: list[str] = []
        self.json_ld: list[str] = []
        self.blocks_in_article: list[str] = []
        self.blocks_anywhere: list[str] = []
        self._stack: list[str] = []
        self._skip = 0
        self._article = 0
        self._block: list[str] | None = None
        self._in_title = self._in_h1 = self._in_json = False
        self._json: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = {name.lower(): (value or "") for name, value in attrs}
        if tag == "meta":
            key = (attributes.get("property") or attributes.get("name") or attributes.get("itemprop") or "").lower()
            if key and "content" in attributes and key not in self.meta:
                self.meta[key] = attributes["content"]
            return
        if tag == "link" and "canonical" in attributes.get("rel", "").lower().split() and not self.canonical:
            self.canonical = attributes.get("href")
            return
        if tag == "time" and attributes.get("datetime"):
            self.times.append(attributes["datetime"])
        if tag in VOID:
            if tag == "br" and self._block is not None:
                self._block.append("\n")
            return
        if tag == "script" and attributes.get("type", "").lower() == "application/ld+json":
            self._in_json, self._json = True, []
        self._stack.append(tag)
        if tag in SKIP:
            self._skip += 1
        if tag in ("article", "main") or attributes.get("itemprop") == "articleBody":
            self._article += 1
        if tag == "title":
            self._in_title = True
        if tag == "h1":
            self._in_h1 = True
        if tag in BLOCKS and not self._skip:
            self._flush()
            self._block = []

    def handle_endtag(self, tag):
        if tag in VOID or tag not in self._stack:
            return
        while self._stack:
            open_tag = self._stack.pop()
            if open_tag in SKIP:
                self._skip -= 1
            if open_tag == "script" and self._in_json:
                self._in_json = False
                self.json_ld.append("".join(self._json))
            if open_tag in ("article", "main") and self._article:
                self._article -= 1
            if open_tag == "title":
                self._in_title = False
            if open_tag == "h1":
                self._in_h1 = False
            if open_tag in BLOCKS:
                self._flush()
            if open_tag == tag:
                break

    def handle_data(self, data):
        if self._in_json:
            self._json.append(data)
            return
        if self._in_title:
            self.title += data
        if self._in_h1:
            self.h1 += data
        if self._block is not None and not self._skip:
            self._block.append(data)

    def _flush(self) -> None:
        if self._block is None:
            return
        text = " ".join("".join(self._block).split())
        self._block = None
        if text:
            self.blocks_anywhere.append(text)
            if self._article:
                self.blocks_in_article.append(text)

    def close(self):
        super().close()
        self._flush()


def html_of(filename: str, data: bytes) -> tuple[str, str | None]:
    """Return (HTML text, URL recorded by the browser) for a saved page file."""
    name = filename.lower()
    if not name.endswith(EXTENSIONS):
        raise SavedPageError("This is not a saved web page. Save pages as Web Archive, Page Source or HTML.")
    if len(data) > MAX_PAGE_BYTES:
        raise SavedPageError("The file is larger than 15 MB. In Safari, save it as Page Source instead.")
    url = None
    if name.endswith(".webarchive"):
        # Safari writes binary property lists; XML ones are refused so no XML parser sees untrusted input.
        if not data.startswith(b"bplist00"):
            raise SavedPageError("This Web Archive could not be read. Save the page again, or as Page Source.")
        try:
            archive = plistlib.loads(data, fmt=plistlib.FMT_BINARY)
            main = archive["WebMainResource"]
            data = bytes(main["WebResourceData"])
            url = main.get("WebResourceURL")
            declared = main.get("WebResourceTextEncodingName")
        except Exception as error:  # malformed archives of any kind
            raise SavedPageError("This Web Archive could not be read. Save the page again, or as Page Source.") from error
    else:
        declared = None
    found = CHARSET.search(data[:4096])
    for encoding in (declared, found.group(1).decode("ascii") if found else None, "utf-8", "cp1252"):
        if not encoding:
            continue
        try:
            return data.decode(encoding), url
        except (LookupError, UnicodeDecodeError):
            continue
    raise SavedPageError("The page's text could not be read.")


def _parse_date(value: str | None, zone: tzinfo | None = None) -> date | None:
    """The day a stated time falls on in the study time zone. A date alone, or a
    time with no offset, is kept as the page states it."""
    if not value:
        return None
    value = value.strip()
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    else:
        if zone is not None and moment.tzinfo is not None:
            moment = moment.astimezone(zone)
        return moment.date()
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            return None
    return None


def _json_ld(items: list[str]) -> dict:
    """The first NewsArticle-like object in the page's structured data, if any."""
    found: list[dict] = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if any(isinstance(k, str) and k.endswith("Article") for k in kinds):
                found.append(node)
            walk(node.get("@graph"))

    for raw in items:
        try:
            walk(json.loads(raw))
        except (ValueError, RecursionError):
            continue
    return found[0] if found else {}


def _author(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("name") if isinstance(value.get("name"), str) else None
    if isinstance(value, list):
        names = [name for name in (_author(item) for item in value) if name]
        return ", ".join(names) if names else None
    return None


def _clean(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value[:500] or None


def read_saved_page(filename: str, data: bytes, zone: tzinfo | None = None) -> SavedPage:
    """Read one saved page. Raises SavedPageError when the file is not a readable page."""
    markup, archive_url = html_of(filename, data)
    reader = _Reader()
    try:
        reader.feed(markup)
        reader.close()
    except Exception as error:  # the standard parser is lenient; this is a last resort
        raise SavedPageError("The page could not be read.") from error
    ld = _json_ld(reader.json_ld)
    meta = reader.meta
    saved_from = SAVED_FROM.search(markup[:2048])
    page = SavedPage(filename=filename[-200:])
    page.url = next((u for u in (archive_url, reader.canonical, meta.get("og:url"),
                                 saved_from.group(1) if saved_from else None) if u), None)
    page.title = _clean(meta.get("og:title") or ld.get("headline") or reader.h1 or reader.title)
    # Article metadata gives a confirmed date; a generic "date" tag or the first <time> on the page is
    # only a hint, which the researcher confirms when screening.
    found = [(_parse_date(value, zone), confirmed) for value, confirmed in (
        (ld.get("datePublished"), True), (meta.get("article:published_time"), True), (meta.get("datepublished"), True),
        (meta.get("date"), False), (reader.times[0] if reader.times else None, False))]
    page.published, page.date_confirmed = next(((d, c) for d, c in found if d), (None, True))
    today = datetime.now(zone).date() if zone is not None else date.today()
    if page.published and page.published > today:
        page.problems.append(f"The page's date, {page.published.isoformat()}, is in the future, so it was not used.")
        page.published = None
    elif page.published and not page.date_confirmed:
        page.problems.append("The date was guessed from the page; check it when screening.")
    page.byline = _clean(_author(ld.get("author")) or meta.get("author") or meta.get("article:author"))
    blocks = reader.blocks_in_article if len(" ".join(reader.blocks_in_article).split()) >= MIN_WORDS \
        else reader.blocks_anywhere
    page.text = "\n\n".join(blocks)
    if not page.url:
        page.problems.append("The page does not say which link it came from.")
    if not page.title:
        page.problems.append("No headline was found.")
    if page.published is None and not any("in the future" in p for p in page.problems):
        page.problems.append("No publication date was found; you can add it when screening.")
    if page.words < MIN_WORDS:
        page.problems.append("Little or no article text was found. Save the page again once the whole article shows, and choose it again.")
    return page


def match_sources(connection: sqlite3.Connection, pages: list[SavedPage]) -> None:
    """Work out each page's outlet from its link, using the hosts recorded for each publisher."""
    hosts: dict[str, set[str]] = {}
    for slug, host in connection.execute(
        "SELECT host.source_slug, host.host FROM source_hosts AS host JOIN sources AS source "
        "ON source.slug = host.source_slug WHERE source.kind = 'publisher'"
    ):
        hosts.setdefault(slug, set()).add(host)
    names = dict(connection.execute("SELECT slug, display_name FROM sources"))
    for page in pages:
        if not page.url:
            continue
        for slug, allowed in hosts.items():
            try:
                page.normalized_url = normalize_url(page.url.strip(), frozenset(allowed))
            except InvalidUrl:
                continue
            page.source_slug, page.source_name = slug, names.get(slug, slug)
            route = find_route(connection, slug, MANUAL_ROUTE)
            try:
                if route is None:
                    raise LookupError
                require(connection, route, "text_retention")
            except (OperationNotPermitted, LookupError):
                page.text_blocked = True
            break
        else:
            page.problems.insert(0, "The link is not from CBC News, CTV News or Global News.")


def read_uploads(database: Path, files: list[tuple[str, bytes]]) -> tuple[list[SavedPage], list[str]]:
    """Read every chosen file. Returns (pages, problems with whole files)."""
    if not files:
        raise SavedPageError("Choose one or more saved pages first.")
    if len(files) > MAX_FILES:
        raise SavedPageError(f"Choose at most {MAX_FILES} pages at a time.")
    pages, refused = [], []
    zone = _study_zone(database)
    for filename, data in files:
        try:
            pages.append(read_saved_page(filename, data, zone))
        except SavedPageError as error:
            refused.append(f"{filename[-200:] or 'A file'}: {error}")
    with closing(connect(database)) as connection:
        match_sources(connection, pages)
    return pages, refused


def _study_zone(database: Path) -> tzinfo | None:
    with closing(connect(database)) as connection:
        name = connection.execute("SELECT timezone FROM projects WHERE id = 1").fetchone()[0]
    try:
        return ZoneInfo(name)
    except Exception:  # no time zone data: keep each date as the page states it
        return None


@dataclass(frozen=True)
class SavedPageOutcome:
    filename: str
    result: ImportResult
    text_result: ImportResult | None = None


def save_pages(database: Path, pages: list[SavedPage], complete: bool) -> list[SavedPageOutcome]:
    """Save the link and text of every ready page. The page files themselves are not kept."""
    outcomes = []
    for page in pages:
        if not page.ready:
            continue
        now = utc_now()
        # The link, text and date of one page are saved together or not at all.
        with closing(connect(database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            link = save_manual_url(connection, page.source_slug, page.normalized_url, page.title, now)
            if link.collection_id is None:
                outcomes.append(SavedPageOutcome(page.filename, link))
                continue
            text = save_manual_text(connection, link.collection_id, page.text, complete, now)
            current = connection.execute(
                "SELECT published_date FROM articles WHERE project_id = 1 AND collection_id = ?",
                (link.collection_id,)).fetchone()
            if page.published and current and current[0] is None:  # never overwrite a date the researcher set
                record_publication_date(connection, link.collection_id, page.published,
                                        "extracted" if page.date_confirmed else "hint", now)
            if page.byline:  # the first byline read is kept
                connection.execute("UPDATE articles SET byline = ? WHERE project_id = 1 AND collection_id = ? "
                                   "AND byline IS NULL", (page.byline, link.collection_id))
        outcomes.append(SavedPageOutcome(page.filename, link, text))
    return outcomes
