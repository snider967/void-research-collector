"""Local-only browser surface for the development app."""

from hmac import compare_digest
from html import escape
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from secrets import token_urlsafe
from socketserver import TCPServer
import sqlite3
from threading import Thread
from urllib.parse import parse_qs, quote, urlsplit
import re
import shutil
import subprocess
import sys

from contextlib import closing
from datetime import UTC, date, datetime

from .adapters import sample_retrieval
from .articles import add_manual_url
from .collection import (
    change_rehearsal_state,
    current_detail,
    process_page,
    start_rehearsal,
)
from .coverage import LIMITATION, STATUS_LABELS, coverage_matrix, route_status_counts
from .coverage import reference_sensitivity
from .database import OPERATIONS, connect, read_foundation
from .errorlog import log_error
from .jobs import ACTIONS as JOB_ACTIONS, change_state, load_job, recover_interrupted
from .link_import import (
    LinkFileError, parse_link_csv, parse_pasted_links, preview_links, save_links, source_lookup,
)
from .permissions import decide, permission_summary, route_by_id
from .reference import (
    ReferenceFileError, discovered_urls, parse_reference_csv, publisher_outlets, template_csv,
)
from .retrieval import (
    article_state_counts, create_retrieval_job, latest_job_id, retrieval_routes, run_retrieval_step,
)
from .screens import (
    LinkPreview, ReferenceCheck, RetrievalRoute, bulk_links_panel, reference_panel, retrieval_panel,
)
from . import app_screens
from .backup import (
    BackupError, backups_dir, latest_backup, create_backup, delete_backup, find_backup, list_backups, read_backup, restore_backup,
)
from .diagnostics import diagnostics_text
from .finalize import (FinalizeError, corpus_export, create_snapshot, final_checks, snapshot, snapshot_docx,
                       snapshot_log_csv, snapshot_log_xlsx, snapshots)
from .appearance import CHOICES as APPEARANCE_CHOICES, DEFAULTS as APPEARANCE_DEFAULTS, duplicate_highlights
from .layout import error_page, page as app_page
from .library import PER_PAGE, Filters, compare, options as library_options, search, versions
from .reports import current_docx, current_totals, local_today, log_csv, log_xlsx, period
from .research.duplicates import decide_candidate, remove_from_group, review as duplicate_review, set_representative
from .schedule import run_pass, set_setting, settings as app_settings, status as schedule_status, passes
from .research.assessment import assess_all, assess_article, set_publication_date
from .research.duplicates import detect_duplicates
from .research.screening import record_decision, save_note, undo as undo_decision
from .research.workspace import QUEUES, article_view, queue_order, queue_rows
from .screening_screens import UNTITLED, article_href, article_page_body, queue_page_body
from .saved_pages import (MAX_FILES as SAVED_PAGE_MAX_FILES, MAX_TOTAL_BYTES as SAVED_PAGE_MAX_BYTES, SavedPageError,
                          read_uploads as read_saved_uploads, save_pages as save_saved_pages)
from .database import LIVE_ROUTE_APPROVALS
from .live_collection import (
    DOWNLOAD_SCOPES, LANE_NAMES, ROUTE_LABELS, LiveCollector, download_counts, download_scope, route_switches,
    set_download_scope, set_live_route,
)
from .screens import PagePreview, live_panel, saved_pages_panel
from .uploads import UploadError, UploadedFile, boundary_of, parse_form_data

MAX_UPLOAD_BYTES = 5_100_000
FORM_POSTS = (
    "/quit", "/collection/demo", "/articles/manual-url", "/links/confirm", "/reference/clear", "/retrieval",
    "/screening/check", "/screening/decision", "/screening/undo", "/screening/note", "/screening/date",
    "/backups/create", "/backups/restore", "/backups/delete", "/backups/reveal",
    "/settings/schedule", "/settings/backup", "/settings/onboarding", "/settings/run-pass",
    "/pages/confirm", "/settings/appearance", "/settings/appearance/reset",
    "/duplicates/pair", "/duplicates/representative", "/duplicates/remove", "/snapshots/create", "/live",
)
ARTICLE_PATH = re.compile(r"/screen/([A-Z]{2,5}-[0-9]{6})")
COMPARE_PATH = re.compile(r"/screen/([A-Z]{2,5}-[0-9]{6})/compare")
BACKUP_FILE = re.compile(r"/backups/file/([^/]+)")
SNAPSHOT_FILE = re.compile(r"/snapshots/([1-9][0-9]{0,8})/(outlet-table\.docx|corpus\.zip|research-log\.xlsx|research-log\.csv)")
REPORT_FILES = {
    "/reports/research-log.csv": ("text/csv; charset=utf-8", "research-log-preliminary.csv"),
    "/reports/research-log.xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   "research-log-preliminary.xlsx"),
    "/reports/outlet-table.docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                   "outlet-table-preliminary.docx"),
}
# Each page and the query fields it accepts. Anything else is "not found".
PAGE_QUERIES = {
    "/": set(), "/collect": set(), "/reference": set(), "/sources": set(), "/backups": set(), "/settings": set(),
    "/help": {"q"}, "/help/diagnostics": set(), "/duplicates": set(), "/reports": set(), "/screen": {"queue"},
    "/library": {"q", "outlet", "year", "state", "term", "page"}, "/backups/restore": {"name"},
    "/backups/delete": {"name"},
}
UPLOAD_POSTS = ("/links/preview", "/reference/check", "/pages/preview")
# Offline adapters by (source, route). Publisher routes have none in this build.
RETRIEVAL_ADAPTERS = {("synthetic", "sample-articles"): sample_retrieval}

OPERATION_LABELS = {
    "discovery": "finding links", "retrieval": "downloading", "metadata_retention": "saving links",
    "text_retention": "keeping text", "html_retention": "keeping web pages", "export": "export",
    "backup": "backup",
}
PERMISSION_LABELS = {"permitted": "Permitted", "unknown": "Waiting for guidance", "denied": "Not permitted"}


def reveal_folder(folder: Path) -> None:
    """Open a folder the app owns in Finder. The path is never taken from a request."""
    command = ["open", str(folder)] if sys.platform == "darwin" else ["xdg-open", str(folder)]
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def same_token(value: str, token: str) -> bool:
    return value.isascii() and compare_digest(value, token)


def months_progress(months: dict[str, int]) -> str:
    """Study months searched by one route, by status: "Not run: 1 month; Pass complete: 47 months"."""
    return "; ".join(f"{STATUS_LABELS[status]}: {count} month{'' if count == 1 else 's'}"
                     for status, count in sorted(months.items()))


class FoundationServer(HTTPServer):
    def __init__(self, database: Path) -> None:
        self.database = database
        self.startup_key = token_urlsafe(32)
        self.session_key = token_urlsafe(32)
        self.cookie_name = "rc_" + token_urlsafe(12)
        self.csrf_key = token_urlsafe(32)
        self.notice: str | None = None
        self._collector = None
        super().__init__(("127.0.0.1", 0), FoundationHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def server_bind(self) -> None:
        # The service binds to a numeric loopback address, so startup needs no hostname lookup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def collector(self):
        """The live collector, made on first use. It runs only while the app is open."""
        if self._collector is None:
            self._collector = LiveCollector(self.database)
        return self._collector

    @collector.setter
    def collector(self, value) -> None:
        self._collector = value

    def stop_collecting(self) -> None:
        if self._collector is not None:
            self._collector.stop()

    @property
    def launch_url(self) -> str:
        return f"{self.origin}/open?key={self.startup_key}"

    def get_request(self):
        socket, address = super().get_request()
        socket.settimeout(3)
        return socket, address


class FoundationHandler(BaseHTTPRequestHandler):
    server: FoundationServer

    def log_message(self, format, *args) -> None:
        # Request URLs can contain a local startup credential.
        return

    def respond(
        self, status: HTTPStatus, body: str | bytes = "", content_type: str = "text/html; charset=utf-8",
        **headers: str,
    ) -> None:
        if status >= 400 and content_type.startswith("text/html") and isinstance(body, str):
            signed_in = self.allowed_host() and self.authenticated()
            body = error_page(int(status), body, self.server.csrf_key if signed_in else None,
                              self.appearance() if signed_in else None)
        self.responded = True
        payload = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        # "no-referrer" makes Chromium and Firefox send "Origin: null" on form
        # posts, which the origin check rightly refuses. "same-origin" keeps
        # referrers off other sites while preserving the real Origin header.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def allowed_host(self) -> bool:
        return self.headers.get_all("Host") == [self.server.host]

    def authenticated(self) -> bool:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        session = cookie.get(self.server.cookie_name)
        return session is not None and same_token(session.value, self.server.session_key)

    def do_GET(self) -> None:
        self.guarded(self.handle_get)

    def do_POST(self) -> None:
        self.guarded(self.handle_post)

    def guarded(self, handler) -> None:
        """Run one request. An unexpected failure gives a plain-language page and a content-free log line."""
        self.responded = False
        try:
            handler()
        except Exception as error:
            log_error(self.server.database, error)
            if not self.responded:
                self.respond(HTTPStatus.INTERNAL_SERVER_ERROR)

    def handle_get(self) -> None:
        if not self.allowed_host() or not self.path.startswith("/") or self.path.startswith("//"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            path = urlsplit(self.path)
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if path.path == "/open":
            if same_token(path.query, f"key={self.server.startup_key}"):
                self.respond(
                    HTTPStatus.SEE_OTHER,
                    **{
                        "Location": "/",
                        "Set-Cookie": (
                            f"{self.server.cookie_name}={self.server.session_key}; "
                            "Path=/; HttpOnly; SameSite=Strict"
                        ),
                    },
                )
            else:
                self.respond(HTTPStatus.FORBIDDEN)
            return
        if not self.authenticated():
            self.respond(HTTPStatus.FORBIDDEN)
            return
        raw = parse_qs(path.query, keep_blank_values=True) if path.query else {}
        if any(len(values) != 1 for values in raw.values()):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        query = {key: values[0] for key, values in raw.items()}
        article = ARTICLE_PATH.fullmatch(path.path)
        compare_match = COMPARE_PATH.fullmatch(path.path)
        allowed = PAGE_QUERIES.get(path.path, {"queue"} if article else {"a", "b", "queue"} if compare_match else set())
        queue = query.get("queue", "")
        if set(query) - allowed or (queue and queue not in QUEUES):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        pages = {
            "/": self.overview_page, "/collect": self.collect_page, "/reference": self.reference_page,
            "/sources": self.sources_page, "/backups": self.backups_page, "/settings": self.settings_page,
            "/duplicates": self.duplicates_page, "/reports": self.reports_page,
        }
        backup_file = BACKUP_FILE.fullmatch(path.path)
        snapshot_file = SNAPSHOT_FILE.fullmatch(path.path)
        if path.path in pages:
            self.respond(HTTPStatus.OK, pages[path.path]())
        elif path.path == "/help":
            self.respond(HTTPStatus.OK, self.help_page(query.get("q", "")[:200]))
        elif path.path == "/help/diagnostics":
            self.respond(HTTPStatus.OK, self.shell("Diagnostics", "help", app_screens.diagnostics_body(
                diagnostics_text(self.server.database)), subtitle="What the report holds, before you download it."))
        elif path.path == "/screen":
            last = app_settings(self.server.database)["last_screen"].split(":")[0]
            self.respond(HTTPStatus.OK, self.screen_page(queue or (last if last in QUEUES else "initial")))
        elif path.path == "/library":
            body = self.library_page(query)
            self.respond(HTTPStatus.OK, body) if body else self.respond(HTTPStatus.NOT_FOUND)
        elif path.path in ("/backups/restore", "/backups/delete"):
            body = self.backup_confirm_page(path.path.rsplit("/", 1)[1], query.get("name", ""))
            self.respond(HTTPStatus.OK, body) if body else self.respond(
                HTTPStatus.NOT_FOUND, "<p>That backup was not found. <a href='/backups'>Back to Backups</a></p>")
        elif article:
            body = self.article_page(article.group(1), queue)
            if body is None:
                self.respond(HTTPStatus.NOT_FOUND, "<p>That article was not found.</p><p><a href='/screen'>Back to screening</a></p>")
            else:
                self.respond(HTTPStatus.OK, body)
        elif compare_match:
            body = self.compare_page(compare_match.group(1), query)
            self.respond(HTTPStatus.OK, body) if body else self.respond(HTTPStatus.NOT_FOUND)
        elif path.path == "/reference/template.csv" and not path.query:
            self.respond(
                HTTPStatus.OK, template_csv(), "text/csv; charset=utf-8",
                **{"Content-Disposition": 'attachment; filename="reference-set-template.csv"'},
            )
        elif path.path in REPORT_FILES and not path.query:
            content_type, filename = REPORT_FILES[path.path]
            maker = {"/reports/research-log.csv": log_csv, "/reports/research-log.xlsx": log_xlsx,
                     "/reports/outlet-table.docx": current_docx}[path.path]
            self.download(maker(self.server.database), content_type, filename)
        elif path.path == "/help/diagnostics.txt" and not path.query:
            self.download(diagnostics_text(self.server.database).encode("utf-8"), "text/plain; charset=utf-8",
                          "research-collector-diagnostics.txt")
        elif snapshot_file and not path.query:
            self.snapshot_download(int(snapshot_file.group(1)), snapshot_file.group(2))
        elif backup_file and not path.query:
            self.backup_download(backup_file.group(1))
        else:
            self.respond(HTTPStatus.NOT_FOUND)

    def handle_post(self) -> None:
        if not self.allowed_host():
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if self.path not in FORM_POSTS + UPLOAD_POSTS:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        content_type = self.headers.get("Content-Type") or ""
        if (
            not self.authenticated()
            or self.headers.get_all("Origin") != [self.server.origin]
            or (self.path in FORM_POSTS and content_type != "application/x-www-form-urlencoded")
            or (self.path in UPLOAD_POSTS and boundary_of(content_type) is None)
        ):
            self.respond(HTTPStatus.FORBIDDEN)
            return
        handler = {
            "/links/preview": self.post_links_preview, "/links/confirm": self.post_links_confirm,
            "/pages/preview": self.post_pages_preview, "/pages/confirm": self.post_pages_confirm,
            "/reference/check": self.post_reference_check, "/reference/clear": self.post_reference_clear,
            "/retrieval": self.post_retrieval, "/screening/check": self.post_screening_check,
            "/screening/decision": self.post_screening_decision, "/screening/undo": self.post_screening_undo,
            "/screening/note": self.post_screening_note, "/screening/date": self.post_screening_date,
            "/backups/create": self.post_backup_create, "/backups/restore": self.post_backup_restore,
            "/backups/delete": self.post_backup_delete, "/backups/reveal": self.post_backup_reveal,
            "/settings/schedule": self.post_settings_schedule, "/settings/backup": self.post_settings_backup,
            "/settings/onboarding": self.post_settings_onboarding, "/settings/run-pass": self.post_run_pass,
            "/settings/appearance": self.post_settings_appearance,
            "/settings/appearance/reset": self.post_settings_appearance_reset,
            "/duplicates/pair": self.post_duplicate_pair, "/duplicates/representative": self.post_duplicate_representative,
            "/duplicates/remove": self.post_duplicate_remove, "/snapshots/create": self.post_snapshot_create,
            "/live": self.post_live,
        }.get(self.path)
        if handler is not None:
            handler()
            return
        if self.path == "/collection/demo":
            self.post_rehearsal()
            return
        if self.path == "/articles/manual-url":
            self.post_manual_url()
            return
        field = "csrf=" + self.server.csrf_key
        if self.headers.get_all("Content-Length") != [str(len(field))] or "Transfer-Encoding" in self.headers:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if not compare_digest(self.rfile.read(len(field)), field.encode("ascii")):
            self.respond(HTTPStatus.FORBIDDEN)
            return
        try:
            self.respond(HTTPStatus.OK, "<!doctype html><html lang='en'><title>Research Collector closed</title>"
                         "<p>Research Collector has shut down. You can close this tab.</p></html>")
        finally:
            Thread(target=self.server.shutdown, daemon=True).start()

    def read_form(self, names: set[str], max_length: int) -> dict[str, str] | None:
        """Read one strictly formed urlencoded body, or respond with an error and return None."""
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or len(lengths[0]) > len(str(max_length))
            or int(lengths[0]) > max_length
            or "Transfer-Encoding" in self.headers
        ):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        length = int(lengths[0])
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete form")
            fields = parse_qs(
                body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                max_num_fields=len(names), encoding="utf-8", errors="strict",
            )
            if set(fields) != names or any(len(values) != 1 for values in fields.values()):
                raise ValueError("Invalid form")
        except (ValueError, UnicodeError):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        form = {name: values[0] for name, values in fields.items()}
        if not same_token(form["csrf"], self.server.csrf_key):
            self.respond(HTTPStatus.FORBIDDEN)
            return None
        return form

    def read_upload(self, text_fields: set[str], file_fields: set[str], multi_file_fields: set[str] = frozenset(),
                    max_bytes: int = MAX_UPLOAD_BYTES, too_large: str = "") -> dict | None:
        """Read one multipart body from the app's own form, or respond with an error and return None."""
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
            or len(lengths[0]) > len(str(max_bytes)) or "Transfer-Encoding" in self.headers
        ):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        length = int(lengths[0])
        if length > max_bytes:
            self.respond(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                too_large or "<p>The file is larger than 5 MB. Split it into smaller files.</p>"
                "<p><a href='/collect'>Return</a></p>",
            )
            return None
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise UploadError("incomplete body")
            form = parse_form_data(self.headers["Content-Type"], body, text_fields | {"csrf"}, file_fields,
                                   multi_file_fields, SAVED_PAGE_MAX_FILES)
        except UploadError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        if not same_token(form["csrf"], self.server.csrf_key):
            self.respond(HTTPStatus.FORBIDDEN)
            return None
        return form

    def screen_state(self) -> dict:
        # Kept in memory only, so research data from uploads never goes into the database or logs.
        state = getattr(self.server, "screens", None)
        if state is None:
            state = self.server.screens = {}
        return state

    def post_links_preview(self) -> None:
        form = self.read_upload({"source", "links"}, {"file"})
        if form is None:
            return
        state = self.screen_state()
        state.pop("link_saved", None)
        upload: UploadedFile = form["file"]
        database = self.server.database
        try:
            with closing(connect(database)) as connection:
                lookup = source_lookup(connection)
                names = dict(connection.execute("SELECT slug, display_name FROM sources"))
            if upload.data:
                rows = parse_link_csv(upload.data, lookup)
                origin = upload.filename or "the chosen file"
            elif form["source"] in names:
                name = names[form["source"]]
                rows = parse_pasted_links(form["links"], form["source"], name)
                origin = f"pasted links for {name}"
            else:
                raise LinkFileError("Choose a file, or choose a source and paste links.")
            if not rows:
                raise LinkFileError("No links were found.")
            outcomes = preview_links(database, rows)
        except LinkFileError as error:
            state.pop("link_preview", None)
            state["link_notice"] = f"{error} Nothing was saved."
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         '<p>The links could not be checked.</p><p><a href="/collect#bulk-links">Return</a> and try again.</p>')
            return
        else:
            state["link_preview"] = LinkPreview(token_urlsafe(16), origin, rows, outcomes)
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#bulk-links")

    def post_links_confirm(self) -> None:
        form = self.read_form({"csrf", "token", "action"}, 999)
        if form is None:
            return
        state = self.screen_state()
        preview: LinkPreview | None = state.get("link_preview")
        if preview is None or not same_token(form["token"], preview.token) or form["action"] not in ("save", "discard"):
            state["link_notice"] = "That check is out of date. Nothing was saved. Check the links again."
            self.respond(HTTPStatus.SEE_OTHER, Location="/collect#bulk-links")
            return
        del state["link_preview"]
        if form["action"] == "discard":
            state["link_notice"] = "Cancelled. Nothing was saved."
        else:
            try:
                state["link_saved"] = save_links(self.server.database, preview.rows)
            except sqlite3.Error:
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                             '<p>No links were saved.</p><p><a href="/collect#bulk-links">Return</a> and try again.</p>')
                return
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#bulk-links")

    def post_pages_preview(self) -> None:
        form = self.read_upload(set(), set(), {"pages"}, SAVED_PAGE_MAX_BYTES,
                                "<p>Those pages are larger than 40 MB together. Choose fewer pages at a time, or save "
                                "them in Safari as Page Source.</p><p><a href='/collect#saved-pages'>Return</a></p>")
        if form is None:
            return
        state = self.screen_state()
        state.pop("pages_saved", None)
        try:
            pages, refused = read_saved_uploads(
                self.server.database, [(upload.filename, upload.data) for upload in form["pages"]])
        except SavedPageError as error:
            state.pop("pages_preview", None)
            state["pages_notice"] = f"{error} Nothing was saved."
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         '<p>The pages could not be checked.</p><p><a href="/collect#saved-pages">Return</a> and try again.</p>')
            return
        else:
            state["pages_preview"] = PagePreview(token_urlsafe(16), pages, refused)
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#saved-pages")

    def post_pages_confirm(self) -> None:
        form = self.read_form({"csrf", "token", "action", "complete"}, 999)
        if form is None:
            return
        state = self.screen_state()
        preview: PagePreview | None = state.get("pages_preview")
        if (preview is None or not same_token(form["token"], preview.token) or form["action"] not in ("save", "discard")
                or form["complete"] not in ("yes", "no")):
            state["pages_notice"] = "That check is out of date. Nothing was saved. Choose the pages again."
            self.respond(HTTPStatus.SEE_OTHER, Location="/collect#saved-pages")
            return
        del state["pages_preview"]
        if form["action"] == "discard":
            state["pages_notice"] = "Cancelled. Nothing was saved."
        else:
            try:
                state["pages_saved"] = save_saved_pages(self.server.database, preview.pages, form["complete"] == "yes")
            except sqlite3.Error:
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                             '<p>The pages were not all saved.</p><p><a href="/collect#saved-pages">Return</a>, '
                             'and check the Library before trying again.</p>')
                return
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#saved-pages")

    def saved_pages_section(self) -> str:
        state = self.screen_state()
        return saved_pages_panel(self.server.csrf_key, state.get("pages_preview"), state.pop("pages_saved", None),
                                 state.pop("pages_notice", None))

    def post_reference_check(self) -> None:
        form = self.read_upload(set(), {"file"})
        if form is None:
            return
        state = self.screen_state()
        upload: UploadedFile = form["file"]
        state.pop("reference_error", None)
        try:
            if not upload.data:
                raise ReferenceFileError("Choose the reference list file first.")
            with closing(connect(self.server.database)) as connection:
                outlets = publisher_outlets(connection)
                start, end = connection.execute("SELECT start_date, end_date FROM projects WHERE id = 1").fetchone()
                found = discovered_urls(connection)
                publisher_found = connection.execute(
                    "SELECT COUNT(*) FROM discovery_records AS record JOIN sources AS source "
                    "ON source.slug = record.source_slug WHERE source.kind = 'publisher'"
                ).fetchone()[0]
            load = parse_reference_csv(upload.data, outlets, date.fromisoformat(start), date.fromisoformat(end))
        except ReferenceFileError as error:
            state["reference_error"] = str(error)
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         '<p>The list could not be checked.</p><p><a href="/reference">Return</a> and try again.</p>')
            return
        else:
            state["reference"] = ReferenceCheck(
                upload.filename or "reference list", load, reference_sensitivity(load.items, found), publisher_found,
            )
        self.respond(HTTPStatus.SEE_OTHER, Location="/reference")

    def post_reference_clear(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        state = self.screen_state()
        state.pop("reference", None)
        state.pop("reference_error", None)
        self.respond(HTTPStatus.SEE_OTHER, Location="/reference")

    def post_retrieval(self) -> None:
        form = self.read_form({"csrf", "action", "source", "job", "page"}, 999)
        if form is None:
            return
        action, source = form["action"], form["source"]
        if any(not v.isascii() or not v.isdecimal() or len(v) > 18 for v in (form["job"], form["page"])):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        job_id, checkpoint = int(form["job"]), int(form["page"])
        if action not in ("start", "next") and action not in JOB_ACTIONS:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        database = self.server.database
        state = self.screen_state()
        now = datetime.now(UTC)
        try:
            with closing(connect(database)) as connection:
                route = next(
                    (r for r in retrieval_routes(connection) if r[1] == source), None,
                )
                job = load_job(connection, job_id) if job_id else None
            if route is None or (job is not None and job.route_id != route[0]):
                self.respond(HTTPStatus.BAD_REQUEST)
                return
            adapter_factory = RETRIEVAL_ADAPTERS.get((route[1], route[3]))
            if action == "start":
                # The form's job number makes a repeated submission a no-op.
                with closing(connect(database)) as connection:
                    current = latest_job_id(connection, route[0]) or 0
                if current == job_id and adapter_factory is not None:
                    created = create_retrieval_job(database, route[1], route[3], f"retrieval:{route[0]}:{job_id}", now)
                    if created is None:
                        state["retrieval_notice"] = "Downloading is already running for this source."
            elif job is None:
                state["retrieval_notice"] = "That screen was out of date. Nothing changed."
            elif action == "next":
                if adapter_factory is None:
                    state["retrieval_notice"] = "Downloading is not available for this source in this build."
                else:
                    recover_interrupted(database, now)
                    run_retrieval_step(database, job.id, adapter_factory(), now, expected_checkpoint=checkpoint)
            else:
                change_state(database, job.id, action, now, expected_checkpoint=checkpoint)
        except (sqlite3.Error, RuntimeError, LookupError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         '<p>The download change could not be saved.</p><p><a href="/collect#retrieval">Return</a> and try again.</p>')
            return
        self.respond(HTTPStatus.SEE_OTHER, Location=f"/collect#retrieval-{route[1]}")

    def retrieval_routes_view(self) -> list[RetrievalRoute]:
        views = []
        with closing(connect(self.server.database)) as connection:
            for route_id, slug, name, key, description in retrieval_routes(connection):
                route = route_by_id(connection, route_id)
                permitted = (
                    (slug, key) in RETRIEVAL_ADAPTERS
                    and all(decide(connection, route, op).state == "permitted" for op in ("retrieval", "text_retention"))
                )
                job_id = latest_job_id(connection, route_id)
                job = load_job(connection, job_id) if job_id else None
                views.append(RetrievalRoute(
                    slug, name, description, permitted, job.id if job else 0, job.state if job else None,
                    job.checkpoint if job else 0, job.attempts if job else 0,
                    job.next_attempt_at if job else None, job.error_detail if job else None,
                    article_state_counts(connection, slug),
                ))
        return views

    def post_live(self) -> None:
        form = self.read_form({"csrf", "action", "route", "value"}, 999)
        if form is None:
            return
        action, route, value = form["action"], form["route"], form["value"]
        database = self.server.database
        try:
            if action == "switch":
                source, _, key = route.partition(":")
                if (source, key) not in LIVE_ROUTE_APPROVALS or value not in ("on", "off"):
                    self.respond(HTTPStatus.BAD_REQUEST)
                    return
                set_live_route(database, source, key, value == "on")
                message = f"{ROUTE_LABELS[(source, key)]}: turned {value}."
            elif action == "scope":
                if value not in DOWNLOAD_SCOPES:
                    self.respond(HTTPStatus.BAD_REQUEST)
                    return
                set_download_scope(database, value)
                message = ("Every other article will also be downloaded, after the New Brunswick ones." if value == "all"
                           else "Only articles likely to be about New Brunswick will be downloaded.")
            elif action == "start":
                if not any(on for *_, on in route_switches(database)):
                    message = "Turn on at least one route below first."
                else:
                    started = self.server.collector.start()
                    message = "Collecting started." if started else "Collecting is already running."
            elif action == "stop":
                self.server.collector.stop()
                message = "Stopping after the current request. Press Start to carry on where it left off."
            else:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         '<p>The change could not be saved.</p><p><a href="/collect#live">Return</a> and try again.</p>')
            return
        self.redirect("/collect#live", "live", message)

    def live_section(self) -> str:
        collector = self.server.collector
        text, _ = self.notice("live")
        return live_panel(self.server.csrf_key, route_switches(self.server.database),
                          download_scope(self.server.database), collector.running(), collector.status(), LANE_NAMES,
                          download_counts(self.server.database), text)

    def post_manual_url(self) -> None:
        form = self.read_form({"csrf", "source", "url", "title"}, 8192)
        if form is None:
            return
        try:
            result = add_manual_url(self.server.database, form["source"], form["url"], form["title"] or None)
        except sqlite3.Error:
            self.respond(
                HTTPStatus.SERVICE_UNAVAILABLE,
                '<p>The link could not be saved.</p><p><a href="/collect#add-link">Return</a> and try again.</p>',
            )
            return
        self.server.notice = result.message
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#add-link")

    def post_rehearsal(self) -> None:
        form = self.read_form({"csrf", "action", "run", "page"}, 999)
        if form is None:
            return
        action, run, page = form["action"], form["run"], form["page"]
        if any(
            not value.isascii() or not value.isdecimal() or len(value) > 18
            for value in (run, page)
        ):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        run_id, checkpoint = int(run), int(page)

        database = self.server.database
        try:
            if action == "start":
                start_rehearsal(database, run_id)
            elif action == "next":
                process_page(database, run_id, checkpoint)
            elif action in JOB_ACTIONS:
                change_rehearsal_state(database, run_id, action, checkpoint)
            else:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
        except (sqlite3.Error, RuntimeError):
            self.respond(
                HTTPStatus.SERVICE_UNAVAILABLE,
                '<p>The collection change could not be saved.</p>'
                '<p><a href="/collect#collection">Return to the collection test</a> and try again.</p>',
            )
            return
        self.respond(HTTPStatus.SEE_OTHER, Location="/collect#collection")

    def rehearsal_panel(self) -> str:
        detail = current_detail(self.server.database)
        if detail is None:
            status = "<p>No test run yet.</p>"
            actions = (("start", "Start test run"),)
            run_id, checkpoint = 0, 0
        else:
            run = detail.rehearsal
            run_id, checkpoint = run.run_id, run.checkpoint
            again = (("start", "Start another test run"),)
            label, actions = {
                "queued": (
                    "Ready for next page",
                    (("next", "Process next page"), ("pause", "Pause"), ("cancel", "Cancel")),
                ),
                "running": ("Processing a page", (("pause", "Pause"), ("cancel", "Cancel"))),
                "retry_wait": (
                    "Waiting to retry after a temporary problem",
                    (("next", "Try now if the wait is over"), ("pause", "Pause"), ("cancel", "Cancel")),
                ),
                "paused": ("Paused", (("resume", "Resume"), ("cancel", "Cancel"))),
                "complete": ("Test run complete", again),
                "cancelled": ("Cancelled", again),
                "failed": ("Stopped after a problem", (("retry", "Try again"),) + again),
                "restricted": ("Stopped: permission needed", (("retry", "Check again"),) + again),
            }[run.state]
            status = (
                f"<p role='status'><strong>{label}</strong></p>"
                f"<p>Pages processed {checkpoint} · Candidate URLs {run.candidates} · "
                f"Discovery records {run.observations}</p>"
            )
            if detail.error_detail:
                status += f"<p>{escape(detail.error_detail)}</p>"
        buttons = "".join(
            f'<button type="submit" name="action" value="{action}">{label}</button>'
            for action, label in actions
        )
        return f"""<section id="collection" aria-labelledby="collection-title">
<h2 id="collection-title">Collection test</h2>
<p>Practice with sample records. This test runs offline.</p>
{status}
<form action="/collection/demo" method="post">
<input type="hidden" name="csrf" value="{self.server.csrf_key}">
<input type="hidden" name="run" value="{run_id}">
<input type="hidden" name="page" value="{checkpoint}">
{buttons}
</form></section>"""

    def manual_link_panel(self) -> str:
        with closing(connect(self.server.database)) as connection:
            sources = connection.execute(
                "SELECT slug, display_name FROM sources ORDER BY kind, display_name"
            ).fetchall()
        options = "".join(
            f'<option value="{escape(slug)}">{escape(name)}</option>' for slug, name in sources
        )
        notice = getattr(self.server, "notice", None)
        self.server.notice = None
        message = f"<p role='status'><strong>{escape(notice)}</strong></p>" if notice else ""
        return f"""<section id="add-link" aria-labelledby="add-link-title">
<h2 id="add-link-title">Add an article link</h2>
<p>Save a link you found yourself. Saving a link does not download the article.</p>
{message}
<form action="/articles/manual-url" method="post">
<input type="hidden" name="csrf" value="{self.server.csrf_key}">
<p><label for="link-source">Source</label><br><select id="link-source" name="source">{options}</select></p>
<p><label for="link-url">Web address</label><br><input id="link-url" name="url" type="url" required size="50" maxlength="2048"></p>
<p><label for="link-title">Title (optional)</label><br><input id="link-title" name="title" size="50" maxlength="500"></p>
<button type="submit">Save link</button>
</form></section>"""

    def bulk_links_section(self) -> str:
        state = self.screen_state()
        with closing(connect(self.server.database)) as connection:
            sources = connection.execute(
                "SELECT slug, display_name FROM sources ORDER BY kind, display_name"
            ).fetchall()
        return bulk_links_panel(
            self.server.csrf_key, sources, state.get("link_preview"), state.pop("link_saved", None),
            state.pop("link_notice", None),
        )

    def retrieval_section(self) -> str:
        return retrieval_panel(
            self.server.csrf_key, self.retrieval_routes_view(), self.screen_state().pop("retrieval_notice", None),
        )

    def reference_section(self) -> str:
        state = self.screen_state()
        return reference_panel(self.server.csrf_key, state.get("reference"), state.pop("reference_error", None))

    def sources_panel(self) -> str:
        with closing(connect(self.server.database)) as connection:
            summary = permission_summary(connection)
        coverage = route_status_counts(coverage_matrix(self.server.database, datetime.now(UTC).date()))
        rows = []
        for slug, name, key, description, network, states in summary:
            values = set(states.get(operation, "unknown") for operation in OPERATIONS)
            allowed = [OPERATION_LABELS[op] for op in OPERATIONS if states.get(op) == "permitted"]
            if values == {"permitted"}:
                permission = PERMISSION_LABELS["permitted"]
            elif allowed:
                permission = f"Permitted for {', '.join(allowed)}. Other uses waiting for guidance"
            else:
                permission = PERMISSION_LABELS["denied"] if "denied" in values else PERMISSION_LABELS["unknown"]
            months = coverage.get((slug, key))
            progress = (
                months_progress(months) if months else ("Sample only, not counted" if slug == "synthetic" else "Not a discovery route")
            )
            rows.append(
                f"<tr><td>{escape(name)}</td><td>{escape(description)}</td>"
                f"<td>{'Internet' if network == 'public_internet' else 'Offline'}</td>"
                f"<td>{permission}</td><td>{escape(progress)}</td></tr>"
            )
        return f"""<section id="sources-routes" aria-labelledby="routes-title">
<h2 id="routes-title">Sources, permissions and coverage</h2>
<p>Approved internet routes run only when you turn them on in Collect. The others stay off.</p>
<div class='table-wrap'><table><thead><tr><th scope="col">Source</th><th scope="col">Route</th><th scope="col">Access</th>
<th scope="col">Permission</th><th scope="col">Study months searched</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<p>{escape(LIMITATION)}</p></section>"""

    def shell(self, title: str, active: str, body: str, **extra) -> str:
        try:
            rows = queue_rows(self.server.database)
        except sqlite3.Error:
            rows = []
        waiting = sum(1 for row in rows if row.queue in ("initial", "review", "fulltext"))
        try:
            with closing(connect(self.server.database)) as connection:
                pairs = connection.execute(
                    "SELECT COUNT(*) FROM duplicate_candidates WHERE state = 'proposed'").fetchone()[0]
                pairs += connection.execute(
                    "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'active' AND representative_article_id IS NULL"
                ).fetchone()[0]
        except sqlite3.Error:
            pairs = 0
        return app_page(title=title, active=active, csrf=self.server.csrf_key, body=body,
                        counts={"screen": waiting, "duplicates": pairs}, appearance=self.appearance(), **extra)

    def appearance(self) -> dict[str, str] | None:
        """The saved Appearance settings, or None (the defaults) if they cannot be read."""
        try:
            return app_settings(self.server.database)
        except sqlite3.Error:
            return None

    def study_sources_card(self) -> str:
        outlets, (collection_id, headline) = read_foundation(self.server.database)
        outlet_list = "".join(f"<li>{escape(outlet)}</li>" for outlet in outlets)
        return f"""<section aria-labelledby="sources"><h2 id="sources">Study sources</h2>
<p>The three outlets in the study. Sample articles are for practice and are never counted.</p>
<ul class="plain">{outlet_list}</ul>
<p class="muted small">Test record {escape(collection_id)} · {escape(headline)}</p></section>"""

    def overview_page(self) -> str:
        rows = queue_rows(self.server.database)
        count = lambda *queues: sum(1 for row in rows if row.queue in queues)
        stats = (
            ("Articles saved", len(rows), "Links and sample articles", "/collect"),
            ("Initial screening", count("initial", "review", "initial_deferred"),
             f"{count('to_check')} not checked yet" if count("to_check") else "Waiting for a decision",
             "/screen?queue=to_check" if count("to_check") and not count("initial") else "/screen?queue=initial"),
            ("Full-text screening", count("fulltext", "fulltext_deferred"), "Waiting for a decision", "/screen?queue=fulltext"),
            ("Included", count("included"), "With a research ID", "/screen?queue=included"),
            ("Excluded", count("excluded"), "At either stage", "/screen?queue=excluded"),
        )
        database = self.server.database
        values = app_settings(database)
        latest = latest_backup(database)
        with closing(connect(database)) as connection:
            # Duplicates to resolve: possible pairs waiting, and groups with no representative chosen.
            duplicates = connection.execute(
                "SELECT (SELECT COUNT(*) FROM duplicate_candidates WHERE state = 'proposed') + (SELECT COUNT(*) "
                "FROM duplicate_groups WHERE status = 'active' AND representative_article_id IS NULL)").fetchone()[0]
            stats += (("Duplicates to resolve", duplicates, "Possible copies and groups to decide", "/duplicates"),)
            cards = "".join(
                f'<a class="stat" href="{href}"><div class="label">{escape(label)}</div><div class="value">{value}</div>'
                f'<div class="hint">{escape(hint)}</div></a>'
                for label, value, hint, href in stats
            )
            texts = connection.execute(
                "SELECT COUNT(*) FROM article_versions AS v JOIN articles AS a ON a.id = v.article_id "
                "WHERE a.origin != 'foundation_demo'").fetchone()[0]
            decided = connection.execute("SELECT COUNT(*) FROM screening_events").fetchone()[0]
            exports = connection.execute("SELECT COUNT(*) FROM export_history").fetchone()[0]
        steps = [
            ('<a href="/collect#add-link">Save an article link</a>, one at a time or from a file.', "", bool(rows)),
            ('Add the article\'s text: import the page you saved from the browser on '
             '<a href="/collect#saved-pages">Collect</a>.', "", texts > 0),
            ('<a href="/screen">Check articles</a>, so terms and places are marked.', "", count("to_check") == 0 and bool(rows)),
            ('Make your first screening decision on <a href="/screen">Screen</a>.', "", decided > 0),
            ('<a href="/backups">Make a backup</a>, and keep a copy on another drive.', "", latest is not None),
            ('Download a <a href="/reports">report</a>: the Word table or the research log.', "", exports > 0),
        ]
        onboarding = (app_screens.onboarding_card(self.server.csrf_key, steps)
                      if values["onboarding"] == "show" and not all(ok for _, _, ok in steps) else "")
        missed = ""
        recent = passes(database, 1)
        # Shown for the rest of the day the catch-up ran, not only until the app is next
        # opened: a relaunch (or a forced quit) must not hide it (Void's 0.5.2 test, V052-2).
        if recent and recent[0].trigger == "catch_up" and app_screens.same_local_day(recent[0].started_at):
            missed = (f"<p role='status'>A scheduled pass was missed while the app was closed. It ran once when the app "
                      f"opened ({escape(app_screens.when(recent[0].started_at))}). {escape(recent[0].summary or '')}</p>")
        status_now = schedule_status(database)
        if status_now.missed:
            missed += ("<p role='status'>A scheduled pass is due and will run within a minute. "
                       "<a href='/settings#schedule'>Schedule settings</a></p>")
        backup_line = (f"Last backup: {escape(app_screens.when(latest.created_at))}." if latest
                       else "<strong>No backup yet.</strong> <a href='/backups'>Make one now</a>.")
        last_pass = (f"Last pass: {escape(app_screens.when(recent[0].started_at))}." if recent else "No scheduled passes yet.")
        text, _ = self.notice("overview")
        body = f"""{app_screens.notice_html(text)}{missed}<div class="banner"><strong>Live collection runs only when you start it in <a href="/collect#live">Collect</a>.</strong>
It downloads Global News and CTV News articles for private study and finds CBC links without downloading them.</div>
<div class="grid stats">{cards}</div>
{self.continue_link(rows)}{onboarding}
<p class="muted small">{backup_line} {last_pass} Schedule: {"daily at " + escape(values["schedule_time"]) if values["schedule"] == "daily" else "only when you choose"}.</p>
<div class="grid two">
<section aria-labelledby="start-title"><h2 id="start-title">What you can do now</h2>
<ul class="plain">
<li><a href="/collect#add-link">Save an article link</a><br><span class="muted small">One at a time, or many from a file.</span></li>
<li><a href="/screen">Screen articles</a><br><span class="muted small">Initial and full-text decisions, with undo.</span></li>
<li><a href="/reference">Check your reference list</a><br><span class="muted small">Make sure the list is ready for the coverage check.</span></li>
</ul></section>
{self.study_sources_card()}</div>
<p class="muted small">The local database is ready. Publisher collection is disabled in this build.</p>"""
        return self.shell("Overview", "overview", body, subtitle="Development build")

    def continue_link(self, rows) -> str:
        """The last article opened on Screen, if it still exists (UI §2 Home: continue last item)."""
        queue, _, collection_id = app_settings(self.server.database)["last_screen"].partition(":")
        row = next((r for r in rows if r.collection_id == collection_id), None)
        if row is None or queue not in QUEUES:
            return ""
        return (f'<p class="card">Continue where you left off: <a href="{article_href(collection_id, queue)}">'
                f'{escape(row.headline or UNTITLED)}</a> <span class="muted small">({escape(collection_id)}, '
                f'{escape(QUEUES[queue])})</span></p>')

    def collect_page(self) -> str:
        body = (self.live_section() + self.manual_link_panel() + self.saved_pages_section() + self.bulk_links_section() + self.retrieval_section()
                + self.rehearsal_panel())
        return self.shell("Collect", "collect", body, subtitle="Save article links and download text where it is permitted.")

    def reference_page(self) -> str:
        return self.shell("Reference list", "reference", self.reference_section(),
                          subtitle="Your own list of articles, used to measure how well the search finds them.")

    def sources_page(self) -> str:
        return self.shell("Sources", "sources", self.study_sources_card() + self.sources_panel(),
                          subtitle="What each route may do, and how much of the study period it has searched.")

    def screen_page(self, queue: str) -> str:
        set_setting(self.server.database, "last_screen", queue)
        body = queue_page_body(self.server.csrf_key, queue_rows(self.server.database), queue,
                               self.screen_state().pop("screen_notice", None))
        return self.shell("Screen", "screen", body, subtitle="Two stages: initial screening, then full text.")

    def article_page(self, collection_id: str, queue: str) -> str | None:
        try:
            view = article_view(self.server.database, collection_id)
        except LookupError:
            return None
        queue = queue or view.queue
        set_setting(self.server.database, "last_screen", f"{queue}:{collection_id}")
        order = queue_order(queue_rows(self.server.database), queue)
        position = previous_id = next_id = None
        if collection_id in order:
            index = order.index(collection_id)
            position = (index + 1, len(order))
            previous_id = order[index - 1] if index else None
            next_id = order[index + 1] if index + 1 < len(order) else None
        elif order:
            next_id = order[0]  # this article has left the queue: offer the next one waiting
        body = article_page_body(self.server.csrf_key, view, queue, position, previous_id, next_id,
                                 self.screen_state().pop("screen_notice", None))
        crumbs = f'<a href="/screen?queue={quote(queue)}">Screen</a> › {escape(QUEUES[queue])}'
        return self.shell(collection_id, "screen", body, crumbs=crumbs)

    def screening_form(self, extra: set[str]) -> dict[str, str] | None:
        form = self.read_form({"csrf", "article", "queue"} | extra, 16384)
        if form is None:
            return None
        if not ARTICLE_PATH.fullmatch("/screen/" + form["article"]) or (form["queue"] and form["queue"] not in QUEUES):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        return form

    def back_to_article(self, form: dict[str, str], notice: str) -> None:
        self.screen_state()["screen_notice"] = notice
        self.respond(HTTPStatus.SEE_OTHER, Location=article_href(form["article"], form["queue"] or None))

    def post_screening_check(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        try:
            results = assess_all(self.server.database)
            report = detect_duplicates(self.server.database)
        except RuntimeError as error:  # a criteria version that does not match this build: a plain message
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         f"<p>The articles could not be checked. {escape(str(error))}</p><p><a href='/screen'>Return</a></p>")
            return
        except sqlite3.Error as error:
            log_error(self.server.database, error)
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         "<p>The articles could not be checked, because the research database could not be read "
                         "just now. The details are in the error log.</p><p><a href='/screen'>Return</a></p>")
            return
        new = sum(1 for r in results if r.created)
        message = f"Checked {len(results)} article{'' if len(results) == 1 else 's'}; {new} had new results."
        if report.exact_grouped:
            message += f" {report.exact_grouped} exact cop{'y was' if report.exact_grouped == 1 else 'ies were'} grouped."
        if report.exact_proposed:
            message += (f" {report.exact_proposed} exact cop{'y has' if report.exact_proposed == 1 else 'ies have'} "
                        "dates far apart; check on Duplicates.")
        if report.near_proposed:
            message += f" {report.near_proposed} possible near cop{'y' if report.near_proposed == 1 else 'ies'} found."
        self.screen_state()["screen_notice"] = message + " No decisions were made."
        self.respond(HTTPStatus.SEE_OTHER, Location="/screen")

    def post_screening_decision(self) -> None:
        form = self.screening_form({"stage", "action", "reason", "detail"})
        if form is None:
            return
        if form["stage"] not in ("initial", "fulltext") or form["action"] not in ("include", "exclude", "defer"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            result = record_decision(self.server.database, form["article"], form["stage"], form["action"],
                                     form["reason"] or None, form["detail"])
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "<p>The decision was not saved.</p><p><a href='/screen'>Return</a></p>")
            return
        message = result.message
        if result.status == "recorded":
            stage = "initial screening" if form["stage"] == "initial" else "full-text screening"
            done = {"include": "included", "exclude": "excluded", "defer": "deferred"}[form["action"]]
            message = f"{form['article']} {done} at {stage}."
            if form["stage"] == "initial" and form["action"] == "include":
                message += " It is now waiting for full-text screening."
            if result.research_id:
                message += f" Its research ID is {result.research_id}."
            message += " You can undo this below."
        elif result.status == "refused":
            message += " Nothing was changed."
        self.back_to_article(form, message)

    def post_screening_undo(self) -> None:
        form = self.screening_form({"stage"})
        if form is None:
            return
        if form["stage"] not in ("initial", "fulltext"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            result = undo_decision(self.server.database, form["article"], form["stage"])
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "<p>Nothing was undone.</p><p><a href='/screen'>Return</a></p>")
            return
        self.back_to_article(form, result.message + (" Nothing was changed." if result.status == "refused" else ""))

    def post_screening_note(self) -> None:
        form = self.screening_form({"note"})
        if form is None:
            return
        try:
            changed = save_note(self.server.database, form["article"], form["note"].replace("\r\n", "\n"))
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        except sqlite3.Error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "<p>The note was not saved.</p><p><a href='/screen'>Return</a></p>")
            return
        self.back_to_article(form, "Note saved." if changed else "The note had no changes.")

    def post_screening_date(self) -> None:
        form = self.screening_form({"date"})
        if form is None:
            return
        try:
            value = date.fromisoformat(form["date"]) if form["date"] else None
        except ValueError:
            self.back_to_article(form, "Enter the date as year, month and day. Nothing was changed.")
            return
        try:
            set_publication_date(self.server.database, form["article"], value)
            assess_article(self.server.database, form["article"])
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        except ValueError as error:  # a future date
            self.back_to_article(form, f"{error} Nothing was changed.")
            return
        except (sqlite3.Error, RuntimeError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "<p>The date was not saved.</p><p><a href='/screen'>Return</a></p>")
            return
        self.back_to_article(form, ("Publication date saved" if value else "Publication date cleared")
                             + " and the article was checked again.")

    # Notices, downloads -----------------------------------------------------

    def notice(self, key: str, text: str | None = None, *, alert: bool = False):
        """Set a one-time message for a page, or take it (and whether it is an alert) when text is None."""
        state = self.screen_state()
        if text is not None:
            state[f"notice:{key}"] = (text, alert)
            return None
        return state.pop(f"notice:{key}", (None, False))

    def redirect(self, location: str, key: str, text: str, *, alert: bool = False) -> None:
        self.notice(key, text, alert=alert)
        self.respond(HTTPStatus.SEE_OTHER, Location=location)

    def download(self, payload: bytes, content_type: str, filename: str) -> None:
        self.respond(HTTPStatus.OK, payload, content_type,
                     **{"Content-Disposition": f'attachment; filename="{filename}"'})

    # Backups ----------------------------------------------------------------

    def backups_page(self) -> str:
        database = self.server.database
        folder = backups_dir(database)
        try:
            free = shutil.disk_usage(folder if folder.exists() else database.parent).free
        except OSError:
            free = None
        text, alert = self.notice("backups")
        body = app_screens.backups_body(self.server.csrf_key, list_backups(database), str(folder),
                                        app_settings(database)["auto_backup"] == "on", text, free, alert)
        return self.shell("Backups", "backups", body, subtitle="Verified copies of your research data, and restore.")

    def current_counts(self) -> dict:
        from .backup import record_counts

        return record_counts(self.server.database)

    def backup_confirm_page(self, action: str, name: str) -> str | None:
        try:
            path = find_backup(self.server.database, name)
        except BackupError:
            return None
        try:
            item = read_backup(path)
        except BackupError:
            item = None
        if action == "restore":
            if item is None:
                return None
            body = app_screens.restore_confirm_body(self.server.csrf_key, item, self.current_counts())
        else:
            body = app_screens.delete_confirm_body(self.server.csrf_key, name, item)
        crumbs = '<a href="/backups">Backups</a>'
        return self.shell("Restore a backup" if action == "restore" else "Delete a backup", "backups", body, crumbs=crumbs)

    def backup_download(self, name: str) -> None:
        try:
            path = find_backup(self.server.database, name)
            read_backup(path)
        except BackupError:
            self.respond(HTTPStatus.NOT_FOUND, "<p>That backup was not found. <a href='/backups'>Back to Backups</a></p>")
            return
        self.download(path.read_bytes(), "application/zip", path.name)

    def post_backup_create(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        try:
            info = create_backup(self.server.database)
        except BackupError as error:
            self.redirect("/backups", "backups", f"The backup was not made. {error}", alert=True)
            return
        self.redirect("/backups", "backups", f"Backup made and verified at {app_screens.when(info.created_at)}. "
                      f"It holds {info.counts.get('articles', 0)} articles.")

    def post_backup_restore(self) -> None:
        form = self.read_form({"csrf", "name", "confirm"}, 999)
        if form is None:
            return
        if form["confirm"] != "yes":
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            result = restore_backup(self.server.database, form["name"])
        except BackupError as error:
            self.redirect("/backups", "backups", f"Nothing was restored. {error}", alert=True)
            return
        self.redirect("/backups", "backups",
                      f"Restored the backup made {app_screens.when(result.restored.created_at)}. Your data from just "
                      f"before the restore was saved as the backup made {app_screens.when(result.safety.created_at)}.")

    def post_backup_delete(self) -> None:
        form = self.read_form({"csrf", "name", "confirm"}, 999)
        if form is None:
            return
        if form["confirm"] != "yes":
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            message = delete_backup(self.server.database, form["name"])
        except BackupError as error:
            self.redirect("/backups", "backups", f"Nothing was deleted. {error}", alert=True)
            return
        self.redirect("/backups", "backups", message)

    def post_backup_reveal(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        folder = backups_dir(self.server.database)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            getattr(self.server, "reveal", reveal_folder)(folder)
            message = "The backups folder was opened in Finder."
        except OSError:
            message = "The folder could not be opened. Its location is shown below."
        self.redirect("/backups#where-title", "backups", message)

    # Settings ---------------------------------------------------------------

    def settings_page(self) -> str:
        database = self.server.database
        from .research.criteria import GROUP_LABELS

        with closing(connect(database)) as connection:
            config_id, sequence, created, document = connection.execute(
                "SELECT id, sequence, created_at, criteria_json FROM config_versions WHERE project_id = 1 "
                "ORDER BY sequence DESC LIMIT 1").fetchone()
            start, end = connection.execute("SELECT start_date, end_date FROM projects WHERE id = 1").fetchone()
        import json as _json

        approved = _json.loads(document)["approved_rules"]
        lines = [f"<dt>Study period</dt><dd>{escape(start)} to {escape(end)}</dd>",
                 "<dt>Outlets</dt><dd>CBC News, CTV News, Global News</dd>",
                 f"<dt>Language</dt><dd>{escape(approved['language'])}</dd>",
                 f"<dt>Keyword rule</dt><dd>{escape(approved['keyword_rule'])}</dd>"]
        for group, entries in approved["lists"].items():
            lines.append(f"<dt>{escape(GROUP_LABELS.get(group, group))}</dt><dd class='small'>{escape(', '.join(entries))}</dd>")
        text, alert = self.notice("settings")
        body = app_screens.settings_body(
            self.server.csrf_key, app_settings(database), schedule_status(database), passes(database, 5),
            str(database.parent), (config_id, sequence, created, "".join(lines)), text, alert)
        return self.shell("Settings", "settings", body,
                          subtitle="Schedule, backups, appearance, criteria and app details.")

    def post_settings_schedule(self) -> None:
        form = self.read_form({"csrf", "schedule", "time"}, 999)
        if form is None:
            return
        try:
            set_setting(self.server.database, "schedule_time", form["time"])
            set_setting(self.server.database, "schedule", form["schedule"])
        except ValueError:
            self.redirect("/settings#schedule", "settings", "Choose a schedule and a time such as 09:00. Nothing was changed.")
            return
        message = ("The schedule is off. Passes run only when you choose." if form["schedule"] == "manual" else
                   f"A pass will run every day at {form['time']} while the app is open.")
        self.redirect("/settings#schedule", "settings", message)

    def post_settings_backup(self) -> None:
        form = self.read_form({"csrf", "auto_backup"}, 999)
        if form is None:
            return
        try:
            set_setting(self.server.database, "auto_backup", form["auto_backup"])
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        self.redirect("/settings#backups", "settings", "Automatic daily backups are on." if form["auto_backup"] == "on"
                      else "Automatic daily backups are off. Remember to back up yourself.")

    def post_settings_onboarding(self) -> None:
        form = self.read_form({"csrf", "onboarding"}, 999)
        if form is None:
            return
        try:
            set_setting(self.server.database, "onboarding", form["onboarding"])
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if form["onboarding"] == "hide":
            self.redirect("/", "overview", "The getting started steps are hidden. You can show them again in Settings.")
        else:
            self.redirect("/", "overview", "The getting started steps are shown again.")

    def post_settings_appearance(self) -> None:
        keys = set(APPEARANCE_DEFAULTS)
        form = self.read_form({"csrf", *keys}, 999)
        if form is None:
            return
        values = {key: form[key] for key in keys}
        if any(value not in APPEARANCE_CHOICES[key] for key, value in values.items()):
            self.redirect("/settings#appearance", "settings", "Choose one of the options shown. Nothing was changed.",
                          alert=True)
            return
        if duplicate_highlights(values):
            self.redirect("/settings#appearance", "settings", "Choose a different highlight colour for each group, "
                          "so you can tell them apart. Nothing was changed.", alert=True)
            return
        changed = [set_setting(self.server.database, key, value) for key, value in values.items()]
        self.redirect("/settings#appearance", "settings", "Appearance saved. Every page now uses it."
                      if any(changed) else "These are already your settings. Nothing was changed.")

    def post_settings_appearance_reset(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        changed = [set_setting(self.server.database, key, value) for key, value in APPEARANCE_DEFAULTS.items()]
        self.redirect("/settings#appearance", "settings", "Appearance is back to the original colours."
                      if any(changed) else "Appearance already uses the original colours. Nothing was changed.")

    def post_run_pass(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        result = run_pass(self.server.database, "manual")
        self.redirect("/settings#schedule", "settings", result.summary or "The pass finished.", alert=result.outcome != "complete")

    # Help, library, compare -------------------------------------------------

    def help_page(self, query: str = "") -> str:
        return self.shell("Help", "help", app_screens.help_body(query), subtitle="How Research Collector works, and what to do if something goes wrong.")

    def library_page(self, query: dict[str, str]) -> str | None:
        database = self.server.database
        outlets, years, terms = library_options(database)
        page_text = query.get("page", "1") or "1"
        if not page_text.isascii() or not page_text.isdigit() or len(page_text) > 6 or int(page_text) < 1:
            return None
        filters = Filters(query.get("q", "")[:200], query.get("outlet", ""), query.get("year", ""),
                          query.get("state", ""), query.get("term", "")[:200], int(page_text))
        if (filters.outlet and filters.outlet not in dict(outlets)) or (filters.state and filters.state not in QUEUES) \
                or (filters.year and not re.fullmatch(r"[0-9]{4}", filters.year)):
            return None
        hits, total = search(database, filters)
        body = app_screens.library_body(filters, hits, total, outlets, years, terms, PER_PAGE)
        return self.shell("Library", "library", body, subtitle="Every saved article. Search the text and filter.")

    def compare_page(self, collection_id: str, query: dict[str, str]) -> str | None:
        try:
            texts = versions(self.server.database, collection_id)
        except LookupError:
            return None
        revisions = sorted(texts)
        if not revisions:
            return None
        try:
            a = int(query.get("a") or (revisions[-2] if len(revisions) > 1 else revisions[0]))
            b = int(query.get("b") or revisions[-1])
        except ValueError:
            return None
        if a not in texts or b not in texts:
            return None
        html, removed, added = compare(texts[a], texts[b])
        queue = query.get("queue", "")
        body = app_screens.compare_body(collection_id, revisions, a, b, html, removed, added, queue)
        crumbs = (f'<a href="/screen">Screen</a> › <a href="{article_href(collection_id, queue or None)}">'
                  f'{escape(collection_id)}</a>')
        return self.shell("Compare revisions", "screen", body, crumbs=crumbs)

    # Duplicates -------------------------------------------------------------

    def duplicates_page(self) -> str:
        pairs, groups = duplicate_review(self.server.database)
        text, _ = self.notice("duplicates")
        return self.shell("Duplicates", "duplicates", app_screens.duplicates_body(self.server.csrf_key, pairs, groups, text),
                          subtitle="Make sure each story is counted once.")

    def post_duplicate_pair(self) -> None:
        form = self.read_form({"csrf", "candidate", "decision"}, 999)
        if form is None:
            return
        if not form["candidate"].isascii() or not form["candidate"].isdigit() or len(form["candidate"]) > 9 \
                or form["decision"] not in ("confirm", "reject"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        message = decide_candidate(self.server.database, int(form["candidate"]), form["decision"] == "confirm")
        self.redirect("/duplicates", "duplicates", message)

    def duplicate_article(self, extra: set[str]) -> dict[str, str] | None:
        form = self.read_form({"csrf", "article"} | extra, 4096)
        if form is None:
            return None
        if not ARTICLE_PATH.fullmatch("/screen/" + form["article"]):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        return form

    def post_duplicate_representative(self) -> None:
        form = self.duplicate_article(set())
        if form is None:
            return
        try:
            message = set_representative(self.server.database, form["article"])
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        self.redirect("/duplicates", "duplicates", message)

    def post_duplicate_remove(self) -> None:
        form = self.duplicate_article({"note"})
        if form is None:
            return
        try:
            message = remove_from_group(self.server.database, form["article"], form["note"].strip()[:500])
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        self.redirect("/duplicates", "duplicates", message)

    # Reports and snapshots --------------------------------------------------

    def reports_page(self) -> str:
        database = self.server.database
        _, end, zone = period(database)
        text, alert = self.notice("reports")
        body = app_screens.reports_body(
            self.server.csrf_key, current_totals(database), final_checks(database), snapshots(database),
            f"{end:%B %-d, %Y}", local_today(zone) > end, text, alert)
        return self.shell("Reports", "reports", body, subtitle="The Word table, the research log and finalizing the corpus.")

    def post_snapshot_create(self) -> None:
        form = self.read_form({"csrf", "kind", "acknowledgement"}, 16384)
        if form is None:
            return
        if form["kind"] not in ("preliminary", "final"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            snapshot_id = create_snapshot(self.server.database, form["kind"], form["acknowledgement"].replace("\r\n", "\n"))
        except FinalizeError as error:
            self.redirect("/reports#final-title", "reports", str(error), alert=True)
            return
        item = snapshot(self.server.database, snapshot_id)
        self.redirect("/reports#snaps-title", "reports",
                      f"{item.kind.capitalize()} snapshot {item.id} made: {item.articles} articles, {item.words:,} words.")

    def snapshot_download(self, snapshot_id: int, name: str) -> None:
        try:
            item = snapshot(self.server.database, snapshot_id)
        except LookupError:
            self.respond(HTTPStatus.NOT_FOUND)
            return
        if name == "outlet-table.docx":
            self.download(snapshot_docx(self.server.database, snapshot_id),
                          REPORT_FILES["/reports/outlet-table.docx"][0], f"outlet-table-{item.kind}-snapshot-{item.id}.docx")
        elif name.startswith("research-log"):
            make, kind = (snapshot_log_xlsx, "xlsx") if name.endswith("xlsx") else (snapshot_log_csv, "csv")
            try:
                payload = make(self.server.database, snapshot_id)
            except LookupError as error:
                self.redirect("/reports#snaps-title", "reports", str(error))
                return
            self.download(payload, REPORT_FILES[f"/reports/research-log.{kind}"][0],
                          f"research-log-{item.kind}-snapshot-{item.id}.{kind}")
        else:
            payload, _, _ = corpus_export(self.server.database, snapshot_id)
            self.download(payload, "application/zip", f"corpus-{item.kind}-snapshot-{item.id}.zip")
