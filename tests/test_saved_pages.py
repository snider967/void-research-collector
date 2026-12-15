"""Import of pages saved from the browser. Every page and article here is invented."""

from contextlib import closing
from http import HTTPStatus
import plistlib

from research_collector.database import connect
from research_collector.permissions import find_route, record_permission
from research_collector.saved_pages import SavedPageError, read_saved_page, read_uploads, save_pages

from test_app_pages import PageTest
from test_screens import BOUNDARY, COOKIE

BODY = " ".join(f"Invented sentence number {n} about a school board meeting in Moncton." for n in range(12))


def html_page(url="https://www.cbc.ca/news/canada/new-brunswick/invented-story-1.100", title="Invented school story",
              published="2024-03-05T14:00:00Z", extra="", charset="utf-8") -> bytes:
    return f"""<!doctype html><html><head><meta charset="{charset}">
<title>Invented school story | CBC News</title>
<link rel="canonical" href="{url}">
<meta property="og:title" content="{title}">
<script type="application/ld+json">{{"@context":"https://schema.org","@type":"NewsArticle",
"headline":"{title}","datePublished":"{published}","author":[{{"@type":"Person","name":"Invented Reporter"}}]}}</script>
<script>var tracking = "not article text";</script></head><body>
<header><nav><a href="/">Home</a> <p>Menu text that is not the article</p></nav></header>
<main><article><h1>{title}</h1><p>{BODY}</p><p>Second paragraph &amp; more invented words.</p>
<aside><p>Related: another story</p></aside>{extra}</article></main>
<footer><p>Footer text that is not the article</p></footer></body></html>""".encode(charset)


def webarchive(data: bytes, url: str) -> bytes:
    return plistlib.dumps({"WebMainResource": {"WebResourceData": data, "WebResourceURL": url,
                                               "WebResourceMIMEType": "text/html",
                                               "WebResourceTextEncodingName": "UTF-8"}},
                          fmt=plistlib.FMT_BINARY)


class ReadSavedPageTest(PageTest):
    def test_html_page_gives_link_headline_date_byline_and_only_article_text(self):
        page = read_saved_page("story.html", html_page())
        self.assertEqual(page.url, "https://www.cbc.ca/news/canada/new-brunswick/invented-story-1.100")
        self.assertEqual(page.title, "Invented school story")
        self.assertEqual(page.published.isoformat(), "2024-03-05")
        self.assertEqual(page.byline, "Invented Reporter")
        self.assertTrue(page.text.startswith("Invented sentence number 0"))
        self.assertIn("Second paragraph & more invented words.", page.text)
        for noise in ("Menu text", "Footer text", "Related:", "tracking"):
            self.assertNotIn(noise, page.text)
        self.assertEqual(page.problems, [])

    def test_safari_web_archive_and_chrome_saved_from_comment(self):
        archive = webarchive(html_page(url=""), "https://globalnews.ca/news/1234/invented/")
        page = read_saved_page("story.webarchive", archive)
        self.assertEqual(page.url, "https://globalnews.ca/news/1234/invented/")
        chrome = b"<!-- saved from url=(0040)https://www.ctvnews.ca/invented-1.2345 -->\n" + html_page(url="").replace(
            b'<link rel="canonical" href="">', b"")
        self.assertEqual(read_saved_page("c.htm", chrome).url, "https://www.ctvnews.ca/invented-1.2345")

    def test_other_encodings_and_missing_details_are_reported_not_guessed(self):
        page = read_saved_page("latin.html", html_page(title="Invented café story", charset="iso-8859-1",
                                                       published="sometime"))
        self.assertEqual(page.title, "Invented café story")
        self.assertIsNone(page.published)
        self.assertIn("No publication date was found; you can add it when screening.", page.problems)
        empty = read_saved_page("empty.html", b"<html><body><p>Too short.</p></body></html>")
        self.assertFalse(empty.ready)
        self.assertIn("Save the page again once the whole article shows", " ".join(empty.problems))

    def test_a_stated_time_gives_the_date_in_the_study_time_zone(self):
        # Review 2026-12-15: 23:30 Atlantic on December 31, 2024 is 03:30 UTC on January 1, 2025.
        pages, _ = read_uploads(self.database, [("late.html", html_page(published="2025-01-01T03:30:00Z"))])
        self.assertEqual(pages[0].published.isoformat(), "2024-12-31")
        pages, _ = read_uploads(self.database, [("local.html", html_page(published="2024-12-31T23:30:00-04:00"))])
        self.assertEqual(pages[0].published.isoformat(), "2024-12-31")
        pages, _ = read_uploads(self.database, [("day.html", html_page(published="2025-01-01"))])
        self.assertEqual(pages[0].published.isoformat(), "2025-01-01")  # a date alone is kept as stated

    def test_unreadable_files_are_refused(self):
        for name, data in (("notes.txt", b"hello"), ("x.webarchive", b"<?xml version='1.0'?><plist/>"),
                           ("y.webarchive", b"bplist00 broken")):
            with self.subTest(name=name), self.assertRaises(SavedPageError):
                read_saved_page(name, data)

    def test_outlet_comes_from_the_link_and_other_sites_are_skipped(self):
        pages, refused = read_uploads(self.database, [
            ("cbc.html", html_page()),
            ("other.html", html_page(url="https://news.example.com/story")),
            ("bad.txt", b"x"),
        ])
        self.assertEqual(len(refused), 1)
        cbc, other = pages
        self.assertEqual((cbc.source_slug, cbc.ready), ("cbc", True))
        self.assertTrue(cbc.text_blocked)  # keeping CBC text is not permitted yet
        self.assertFalse(other.ready)
        self.assertIn("not from CBC News, CTV News or Global News", other.problems[0])
        with self.assertRaises(SavedPageError):
            read_uploads(self.database, [])


class SavedPageImportTest(PageTest):
    PAGE = "/collect"

    def permit_text(self, slug="cbc"):
        with closing(connect(self.database)) as connection, connection:
            record_permission(connection, find_route(connection, slug, "manual-entry"), "text_retention",
                              "permitted", "Test only", "test")

    def send(self, files):
        parts = [f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\ncsrf-token\r\n'.encode()]
        for filename, data in files:
            parts.append(f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="pages"; filename="{filename}"\r\n'
                         "Content-Type: text/html\r\n\r\n".encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()
        return self.request("POST", "/pages/preview", headers={
            "Cookie": COOKIE, "Origin": self.server.origin, "Content-Length": str(len(body)),
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}, body=body)

    def token(self, page):
        return page.split('name="token" value="')[1].split('"')[0]

    def test_preview_then_save_link_text_and_date_when_permitted(self):
        self.permit_text()
        _, response = self.send([("one.html", html_page()), ("two.html", html_page(
            url="https://www.cbc.ca/news/invented-2.200", title="Second invented story"))])
        _, page = self.follow(response)
        self.assertIn("Nothing has been saved yet. 2 of 2 files can be saved", page)
        self.assertIn("Invented school story", page)
        self.assertIn("2024-03-05", page)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM articles WHERE source_slug = 'cbc'"), [(0,)])
        _, response = self.form("/pages/confirm", token=self.token(page), action="save", complete="yes")
        _, page = self.follow(response)
        self.assertIn("Pages saved", page)
        rows = self.sql("""SELECT a.headline, a.published_date, a.published_date_source, v.completeness, v.origin
                           FROM articles a JOIN article_versions v ON v.article_id = a.id
                           WHERE a.source_slug = 'cbc' ORDER BY a.id""")
        self.assertEqual(rows[0], ("Invented school story", "2024-03-05", "extracted", "complete", "manual_text"))
        self.assertEqual(len(rows), 2)
        self.assertNotIn("<html", self.sql("SELECT body_text FROM article_versions")[0][0])  # text only

    def test_text_waits_for_permission_and_unchecked_text_is_incomplete(self):
        _, response = self.send([("one.html", html_page())])
        _, page = self.follow(response)
        self.assertIn("Keeping article text is waiting for permission", page)
        self.assertIn("once you have recorded the decision", page)  # it is addressed to Void, not about them
        self.assertIn("Link only", page)
        self.form("/pages/confirm", token=self.token(page), action="save", complete="no")
        self.assertEqual(self.sql("SELECT headline, published_date FROM articles WHERE source_slug = 'cbc'"),
                         [("Invented school story", "2024-03-05")])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM article_versions v JOIN articles a ON a.id = v.article_id "
                                  "WHERE a.source_slug = 'cbc'"), [(0,)])
        # Importing the same page again once text is permitted adds the text to the same article.
        self.permit_text()
        _, response = self.send([("one.html", html_page())])
        _, page = self.follow(response)
        self.form("/pages/confirm", token=self.token(page), action="save", complete="no")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM articles WHERE source_slug = 'cbc'"), [(1,)])
        self.assertEqual(self.sql("SELECT v.completeness FROM articles a JOIN article_versions v "
                                  "ON v.article_id = a.id WHERE a.source_slug = 'cbc'"), [("incomplete",)])

    def test_researcher_date_is_never_overwritten(self):
        from datetime import date
        from research_collector.research.assessment import set_publication_date
        self.permit_text()
        pages, _ = read_uploads(self.database, [("one.html", html_page())])
        [outcome] = save_pages(self.database, pages, False)
        set_publication_date(self.database, outcome.result.collection_id, date(2024, 3, 4))
        save_pages(self.database, pages, False)
        self.assertEqual(self.sql("SELECT published_date, published_date_source FROM articles WHERE collection_id = ?",
                                  outcome.result.collection_id), [("2024-03-04", "researcher")])

    def test_the_byline_is_kept_and_appears_in_the_research_log(self):
        # Review 2026-12-15, TECH §6: the research log gives author, discovery runs and errors.
        import csv, io
        from research_collector.reports import log_csv
        self.permit_text()
        pages, _ = read_uploads(self.database, [("one.html", html_page())])
        [outcome] = save_pages(self.database, pages, False)
        rows = list(csv.DictReader(io.StringIO(log_csv(self.database).decode("utf-8-sig"))))
        [row] = [r for r in rows if r["Collection ID"] == outcome.result.collection_id]
        self.assertEqual(row["Author"], "Invented Reporter")
        self.assertEqual(row["Discovery runs"], "")  # saved by hand, not found by a discovery run
        self.assertIn("Retrieval problem", row)

    def test_a_date_guessed_from_the_page_is_saved_as_a_hint(self):
        # Review 2026-12-15: a generic date tag is a hint, never a confirmed date (TECH §5).
        self.permit_text()
        guessed = html_page(published="", extra='<p><time datetime="2024-03-05">March 5</time></p>')
        pages, _ = read_uploads(self.database, [("one.html", guessed)])
        self.assertEqual(pages[0].published.isoformat(), "2024-03-05")
        self.assertTrue(any("check it" in problem for problem in pages[0].problems))
        [outcome] = save_pages(self.database, pages, False)
        self.assertEqual(self.sql("SELECT published_date, published_date_source FROM articles WHERE collection_id = ?",
                                  outcome.result.collection_id), [("2024-03-05", "hint")])

    def test_a_future_date_on_a_page_is_not_used(self):
        pages, _ = read_uploads(self.database, [("one.html", html_page(published="2099-01-01T12:00:00Z"))])
        self.assertIsNone(pages[0].published)
        self.assertTrue(any("in the future" in problem for problem in pages[0].problems))

    def test_a_page_is_saved_whole_or_not_at_all(self):
        # Review 2026-12-11 item 11: link, text and date were three transactions, so a failure left part saved.
        import sqlite3
        from unittest.mock import patch

        self.permit_text()
        pages, _ = read_uploads(self.database, [("one.html", html_page())])
        with patch("research_collector.research.assessment.refresh_group_of",
                   side_effect=sqlite3.OperationalError("disk I/O error")), self.assertRaises(sqlite3.OperationalError):
            save_pages(self.database, pages, True)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM articles WHERE source_slug = 'cbc'"), [(0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM article_versions"), [(0,)])

    def test_cancel_stale_token_and_nothing_chosen(self):
        _, response = self.send([("one.html", html_page())])
        _, page = self.follow(response)
        _, response = self.form("/pages/confirm", token="old", action="save", complete="no")
        self.assertIn("That check is out of date. Nothing was saved.", self.follow(response)[1])
        _, response = self.send([("one.html", html_page())])
        _, page = self.follow(response)
        _, response = self.form("/pages/confirm", token=self.token(page), action="discard", complete="no")
        self.assertIn("Cancelled. Nothing was saved.", self.follow(response)[1])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM articles WHERE source_slug = 'cbc'"), [(0,)])
        _, response = self.send([("", b"")])
        self.assertIn("Choose one or more saved pages first. Nothing was saved.", self.follow(response)[1])

    def test_too_many_files_is_refused(self):
        status, _ = self.send([(f"{n}.html", b"<p>x</p>") for n in range(51)])
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)
