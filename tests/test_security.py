"""A matrix of request-forgery and header checks over every form route and page. Invented data only.

Every state-changing route must refuse a request that lacks the session cookie,
comes from another origin (or none, or "null"), has the wrong content type or
host, or carries a wrong CSRF token, and must leave the database unchanged.
"""

from hashlib import sha256
from http import HTTPStatus
from urllib.parse import urlencode

from research_collector.web import FORM_POSTS, PAGE_QUERIES, UPLOAD_POSTS

from test_screens import BOUNDARY, COOKIE, ScreenTest, multipart

GOOD_FORM = "application/x-www-form-urlencoded"
GOOD_UPLOAD = f"multipart/form-data; boundary={BOUNDARY}"


class ForgeryMatrixTest(ScreenTest):
    def fingerprint(self):
        return sha256(self.database.read_bytes()).hexdigest()

    def post(self, path, *, cookie=COOKIE, origin="default", content_type=None, body=None):
        upload = path in UPLOAD_POSTS
        if body is None:
            body = (multipart({"csrf": "csrf-token"}, {"file": ("a.csv", b"outlet,url\r\n")}) if upload
                    else urlencode({"csrf": "csrf-token"}).encode())
        headers = {"Content-Type": content_type or (GOOD_UPLOAD if upload else GOOD_FORM),
                   "Content-Length": str(len(body))}
        if cookie:
            headers["Cookie"] = cookie
        if origin == "default":
            headers["Origin"] = self.server.origin
        elif origin is not None:
            headers["Origin"] = origin
        return self.request("POST", path, headers=headers, body=body)[0]

    def test_every_post_route_refuses_forged_requests_and_changes_nothing(self):
        routes = FORM_POSTS + UPLOAD_POSTS
        self.assertGreaterEqual(len(routes), 25)
        before = self.fingerprint()
        cases = {
            "no session cookie": {"cookie": None},
            "wrong session cookie": {"cookie": "rc_test=guess"},
            "no Origin": {"origin": None},
            "Origin null": {"origin": "null"},
            "another site": {"origin": "https://attacker.invalid"},
            "another local port": {"origin": "http://127.0.0.1:1"},
            "localhost name instead of the number": {"origin": "http://localhost:39204"},
            "text/plain body": {"content_type": "text/plain"},
            "JSON body": {"content_type": "application/json"},
        }
        for route in routes:
            for name, change in cases.items():
                with self.subTest(route=route, case=name):
                    self.assertEqual(self.post(route, **change), HTTPStatus.FORBIDDEN)
            with self.subTest(route=route, case="wrong CSRF token"):
                body = (multipart({"csrf": "wrong"}, {"file": ("a.csv", b"outlet,url\r\n")}) if route in UPLOAD_POSTS
                        else urlencode({"csrf": "wrong"}).encode())
                self.assertIn(self.post(route, body=body), (HTTPStatus.FORBIDDEN, HTTPStatus.BAD_REQUEST))
            # A wrong single Host is covered in test_foundation; here a second, rebinding Host header.
            with self.subTest(route=route, case="second Host header"):
                status = self.request("POST", route, headers={
                    "Host": "rebind.invalid:39204", "Cookie": COOKIE, "Origin": self.server.origin,
                    "Content-Type": GOOD_FORM, "Content-Length": "16"}, body=b"csrf=csrf-token")[0]
                self.assertIn(status, (HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN))
        self.assertEqual(self.fingerprint(), before)
        self.server.shutdown.assert_not_called()

    def test_unknown_post_and_other_methods(self):
        self.assertEqual(self.post("/nope"), HTTPStatus.NOT_FOUND)
        for method in ("PUT", "DELETE", "PATCH"):
            status, _ = self.request(method, "/", headers={"Cookie": COOKIE})
            self.assertGreaterEqual(status, 400, method)


class HeaderTest(ScreenTest):
    def test_every_page_sends_the_protective_headers(self):
        for path in list(PAGE_QUERIES) + ["/nope", "/screen/ART-999999"]:
            if path in ("/backups/restore", "/backups/delete"):
                path += "?name=missing.zip"
            status, response = self.request("GET", path, headers={"Cookie": COOKIE})
            head = response.split("\r\n\r\n", 1)[0]
            with self.subTest(path=path, status=status):
                self.assertIn("Cache-Control: no-store", head)
                self.assertIn("X-Content-Type-Options: nosniff", head)
                self.assertIn("Referrer-Policy: same-origin", head)
                self.assertIn("default-src 'none'", head)
                self.assertIn("form-action 'self'", head)
                self.assertIn("frame-ancestors 'none'", head)
                self.assertNotIn("script-src", head)
                self.assertNotIn("<script", response)

    def test_pages_need_the_session_and_the_right_host(self):
        for path in PAGE_QUERIES:
            self.assertEqual(self.request("GET", path)[0], HTTPStatus.FORBIDDEN, path)
            self.assertEqual(self.request("GET", path, headers={"Cookie": "rc_test=guess"})[0], HTTPStatus.FORBIDDEN)

    def test_launch_link_sets_a_strict_session_cookie_and_needs_the_key(self):
        status, response = self.request("GET", "/open?key=bootstrap")
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        cookie = next(line for line in response.split("\r\n") if line.startswith("Set-Cookie:"))
        for part in ("rc_test=session", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(part, cookie)
        for bad in ("/open", "/open?key=", "/open?key=bootstrapX", "/open?key=BOOTSTRAP", "/open?key=bootstrap&x=1"):
            self.assertEqual(self.request("GET", bad)[0], HTTPStatus.FORBIDDEN, bad)

    def test_file_paths_cannot_escape_their_folders(self):
        for path in ("/backups/file/..%2Ffoundation.sqlite3", "/backups/file/../foundation.sqlite3",
                     "/backups/file/%2E%2E%2Ffoundation.sqlite3", "/backups/file/.hidden", "/snapshots/0/corpus.zip",
                     "/snapshots/1/../../foundation.sqlite3", "//attacker.invalid/", "/reports/research-log.csv?x=1"):
            status, response = self.request("GET", path, headers={"Cookie": COOKIE})
            with self.subTest(path=path):
                self.assertIn(status, (HTTPStatus.NOT_FOUND, HTTPStatus.BAD_REQUEST))
                self.assertNotIn("SQLite format", response)
