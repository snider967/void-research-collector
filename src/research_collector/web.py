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
from urllib.parse import parse_qs, urlsplit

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
from .uploads import UploadError, UploadedFile, boundary_of, parse_form_data

MAX_UPLOAD_BYTES = 5_100_000
FORM_POSTS = ("/quit", "/collection/demo", "/articles/manual-url", "/links/confirm", "/reference/clear", "/retrieval")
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
        if path.path == "/" and not path.query:
            self.respond(HTTPStatus.OK, self.home())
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
            "/retrieval": self.post_retrieval,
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
                "<p>The file is larger than 5 MB. Split it into smaller files.</p><p><a href='/'>Return</a></p>",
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
                         '<p>The links could not be checked.</p><p><a href="/#bulk-links">Return</a> and try again.</p>')
            return
        else:
            state["link_preview"] = LinkPreview(token_urlsafe(16), origin, rows, outcomes)
        self.respond(HTTPStatus.SEE_OTHER, Location="/#bulk-links")

    def post_links_confirm(self) -> None:
        form = self.read_form({"csrf", "token", "action"}, 999)
        if form is None:
            return
        state = self.screen_state()
        preview: LinkPreview | None = state.get("link_preview")
        if preview is None or not same_token(form["token"], preview.token) or form["action"] not in ("save", "discard"):
            state["link_notice"] = "That check is out of date. Nothing was saved. Check the links again."
            self.respond(HTTPStatus.SEE_OTHER, Location="/#bulk-links")
            return
        del state["link_preview"]
        if form["action"] == "discard":
            state["link_notice"] = "Cancelled. Nothing was saved."
        else:
            try:
                state["link_saved"] = save_links(self.server.database, preview.rows)
            except sqlite3.Error:
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE,
                             '<p>No links were saved.</p><p><a href="/#bulk-links">Return</a> and try again.</p>')
                return
        self.respond(HTTPStatus.SEE_OTHER, Location="/#bulk-links")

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
                         '<p>The list could not be checked.</p><p><a href="/#reference">Return</a> and try again.</p>')
            return
        else:
            state["reference"] = ReferenceCheck(
                upload.filename or "reference list", load, reference_sensitivity(load.items, found), publisher_found,
            )
        self.respond(HTTPStatus.SEE_OTHER, Location="/#reference")

    def post_reference_clear(self) -> None:
        if self.read_form({"csrf"}, 999) is None:
            return
        state = self.screen_state()
        state.pop("reference", None)
        state.pop("reference_error", None)
        self.respond(HTTPStatus.SEE_OTHER, Location="/#reference")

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
                         '<p>The download change could not be saved.</p><p><a href="/#retrieval">Return</a> and try again.</p>')
            return
        self.respond(HTTPStatus.SEE_OTHER, Location=f"/#retrieval-{route[1]}")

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
                '<p>The link could not be saved.</p><p><a href="/#add-link">Return</a> and try again.</p>',
            )
            return
        self.server.notice = result.message
        self.respond(HTTPStatus.SEE_OTHER, Location="/#add-link")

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
                '<p><a href="/#collection">Return to the collection test</a> and try again.</p>',
            )
            return
        self.respond(HTTPStatus.SEE_OTHER, Location="/#collection")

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
<table><thead><tr><th scope="col">Source</th><th scope="col">Route</th><th scope="col">Access</th>
<th scope="col">Permission</th><th scope="col">Study months searched</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<p>{escape(LIMITATION)}</p></section>"""

    def home(self) -> str:
        outlets, (collection_id, headline) = read_foundation(self.server.database)
        outlet_list = "".join(f"<li>{escape(outlet)}</li>" for outlet in outlets)
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Research Collector</title>
<style>
body {{ background:#f7f6f2;color:#253a32;font:1.05rem/1.6 system-ui,sans-serif;margin:0 }}
main {{ max-width:52rem;margin:clamp(2rem,8vw,6rem) auto;padding:0 1.5rem }}
section {{ border-block:1px solid #a3afa8;padding:1rem 0;margin:2rem 0 }}
table {{ border-collapse:collapse;font-size:.92rem }} th, td {{ border-bottom:1px solid #a3afa8;padding:.3rem .5rem;text-align:left;vertical-align:top }}
input, select, textarea {{ font:inherit }} caption {{ text-align:left;font-weight:600;padding:.3rem 0 }}
.wrap {{ overflow-wrap:anywhere }} button.secondary {{ background:#e4e8e5;color:#253a32 }}
details summary {{ cursor:pointer }}
button {{ background:#35594c;color:white;font:inherit;padding:.55rem 1rem;border:0;border-radius:.3rem;margin:0 .5rem .5rem 0 }}
:focus-visible {{ outline:3px solid #253a32;outline-offset:4px }}
</style></head><body><main>
<h1>Research Collector</h1>
<p>Development build · Synthetic data only</p>
<p>The local database is ready. Publisher collection is disabled in this build.</p>
<section aria-labelledby="sources"><h2 id="sources">Study sources</h2><ul>{outlet_list}</ul>
<p><strong>Test record</strong> {escape(collection_id)} · {escape(headline)}</p></section>
{self.rehearsal_panel()}
{self.manual_link_panel()}
{self.bulk_links_section()}
{self.retrieval_section()}
{self.reference_section()}
{self.sources_panel()}
<form action="/quit" method="post"><input type="hidden" name="csrf" value="{self.server.csrf_key}">
<button type="submit">Quit Research Collector</button></form>
<p>Closing this tab leaves the app running.</p>
</main></body></html>"""
