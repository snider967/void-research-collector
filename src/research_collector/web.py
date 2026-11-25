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
from datetime import UTC, datetime

from .articles import add_manual_url
from .collection import (
    STATE_TRANSITIONS,
    change_rehearsal_state,
    current_detail,
    process_page,
    start_rehearsal,
)
from .coverage import LIMITATION, STATUS_LABELS, coverage_matrix, route_status_counts
from .database import OPERATIONS, connect, read_foundation
from .permissions import permission_summary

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

    def respond(self, status: HTTPStatus, body: str = "", **headers: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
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
        else:
            self.respond(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self.allowed_host():
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if self.path not in ("/quit", "/collection/demo", "/articles/manual-url"):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        if (
            not self.authenticated()
            or self.headers.get_all("Origin") != [self.server.origin]
            or self.headers.get("Content-Type") != "application/x-www-form-urlencoded"
        ):
            self.respond(HTTPStatus.FORBIDDEN)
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
main {{ max-width:42rem;margin:clamp(2rem,8vw,6rem) auto;padding:0 1.5rem }}
section {{ border-block:1px solid #a3afa8;padding:1rem 0;margin:2rem 0 }}
table {{ border-collapse:collapse;font-size:.92rem }} th, td {{ border-bottom:1px solid #a3afa8;padding:.3rem .5rem;text-align:left;vertical-align:top }}
input, select {{ font:inherit }}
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
{self.sources_panel()}
<form action="/quit" method="post"><input type="hidden" name="csrf" value="{self.server.csrf_key}">
<button type="submit">Quit Research Collector</button></form>
<p>Closing this tab leaves the app running.</p>
</main></body></html>"""
