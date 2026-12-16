from contextlib import closing
import errno
import fcntl
from http import HTTPStatus
from io import BytesIO
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode
from unittest.mock import Mock, patch

from research_collector.collection import current_rehearsal, process_page, start_rehearsal
from research_collector.database import SCHEMA_VERSION, connect, initialize, install_foundation, read_foundation
from research_collector.launcher import launch
from research_collector.live_collection import LiveCollector
from research_collector.web import FoundationHandler, FoundationServer


class FoundationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.database = self.directory / "foundation.sqlite3"
        self.server = SimpleNamespace(
            host="127.0.0.1:39204",
            origin="http://127.0.0.1:39204",
            startup_key="bootstrap",
            session_key="session",
            cookie_name="rc_test",
            csrf_key="csrf-token",
            database=self.database,
            shutdown=Mock(),
            collector=LiveCollector(self.database),
        )

    def test_migration_is_idempotent_and_sources_are_disabled(self):
        initialize(self.database)
        initialize(self.database)
        outlets, article = read_foundation(self.database)
        self.assertEqual(outlets, ["CBC News", "CTV News", "Global News"])
        self.assertEqual(article, ("DEMO-000001", "Synthetic sample article"))
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                connection.execute("SELECT DISTINCT permission_state FROM sources").fetchall(),
                [("disabled",)],
            )

    def test_newer_database_is_not_modified(self):
        with closing(connect(self.database)) as connection:
            connection.execute("PRAGMA user_version = 99")
        with self.assertRaisesRegex(RuntimeError, "Unsupported proof database schema 99"):
            initialize(self.database)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_initial_migration_rolls_back_on_failure(self):
        with closing(connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE sources (sentinel TEXT)")
        with self.assertRaises(sqlite3.OperationalError):
            initialize(self.database)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master").fetchall(), [("sources",)])

    def request(self, method, path, *, host=None, headers=None, body=""):
        wire = f"{method} {path} HTTP/1.1\r\nHost: {host or self.server.host}\r\n"
        for name, value in (headers or {}).items():
            wire += f"{name}: {value}\r\n"
        wire = (wire + "\r\n" + body).encode("utf-8")
        result = BytesIO()

        class InMemoryHandler(FoundationHandler):
            def setup(self):
                self.rfile = BytesIO(wire)
                self.wfile = result

            def finish(self):
                pass

        InMemoryHandler(None, ("127.0.0.1", 1), self.server)
        response = result.getvalue().decode("utf-8")
        status = HTTPStatus(int(response.split()[1]))
        return status, response

    def test_bootstrap_and_authenticated_page_read_database(self):
        initialize(self.database)
        status, response = self.request("GET", "/open?key=bootstrap")
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        cookie = re.search(r"Set-Cookie: (rc_test=session);", response)[1]
        self.assertIn("SameSite=Strict", response)
        status, response = self.request("GET", "/", headers={"Cookie": cookie})
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("Synthetic sample article", response)
        self.assertIn("DEMO-000001", response)
        self.assertIn("Cache-Control: no-store", response)
        self.assertIn("Referrer-Policy: same-origin", response)
        self.assertIn("Content-Security-Policy:", response)

    def test_rejects_wrong_host_and_unauthenticated_requests(self):
        self.assertEqual(self.request("GET", "/", host="example.invalid")[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.request("GET", "/")[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.request("GET", "/open?key=wrong")[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.request("GET", "/open?key=%C3%A9")[0], HTTPStatus.FORBIDDEN)

    def test_null_origin_is_refused(self):
        initialize(self.database)
        self.assertEqual(self.collection_post("start", 0, 0, Origin="null")[0], HTTPStatus.FORBIDDEN)

    def test_quit_checks_origin_session_and_csrf(self):
        headers = {
            "Cookie": "rc_test=session",
            "Origin": self.server.origin,
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": "15",
        }
        body = "csrf=csrf-token"
        self.assertEqual(
            self.request("POST", "/quit", headers={**headers, "Origin": "http://example.invalid"}, body=body)[0],
            HTTPStatus.FORBIDDEN,
        )
        self.assertEqual(
            self.request("POST", "/quit", headers={**headers, "Cookie": "rc_test=wrong"}, body=body)[0],
            HTTPStatus.FORBIDDEN,
        )
        self.assertEqual(
            self.request("POST", "/quit", headers=headers, body="csrf=bad--token")[0], HTTPStatus.FORBIDDEN
        )
        self.server.shutdown.assert_not_called()
        shutdown = threading.Event()
        self.server.shutdown.side_effect = shutdown.set
        self.assertEqual(self.request("POST", "/quit", headers=headers, body=body)[0], HTTPStatus.OK)
        self.assertTrue(shutdown.wait(timeout=2))

    def collection_post(self, action, run, page, **overrides):
        body = urlencode({"csrf": "csrf-token", "action": action, "run": run, "page": page})
        return self.request(
            "POST", "/collection/demo",
            headers={
                "Cookie": "rc_test=session",
                "Origin": self.server.origin,
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(body)),
                **overrides,
            },
            body=body,
        )

    def test_collection_run_resumes_at_saved_checkpoint(self):
        initialize(self.database)
        self.assertEqual(self.collection_post("start", 0, 0)[0], HTTPStatus.SEE_OTHER)
        self.collection_post("start", 0, 0)
        run_id = current_rehearsal(self.database).run_id
        self.collection_post("next", run_id, 0)
        self.collection_post("next", run_id, 0)
        self.collection_post("pause", run_id, 1)
        initialize(self.database)
        self.collection_post("next", run_id, 1)
        self.assertEqual(current_rehearsal(self.database).state, "paused")
        self.assertEqual(current_rehearsal(self.database).checkpoint, 1)
        self.collection_post("resume", run_id, 1)
        self.collection_post("next", run_id, 1)
        run = current_rehearsal(self.database)
        self.assertEqual((run.state, run.checkpoint, run.candidates, run.observations), ("complete", 2, 3, 4))
        self.collection_post("start", 0, 0)
        self.assertEqual(current_rehearsal(self.database), run)
        _, response = self.request("GET", "/collect", headers={"Cookie": "rc_test=session"})
        self.assertIn("Test run complete", response)
        self.assertIn("Pages processed 2 · Candidate URLs 3 · Discovery records 4", response)

    def test_collection_mutation_requires_local_session_and_origin(self):
        initialize(self.database)
        for headers in ({"Cookie": "rc_test=wrong"}, {"Origin": "http://example.invalid"}):
            self.assertEqual(self.collection_post("start", 0, 0, **headers)[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.collection_post("start", 0, 0, **{"Content-Length": "1000"})[0], HTTPStatus.BAD_REQUEST)
        self.assertIsNone(current_rehearsal(self.database))

    def test_collection_can_cancel_paused_run_without_losing_results(self):
        initialize(self.database)
        self.collection_post("start", 0, 0)
        run = current_rehearsal(self.database)
        self.collection_post("next", run.run_id, 0)
        self.collection_post("pause", run.run_id, 1)
        self.collection_post("cancel", run.run_id, 1)
        run = current_rehearsal(self.database)
        self.assertEqual((run.state, run.observations), ("cancelled", 2))

    def test_page_insert_and_checkpoint_roll_back_together(self):
        initialize(self.database)
        start_rehearsal(self.database, 0)
        run = current_rehearsal(self.database)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON collection_jobs
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            process_page(self.database, run.run_id, 0)
        self.assertEqual(current_rehearsal(self.database), run)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("DROP TRIGGER fail_checkpoint")
        process_page(self.database, run.run_id, 0)
        self.assertEqual(current_rehearsal(self.database).observations, 2)

    def manual_link_post(self, source, url, title="", **overrides):
        body = urlencode({"csrf": "csrf-token", "source": source, "url": url, "title": title})
        return self.request(
            "POST", "/articles/manual-url",
            headers={
                "Cookie": "rc_test=session",
                "Origin": self.server.origin,
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(body)),
                **overrides,
            },
            body=body,
        )

    def test_manual_link_form_saves_publisher_and_sample_links(self):
        initialize(self.database)
        self.server.notice = None
        status, _ = self.manual_link_post("global", "https://globalnews.ca/news/1/story/", "A story")
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        _, page = self.request("GET", "/collect", headers={"Cookie": "rc_test=session"})
        self.assertIn("Saved as ART-000001. Its text has not been retrieved.", page)
        self.manual_link_post("synthetic", "https://examples.invalid/story/é", "Café story")
        _, page = self.request("GET", "/collect", headers={"Cookie": "rc_test=session"})
        self.assertIn("Saved as ART-000002", page)
        _, page = self.request("GET", "/collect", headers={"Cookie": "rc_test=session"})
        self.assertNotIn("Saved as ART-000002", page)  # notices show once
        self.manual_link_post("global", "https://example.invalid/not-global/")
        _, page = self.request("GET", "/collect", headers={"Cookie": "rc_test=session"})
        self.assertIn("not on a website for the selected source", page)

    def test_manual_link_form_rejects_bad_requests(self):
        initialize(self.database)
        self.server.notice = None
        self.assertEqual(self.manual_link_post("synthetic", "https://examples.invalid/a", Origin="http://x.invalid")[0],
                         HTTPStatus.FORBIDDEN)
        self.assertEqual(self.manual_link_post("synthetic", "https://examples.invalid/a", **{"Content-Length": "9999"})[0],
                         HTTPStatus.BAD_REQUEST)
        body = urlencode({"csrf": "wrong", "source": "synthetic", "url": "https://examples.invalid/a", "title": ""})
        status, _ = self.request("POST", "/articles/manual-url", headers={
            "Cookie": "rc_test=session", "Origin": self.server.origin,
            "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))}, body=body)
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM articles WHERE origin = 'manual_url'").fetchone()[0], 0)

    def test_home_shows_routes_permissions_and_coverage_limitation(self):
        initialize(self.database)
        self.server.notice = None
        _, page = self.request("GET", "/sources", headers={"Cookie": "rc_test=session"})
        self.assertIn("Sources, permissions and coverage", page)
        self.assertIn("Waiting for guidance", page)
        self.assertIn("Permitted for saving links. Other uses waiting for guidance", page)
        self.assertIn("Not run:", page)
        self.assertIn("does not show that every article", page)
        # Routes are approved now (schema 11); they run only when switched on.
        self.assertNotIn("until route-specific guidance is recorded", page)
        self.assertIn("run only when you turn them on in Collect", page)
        self.assertNotIn("Sample source", page.split("Study sources")[1].split("</section>")[0])

    def test_v1_upgrade_keeps_foundation_records(self):
        with closing(connect(self.database)) as connection, connection:
            install_foundation(connection)
            connection.execute("PRAGMA user_version = 1")
        with closing(connect(self.database)) as connection:
            outlets = [row[0] for row in connection.execute("SELECT display_name FROM sources ORDER BY 1")]
            article = connection.execute("SELECT collection_id, headline FROM articles").fetchone()
        initialize(self.database)
        self.assertEqual(read_foundation(self.database), (outlets, article))
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertIsNone(current_rehearsal(self.database))

    def test_second_launcher_reopens_existing_instance(self):
        url = "http://127.0.0.1:39204/open?key=" + "A" * 43
        (self.directory / "local-endpoint").write_text(url, encoding="ascii")
        open_browser = Mock()
        with (self.directory / "instance.lock").open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            launch(self.directory, open_browser)
        open_browser.assert_called_once_with(url)
        self.assertFalse(self.database.exists())

    def test_server_binds_numeric_loopback_without_hostname_resolution(self):
        endpoint = Mock()
        endpoint.getsockname.return_value = ("127.0.0.1", 39204)
        with (
            patch("socket.socket", return_value=endpoint),
            patch("socket.getfqdn", side_effect=AssertionError("unexpected hostname lookup")),
            FoundationServer(self.database) as server,
        ):
            endpoint.bind.assert_called_once_with(("127.0.0.1", 0))
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertEqual(server.origin, "http://127.0.0.1:39204")

    def test_live_loopback_when_available(self):
        from http.client import HTTPConnection

        initialize(self.database)
        try:
            server = FoundationServer(self.database)
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES) and not os.environ.get("RC_REQUIRE_LOOPBACK"):
                self.skipTest("this workspace disallows TCP loopback")
            raise
        with server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as client:
                    client.request("GET", "/open?key=" + server.startup_key)
                    response = client.getresponse()
                    self.assertEqual(response.status, HTTPStatus.SEE_OTHER)
                    cookie = response.getheader("Set-Cookie").split(";", 1)[0]
                    response.read()
                    client.request("GET", "/", headers={"Cookie": cookie})
                    response = client.getresponse()
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertIn(b"DEMO-000001", response.read())
                    client.request(
                        "POST",
                        "/collection/demo",
                        body=urlencode({"csrf": server.csrf_key, "action": "start", "run": 0, "page": 0}),
                        headers={
                            "Cookie": cookie,
                            "Origin": server.origin,
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                    )
                    response = client.getresponse()
                    self.assertEqual(response.status, HTTPStatus.SEE_OTHER)
                    response.read()
                    self.assertEqual(current_rehearsal(self.database).state, "queued")
                    client.request(
                        "POST",
                        "/quit",
                        body="csrf=" + server.csrf_key,
                        headers={
                            "Cookie": cookie,
                            "Origin": server.origin,
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                    )
                    response = client.getresponse()
                    self.assertEqual(response.status, HTTPStatus.OK)
                    response.read()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
            finally:
                if worker.is_alive():
                    server.shutdown()
                    worker.join(timeout=2)
