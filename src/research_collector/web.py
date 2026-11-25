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

from .collection import (
    STATE_TRANSITIONS,
    change_rehearsal_state,
    current_rehearsal,
    process_page,
    start_rehearsal,
)
from .database import read_foundation


def same_token(value: str, token: str) -> bool:
    return value.isascii() and compare_digest(value, token)


class FoundationServer(HTTPServer):
    def __init__(self, database: Path) -> None:
        self.database = database
        self.startup_key = token_urlsafe(32)
        self.session_key = token_urlsafe(32)
        self.cookie_name = "rc_" + token_urlsafe(12)
        self.csrf_key = token_urlsafe(32)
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
        self.send_header("Referrer-Policy", "no-referrer")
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
        if self.path not in ("/quit", "/collection/demo"):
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

    def post_rehearsal(self) -> None:
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or len(lengths[0]) > 3
            or "Transfer-Encoding" in self.headers
        ):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        length = int(lengths[0])
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete form")
            fields = parse_qs(
                body.decode("ascii"), strict_parsing=True, max_num_fields=4
            )
            if set(fields) != {"csrf", "action", "run", "page"}:
                raise ValueError("Invalid form")
            csrf, action, run, page = (
                fields[name][0] for name in ("csrf", "action", "run", "page")
            )
            if any(
                not value.isascii() or not value.isdecimal() or len(value) > 18
                for value in (run, page)
            ):
                raise ValueError("Invalid run")
            run_id, checkpoint = int(run), int(page)
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if not same_token(csrf, self.server.csrf_key):
            self.respond(HTTPStatus.FORBIDDEN)
            return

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
        run = current_rehearsal(self.server.database)
        if run is None:
            status = "<p>No test run yet.</p>"
            actions = (("start", "Start test run"),)
            run_id, checkpoint = 0, 0
        else:
            run_id, checkpoint = run.run_id, run.checkpoint
            label, actions = {
                "queued": (
                    "Ready for next page",
                    (("next", "Process next page"), ("pause", "Pause"), ("cancel", "Cancel")),
                ),
                "paused": ("Paused", (("resume", "Resume"), ("cancel", "Cancel"))),
                "complete": ("Test run complete", (("start", "Start another test run"),)),
                "cancelled": ("Cancelled", (("start", "Start another test run"),)),
            }[run.state]
            status = (
                f"<p><strong>{label}</strong></p>"
                f"<p>Pages processed {checkpoint} · Candidate URLs {run.candidates} · "
                f"Discovery records {run.observations}</p>"
            )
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
button {{ background:#35594c;color:white;font:inherit;padding:.55rem 1rem;border:0;border-radius:.3rem;margin:0 .5rem .5rem 0 }}
:focus-visible {{ outline:3px solid #253a32;outline-offset:4px }}
</style></head><body><main>
<h1>Research Collector</h1>
<p>Development build · Synthetic data only</p>
<p>The local database is ready. Publisher collection is disabled in this build.</p>
<section aria-labelledby="sources"><h2 id="sources">Study sources</h2><ul>{outlet_list}</ul>
<p><strong>Test record</strong> {escape(collection_id)} · {escape(headline)}</p></section>
{self.rehearsal_panel()}
<form action="/quit" method="post"><input type="hidden" name="csrf" value="{self.server.csrf_key}">
<button type="submit">Quit Research Collector</button></form>
<p>Closing this tab leaves the app running.</p>
</main></body></html>"""
