"""Bulk link import, reference list upload and retrieval screens. Synthetic data only."""

from contextlib import closing
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode

from research_collector.articles import add_manual_url
from research_collector.database import connect, initialize
from research_collector.live_collection import LiveCollector
from research_collector.link_import import LinkRow, preview_links, save_links
from research_collector.reference import TEMPLATE_COLUMNS
from research_collector.uploads import UploadError, parse_form_data
from research_collector.web import FoundationHandler

BOUNDARY = "----rcTestBoundary7"
COOKIE = "rc_test=session"


def multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes]]) -> bytes:
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value.encode() + b"\r\n"
        )
    for name, (filename, data) in files.items():
        parts.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            "Content-Type: text/csv\r\n\r\n".encode() + data + b"\r\n"
        )
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


def reference_csv(rows: list[dict[str, str]]) -> bytes:
    lines = [",".join(TEMPLATE_COLUMNS)]
    for row in rows:
        lines.append(",".join(row.get(column, "") for column in TEMPLATE_COLUMNS))
    return ("\r\n".join(lines) + "\r\n").encode()


def reference_row(ref_id, url, **values):
    row = {
        "ref_id": ref_id, "outlet": "Global News", "url": url, "headline": "A headline",
        "publication_date": "2024-03-07", "section": "regional", "how_found": "site search",
        "found_on": "2026-11-25", "found_by": "Tester", "expected_eligible": "yes",
        "text_accessible": "yes", "notes": "",
    }
    row.update(values)
    return row


class ScreenTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "screens.sqlite3"
        initialize(self.database)
        self.server = SimpleNamespace(
            host="127.0.0.1:39204", origin="http://127.0.0.1:39204", startup_key="bootstrap",
            session_key="session", cookie_name="rc_test", csrf_key="csrf-token",
            database=self.database, shutdown=Mock(), notice=None, collector=LiveCollector(self.database),
        )

    def request(self, method, path, *, headers=None, body=b""):
        wire = f"{method} {path} HTTP/1.1\r\nHost: {self.server.host}\r\n"
        for name, value in (headers or {}).items():
            wire += f"{name}: {value}\r\n"
        wire = (wire + "\r\n").encode() + body
        result = BytesIO()

        class InMemoryHandler(FoundationHandler):
            def setup(self):
                self.rfile = BytesIO(wire)
                self.wfile = result

            def finish(self):
                pass

        InMemoryHandler(None, ("127.0.0.1", 1), self.server)
        # Downloads are binary; keep their bytes readable without failing the decode.
        response = result.getvalue().decode("utf-8", "surrogateescape")
        return HTTPStatus(int(response.split()[1])), response

    PAGE = "/collect"

    def page(self, path=None):
        status, page = self.request("GET", path or self.PAGE, headers={"Cookie": COOKIE})
        self.assertEqual(status, HTTPStatus.OK)
        return page

    def upload(self, path, fields, files, **headers):
        body = multipart({"csrf": "csrf-token", **fields}, files)
        sent = {
            "Cookie": COOKIE, "Origin": self.server.origin,
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Content-Length": str(len(body)),
        }
        sent.update(headers)
        return self.request("POST", path, headers=sent, body=body)

    def form(self, path, **fields):
        body = urlencode({"csrf": "csrf-token", **fields}).encode()
        return self.request("POST", path, headers={
            "Cookie": COOKIE, "Origin": self.server.origin,
            "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body)),
        }, body=body)

    def count_manual_links(self):
        with closing(connect(self.database)) as connection:
            return connection.execute("SELECT COUNT(*) FROM articles WHERE origin = 'manual_url'").fetchone()[0]


class BulkLinkTest(ScreenTest):
    CSV = (
        "outlet,url,title\r\n"
        "Global News,https://globalnews.ca/news/1/first/,First story\r\n"
        "CBC News,https://www.cbc.ca/news/canada/new-brunswick/second-1.2,\r\n"
        "Global News,https://globalnews.ca/news/1/first/,Same again\r\n"
        "Global News,https://example.invalid/wrong-site/,\r\n"
        "The Daily Nowhere,https://nowhere.invalid/a,\r\n"
        "global,https://globalnews.ca/news/3/already/,\r\n"
    ).encode()

    def test_file_preview_saves_nothing_then_confirm_saves_only_good_rows(self):
        add_manual_url(self.database, "global", "https://globalnews.ca/news/3/already/")
        status, _ = self.upload("/links/preview", {"source": "", "links": ""}, {"file": ("links.csv", self.CSV)})
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        self.assertEqual(self.count_manual_links(), 1)
        page = self.page()
        self.assertIn("Check before saving: links.csv", page)
        self.assertIn("Nothing has been saved yet.", page)
        self.assertIn("Will be saved: 2 · Already saved: 1 · Repeats an earlier line: 1 · Needs fixing: 2", page)
        self.assertIn("not one of the study sources", page)
        self.assertIn("not on a website for the selected source", page)
        self.assertNotIn("ART-000002", page)  # IDs are only given out on save
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)

        self.assertEqual(self.form("/links/confirm", token="stale", action="save")[0], HTTPStatus.SEE_OTHER)
        self.assertIn("That check is out of date. Nothing was saved.", self.page())
        self.assertEqual(self.count_manual_links(), 1)

        self.form("/links/confirm", token=token, action="save")
        page = self.page()
        self.assertIn("Links saved", page)
        self.assertIn("Saved: 2", page)
        self.assertIn("Saved as ART-000002", page)
        self.assertEqual(self.count_manual_links(), 3)
        self.form("/links/confirm", token=token, action="save")  # a repeated click saves nothing more
        self.assertEqual(self.count_manual_links(), 3)

    def test_pasted_links_and_cancel(self):
        links = "https://globalnews.ca/news/9/a/\n\n  https://globalnews.ca/news/9/b/  \nnot a link\n"
        self.upload("/links/preview", {"source": "global", "links": links}, {"file": ("", b"")})
        page = self.page()
        self.assertIn("pasted links for Global News", page)
        self.assertIn("Will be saved: 2 · Needs fixing: 1", page)
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        self.form("/links/confirm", token=token, action="discard")
        self.assertIn("Cancelled. Nothing was saved.", self.page())
        self.assertEqual(self.count_manual_links(), 0)

    def test_unreadable_file_is_explained(self):
        self.upload("/links/preview", {"source": "", "links": ""}, {"file": ("x.csv", b"name,address\r\na,b\r\n")})
        self.assertIn("Missing columns: outlet, url", self.page())
        self.upload("/links/preview", {"source": "", "links": ""}, {"file": ("x.csv", "outlet,url\r\nCBC News,é".encode("latin-1"))})
        self.assertIn("not saved as UTF-8", self.page())

    def test_upload_requires_session_origin_csrf_and_exact_fields(self):
        files = {"file": ("links.csv", self.CSV)}
        fields = {"source": "", "links": ""}
        self.assertEqual(self.upload("/links/preview", fields, files, Origin="http://x.invalid")[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.upload("/links/preview", fields, files, Cookie="rc_test=wrong")[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.upload("/links/preview", fields, files, **{"Content-Type": "text/plain"})[0],
                         HTTPStatus.FORBIDDEN)
        body = multipart({"csrf": "wrong", **fields}, files)
        status, _ = self.request("POST", "/links/preview", headers={
            "Cookie": COOKIE, "Origin": self.server.origin,
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Content-Length": str(len(body))}, body=body)
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        self.assertEqual(self.upload("/links/preview", {**fields, "extra": "x"}, files)[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.upload("/links/preview", fields, files, **{"Content-Length": "99999999"})[0],
                         HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.count_manual_links(), 0)
        self.assertNotIn("Check before saving", self.page())

    def test_preview_matches_save_and_uses_no_ids(self):
        rows = [
            LinkRow(2, "global", "Global News", "https://globalnews.ca/news/5/x/", ""),
            LinkRow(3, "global", "Global News", "https://globalnews.ca/news/5/x/", ""),
            LinkRow(4, "", "Unknown", "https://globalnews.ca/news/5/y/", ""),
        ]
        preview = [o.status for o in preview_links(self.database, rows)]
        preview_again = [o.status for o in preview_links(self.database, rows)]
        saved = save_links(self.database, rows)
        self.assertEqual(preview, preview_again)
        self.assertEqual(preview, [o.status for o in saved])
        self.assertEqual(saved[0].collection_id, "ART-000001")  # previews did not consume IDs

    def test_parser_rejects_repeated_and_unknown_fields(self):
        content_type = f"multipart/form-data; boundary={BOUNDARY}"
        good = multipart({"csrf": "a"}, {"file": ("f.csv", b"x,y\r\n1,2")})
        form = parse_form_data(content_type, good, {"csrf"}, {"file"})
        self.assertEqual(form["file"].data, b"x,y\r\n1,2")
        self.assertEqual(form["file"].filename, "f.csv")
        repeated = good.replace(f"--{BOUNDARY}--".encode(), multipart({"csrf": "b"}, {}).rstrip(b"\r\n"))
        for body in (repeated, multipart({"csrf": "a", "other": "b"}, {"file": ("f", b"")}), multipart({"csrf": "a"}, {}), b"junk"):
            with self.subTest(body=body[:40]), self.assertRaises(UploadError):
                parse_form_data(content_type, body, {"csrf"}, {"file"})
        with self.assertRaises(UploadError):  # a header that is not ASCII is refused, not a server error
            parse_form_data(content_type + "; name=\u00e9", good, {"csrf"}, {"file"})


class ReferenceScreenTest(ScreenTest):
    PAGE = "/reference"

    def test_template_download(self):
        status, response = self.request("GET", "/reference/template.csv", headers={"Cookie": COOKIE})
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("Content-Type: text/csv; charset=utf-8", response)
        self.assertIn('attachment; filename="reference-set-template.csv"', response)
        self.assertIn(",".join(TEMPLATE_COLUMNS), response)
        self.assertEqual(self.request("GET", "/reference/template.csv")[0], HTTPStatus.FORBIDDEN)

    def test_check_shows_problems_counts_and_raw_sensitivity(self):
        data = reference_csv([
            reference_row("R001", "https://globalnews.ca/news/1/one/"),
            reference_row("R002", "https://globalnews.ca/news/2/two/", publication_date="2024"),
            reference_row("R003", "https://globalnews.ca/news/3/three/", expected_eligible="no"),
            reference_row("R004", "https://globalnews.ca/news/4/four/", expected_eligible="unsure"),
            reference_row("R005", "https://www.cbc.ca/news/five-1.5", outlet="CBC News", publication_date="2025-01-02"),
        ])
        status, _ = self.upload("/reference/check", {}, {"file": ("my list.csv", data)})
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        page = self.page()
        self.assertIn("Checked: my list.csv", page)
        self.assertIn("5 rows read · 2 expected to qualify · 1 expected not to qualify", page)
        self.assertIn("1 unsure (counted separately)", page)
        self.assertIn("<td>3</td><td>R002</td><td>publication_date must be written as YYYY-MM-DD", page)
        self.assertIn("has not searched the publishers' websites yet", page)
        self.assertIn("<td>Global News</td><td>2024</td><td>0 of 1</td>", page)
        self.assertIn("<td>CBC News</td><td>2025</td><td>0 of 1</td>", page)
        self.assertIn("0 of 2 (0%). The target is 95% or more across all outlets together.", page)
        self.assertIn("does not keep a copy", page)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM articles WHERE origin = 'manual_url'").fetchone()[0], 0)
        self.page()
        self.assertIn("Checked: my list.csv", self.page())  # results stay until cleared
        self.form("/reference/clear")
        self.assertNotIn("Checked: my list.csv", self.page())

    def test_bad_file_is_explained_and_nothing_loaded(self):
        self.upload("/reference/check", {}, {"file": ("x.csv", b"ref_id,outlet\r\nR1,CBC News\r\n")})
        page = self.page()
        self.assertIn("Missing columns:", page)
        self.assertIn("Nothing was loaded.", page)
        self.upload("/reference/check", {}, {"file": ("", b"")})
        self.assertIn("Choose the reference list file first.", self.page())


class RetrievalScreenTest(ScreenTest):
    SAMPLES = ("school-board", "classroom", "library")

    def retrieval(self, action, source="synthetic"):
        page = self.page()
        section = page.split('id="retrieval"')[1]
        form = section.split(f'value="{source}">')[1]
        job = re.search(r'name="job" value="(\d+)"', form).group(1)
        checkpoint = re.search(r'name="page" value="(\d+)"', form).group(1)
        return self.form("/retrieval", action=action, source=source, job=job, page=checkpoint)

    def section(self):
        return self.page().split('id="retrieval"')[1].split("</section>")[0]

    def test_publisher_sources_are_off_and_sample_source_downloads_one_at_a_time(self):
        for name in self.SAMPLES:
            add_manual_url(self.database, "synthetic", f"https://examples.invalid/story/{name}")
        with closing(connect(self.database)) as connection:
            before = connection.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
        section = self.section()
        self.assertEqual(section.count("Downloading from this source is not approved."), 3)
        self.assertEqual(section.count("Articles: No articles yet"), 3)  # the v0.1.0 demo record is not counted
        self.assertEqual(self.retrieval("start")[1].split("Location: ")[1].split("\r\n")[0], "/collect#retrieval-synthetic")
        self.retrieval("cancel")
        self.assertIn("Not started", section)
        self.assertIn("Waiting to download: 3", section)

        self.assertIn("Cancelled", self.section())
        self.assertEqual(self.retrieval("start")[0], HTTPStatus.SEE_OTHER)
        self.assertIn("Ready for the next article", self.section())
        self.retrieval("next")
        self.assertIn("Text saved: 1", self.section())
        self.retrieval("pause")
        self.assertIn("Paused", self.section())
        self.retrieval("resume")
        self.retrieval("next")
        self.retrieval("next")
        section = self.section()
        self.assertIn("Text saved: 1 · Text saved but incomplete: 1", section)
        self.assertIn("Could not be read, needs you to resolve: 1", section)
        self.retrieval("next")
        self.assertIn("Finished: every waiting article was tried", self.section())
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM articles").fetchone()[0], before)  # none dropped

    def test_repeated_start_and_stale_next_change_nothing(self):
        add_manual_url(self.database, "synthetic", "https://examples.invalid/story/school-board")
        page = self.page().split('id="retrieval"')[1]
        stale = {"action": "start", "source": "synthetic", "job": "0", "page": "0"}
        self.form("/retrieval", **stale)
        self.form("/retrieval", **stale)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM collection_jobs").fetchone()[0], 1)
        self.form("/retrieval", action="next", source="synthetic", job="1", page="0")
        self.form("/retrieval", action="next", source="synthetic", job="1", page="0")  # stale checkpoint
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM collection_jobs").fetchone()[0], "queued")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM article_versions").fetchone()[0], 1)
        self.assertIn("Not started", page)

    def test_publisher_and_bad_requests_are_refused(self):
        self.assertEqual(self.form("/retrieval", action="start", source="global", job="0", page="0")[0],
                         HTTPStatus.SEE_OTHER)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM collection_jobs").fetchone()[0], 0)
        self.assertEqual(self.form("/retrieval", action="explode", source="synthetic", job="0", page="0")[0],
                         HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.form("/retrieval", action="start", source="nowhere", job="0", page="0")[0],
                         HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.form("/retrieval", action="next", source="synthetic", job="-1", page="0")[0],
                         HTTPStatus.BAD_REQUEST)


if __name__ == "__main__":
    unittest.main()
