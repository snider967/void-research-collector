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

from contextlib import closing
from datetime import UTC, date, datetime

from .adapters import sample_retrieval
from .articles import add_manual_url
from .collection import (
    STATE_TRANSITIONS,
    change_rehearsal_state,
    current_detail,
    process_page,
    start_rehearsal,
)
from .coverage import LIMITATION, STATUS_LABELS, coverage_matrix, route_status_counts
from .coverage import reference_sensitivity
from .database import OPERATIONS, connect, read_foundation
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
from .layout import page as app_page
from .research.assessment import assess_all, assess_article, set_publication_date
from .research.duplicates import detect_duplicates
from .research.screening import record_decision, save_note, undo as undo_decision
from .research.workspace import QUEUES, article_view, queue_order, queue_rows
from .screening_screens import article_href, article_page_body, queue_page_body
from .uploads import UploadError, UploadedFile, boundary_of, parse_form_data

MAX_UPLOAD_BYTES = 5_100_000
FORM_POSTS = (
    "/quit", "/collection/demo", "/articles/manual-url", "/links/confirm", "/reference/clear", "/retrieval",
    "/screening/check", "/screening/decision", "/screening/undo", "/screening/note", "/screening/date",
)
ARTICLE_PATH = re.compile(r"/screen/([A-Z]{2,5}-[0-9]{6})")
UPLOAD_POSTS = ("/links/preview", "/reference/check")
# Offline adapters by (source, route). Publisher routes have none in this build.
RETRIEVAL_ADAPTERS = {("synthetic", "sample-articles"): sample_retrieval}

OPERATION_LABELS = {
    "discovery": "finding links", "retrieval": "downloading", "metadata_retention": "saving links",
    "text_retention": "keeping text", "html_retention": "keeping web pages", "export": "export",
    "backup": "backup",
}
PERMISSION_LABELS = {"permitted": "Permitted", "unknown": "Waiting for guidance", "denied": "Not permitted"}


def same_token(value: str, token: str) -> bool:
    return value.isascii() and compare_digest(value, token)


class FoundationServer(HTTPServer):
    def __init__(self, database: Path) -> None:
        self.database = database
        self.startup_key = token_urlsafe(32)
        self.session_key = token_urlsafe(32)
        self.cookie_name = "rc_" + token_urlsafe(12)
        self.csrf_key = token_urlsafe(32)
        self.notice: str | None = None
        super().__init__(("127.0.0.1", 0), FoundationHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def server_bind(self) -> None:
        # The service binds to a numeric loopback address, so startup needs no hostname lookup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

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
        self, status: HTTPStatus, body: str = "", content_type: str = "text/html; charset=utf-8", **headers: str,
    ) -> None:
        payload = body.encode("utf-8")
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
        query = parse_qs(path.query, keep_blank_values=True) if path.query else {}
        queue = query.get("queue", [""])[0]
        if set(query) - {"queue"} or any(len(v) != 1 for v in query.values()) or (queue and queue not in QUEUES):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        pages = {
            "/": self.overview_page, "/collect": self.collect_page, "/reference": self.reference_page,
            "/sources": self.sources_page,
        }
        article = ARTICLE_PATH.fullmatch(path.path)
        if path.path in pages and not path.query:
            self.respond(HTTPStatus.OK, pages[path.path]())
        elif path.path == "/screen":
            self.respond(HTTPStatus.OK, self.screen_page(queue or "initial"))
        elif article:
            body = self.article_page(article.group(1), queue)
            if body is None:
                self.respond(HTTPStatus.NOT_FOUND, "<p>That article was not found.</p><p><a href='/screen'>Back to screening</a></p>")
            else:
                self.respond(HTTPStatus.OK, body)
        elif path.path == "/reference/template.csv" and not path.query:
            self.respond(
                HTTPStatus.OK, template_csv(), "text/csv; charset=utf-8",
                **{"Content-Disposition": 'attachment; filename="reference-set-template.csv"'},
            )
        else:
            self.respond(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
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
            "/reference/check": self.post_reference_check, "/reference/clear": self.post_reference_clear,
            "/retrieval": self.post_retrieval, "/screening/check": self.post_screening_check,
            "/screening/decision": self.post_screening_decision, "/screening/undo": self.post_screening_undo,
            "/screening/note": self.post_screening_note, "/screening/date": self.post_screening_date,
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

    def read_upload(self, text_fields: set[str], file_fields: set[str]) -> dict | None:
        """Read one multipart body from the app's own form, or respond with an error and return None."""
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
            or len(lengths[0]) > len(str(MAX_UPLOAD_BYTES)) or "Transfer-Encoding" in self.headers
        ):
            self.respond(HTTPStatus.BAD_REQUEST)
            return None
        length = int(lengths[0])
        if length > MAX_UPLOAD_BYTES:
            self.respond(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "<p>The file is larger than 5 MB. Split it into smaller files.</p><p><a href='/collect'>Return</a></p>",
            )
            return None
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise UploadError("incomplete body")
            form = parse_form_data(self.headers["Content-Type"], body, text_fields | {"csrf"}, file_fields)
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
            elif action in STATE_TRANSITIONS:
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
                "; ".join(f"{STATUS_LABELS[status]}: {count} months" for status, count in sorted(months.items()))
                if months else ("Sample only, not counted" if slug == "synthetic" else "Not a discovery route")
            )
            rows.append(
                f"<tr><td>{escape(name)}</td><td>{escape(description)}</td>"
                f"<td>{'Internet' if network == 'public_internet' else 'Offline'}</td>"
                f"<td>{permission}</td><td>{escape(progress)}</td></tr>"
            )
        return f"""<section id="sources-routes" aria-labelledby="routes-title">
<h2 id="routes-title">Sources, permissions and coverage</h2>
<p>Internet routes stay off in this build until route-specific guidance is recorded.</p>
<div class='table-wrap'><table><thead><tr><th scope="col">Source</th><th scope="col">Route</th><th scope="col">Access</th>
<th scope="col">Permission</th><th scope="col">Study months searched</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<p>{escape(LIMITATION)}</p></section>"""

    def shell(self, title: str, active: str, body: str, **extra) -> str:
        try:
            rows = queue_rows(self.server.database)
        except sqlite3.Error:
            rows = []
        waiting = sum(1 for row in rows if row.queue in ("initial", "fulltext"))
        return app_page(title=title, active=active, csrf=self.server.csrf_key, body=body,
                        counts={"screen": waiting}, **extra)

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
            ("Initial screening", count("initial", "initial_deferred"),
             f"{count('to_check')} not checked yet" if count("to_check") else "Waiting for a decision",
             "/screen?queue=to_check" if count("to_check") and not count("initial") else "/screen?queue=initial"),
            ("Full-text screening", count("fulltext", "fulltext_deferred"), "Waiting for a decision", "/screen?queue=fulltext"),
            ("Included", count("included"), "With a research ID", "/screen?queue=included"),
        )
        cards = "".join(
            f'<a class="stat" href="{href}"><div class="label">{escape(label)}</div><div class="value">{value}</div>'
            f'<div class="hint">{escape(hint)}</div></a>'
            for label, value, hint, href in stats
        )
        body = f"""<div class="banner"><strong>Publisher downloading is off.</strong> It stays off until the copyright librarian's
guidance is recorded. You can save links you find yourself and practise with the sample source.</div>
<div class="grid stats">{cards}</div>
<div class="grid two">
<section aria-labelledby="start-title"><h2 id="start-title">What you can do now</h2>
<ul class="plain">
<li><a href="/collect#add-link">Save an article link</a><br><span class="muted small">One at a time, or many from a file.</span></li>
<li><a href="/screen">Screen articles</a><br><span class="muted small">Initial and full-text decisions, with undo.</span></li>
<li><a href="/reference">Check your reference list</a><br><span class="muted small">Make sure the list is ready for the coverage check.</span></li>
</ul></section>
{self.study_sources_card()}</div>
<p class="muted small">The local database is ready. Publisher collection is disabled in this build.</p>"""
        return self.shell("Overview", "overview", body, subtitle="Development build · Synthetic data only")

    def collect_page(self) -> str:
        body = (self.manual_link_panel() + self.bulk_links_section() + self.retrieval_section()
                + self.rehearsal_panel())
        return self.shell("Collect", "collect", body, subtitle="Save article links and download text where it is permitted.")

    def reference_page(self) -> str:
        return self.shell("Reference list", "reference", self.reference_section(),
                          subtitle="Your own list of articles, used to measure how well the search finds them.")

    def sources_page(self) -> str:
        return self.shell("Sources", "sources", self.study_sources_card() + self.sources_panel(),
                          subtitle="What each route may do, and how much of the study period it has searched.")

    def screen_page(self, queue: str) -> str:
        body = queue_page_body(self.server.csrf_key, queue_rows(self.server.database), queue,
                               self.screen_state().pop("screen_notice", None))
        return self.shell("Screen", "screen", body, subtitle="Two stages: initial screening, then full text.")

    def article_page(self, collection_id: str, queue: str) -> str | None:
        try:
            view = article_view(self.server.database, collection_id)
        except LookupError:
            return None
        queue = queue or view.queue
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
        except (sqlite3.Error, RuntimeError) as error:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                         f"<p>The articles could not be checked. {escape(str(error))}</p><p><a href='/screen'>Return</a></p>")
            return
        new = sum(1 for r in results if r.created)
        message = f"Checked {len(results)} article{'' if len(results) == 1 else 's'}; {new} had new results."
        if report.exact_grouped:
            message += f" {report.exact_grouped} exact cop{'y was' if report.exact_grouped == 1 else 'ies were'} grouped."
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
        self.back_to_article(form, result.message)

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
        except (sqlite3.Error, RuntimeError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "<p>The date was not saved.</p><p><a href='/screen'>Return</a></p>")
            return
        self.back_to_article(form, ("Publication date saved" if value else "Publication date cleared")
                             + " and the article was checked again.")
