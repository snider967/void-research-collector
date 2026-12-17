"""Backups, Settings, Duplicates, Library, compare, Reports, Help, error pages and accessibility smoke tests.

Every article is invented.
"""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from http import HTTPStatus
import io
import re
import unittest
from unittest.mock import Mock, patch
import zipfile

from research_collector.articles import add_manual_url, import_manual_text
from research_collector.backup import list_backups
from research_collector.database import connect, utc_now
from research_collector.research.assessment import assess_all
from research_collector.research.screening import record_decision
from research_collector.schedule import set_setting, tick

from test_screens import COOKIE, ScreenTest
from test_screening_screens import BOTH, FILLER

PAGES = ("/", "/collect", "/screen", "/duplicates", "/library", "/reports", "/reference", "/sources", "/backups",
         "/settings", "/help", "/help/diagnostics")


class PageTest(ScreenTest):
    def article(self, text=BOTH, headline="Invented story", n=None):
        n = n or len(self.sql("SELECT id FROM articles")) + 1
        cid = add_manual_url(self.database, "synthetic", f"https://examples.invalid/p/{n}", headline).collection_id
        if text:
            import_manual_text(self.database, cid, text, True)
        return cid

    def sql(self, query, *parameters):
        with closing(connect(self.database)) as connection:
            return connection.execute(query, parameters).fetchall()

    def follow(self, response):
        location = response.split("Location: ")[1].split("\r\n")[0]
        return location, self.page(location)

    def get(self, path):
        return self.request("GET", path, headers={"Cookie": COOKIE})


class BackupPageTest(PageTest):
    PAGE = "/backups"

    def test_create_download_restore_and_delete_through_the_page(self):
        self.assertIn("There is no backup yet.", self.page())
        first = self.article()
        _, response = self.form("/backups/create")
        _, page = self.follow(response)
        self.assertIn("Backup made and verified", page)
        [backup] = list_backups(self.database)
        status, response = self.get(f"/backups/file/{backup.name}")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("Content-Type: application/zip", response)
        self.article()
        page = self.page(f"/backups/restore?name={backup.name}")
        self.assertIn("Restoring removes the later work", page)
        self.assertIn("Articles: 1 <strong>(now 2)</strong>", page)
        self.assertEqual(self.form("/backups/restore", name=backup.name, confirm="no")[0], HTTPStatus.BAD_REQUEST)
        _, response = self.form("/backups/restore", name=backup.name, confirm="yes")
        _, page = self.follow(response)
        self.assertIn("Restored the backup made", page)
        self.assertEqual([r[0] for r in self.sql("SELECT collection_id FROM articles WHERE origin != 'foundation_demo'")],
                         [first])
        self.assertIn("Before a restore", page)
        # Only a backup you made can be deleted by hand, after a confirmation page.
        self.assertIn("cannot be undone", self.page(f"/backups/delete?name={backup.name}"))
        _, response = self.form("/backups/delete", name=backup.name, confirm="yes")
        self.assertIn("was deleted", self.follow(response)[1])
        safety = list_backups(self.database)[0].name
        _, response = self.form("/backups/delete", name=safety, confirm="yes")
        self.assertIn("retention rule", self.follow(response)[1])

    def test_bad_names_and_reveal(self):
        for path in ("/backups/file/..%2Fresearch.sqlite3", "/backups/file/nope.zip", "/backups/restore?name=../x.zip",
                     "/backups/restore?name=a&name=b"):
            self.assertEqual(self.get(path)[0], HTTPStatus.NOT_FOUND, path)
        _, response = self.form("/backups/restore", name="../../etc.zip", confirm="yes")
        # A refusal is announced as an alert, not a quiet status line (browser re-run, November 27).
        self.assertRegex(self.follow(response)[1], r"<p role='alert'>Nothing was restored")
        self.server.reveal = Mock()
        _, response = self.form("/backups/reveal")
        self.assertIn("opened in Finder", self.follow(response)[1])
        self.server.reveal.assert_called_once()
        self.assertEqual(self.server.reveal.call_args[0][0].name, "backups")


class SettingsPageTest(PageTest):
    PAGE = "/settings"

    def test_schedule_backup_and_onboarding_settings(self):
        page = self.page()
        self.assertIn('value="manual" checked', page)
        self.assertIn("Policy 713", page)  # the criteria are shown from the stored version
        _, response = self.form("/settings/schedule", schedule="daily", time="07:30")
        _, page = self.follow(response)
        self.assertIn("every day at 07:30", page)
        self.assertIn('value="daily" checked', page)
        _, response = self.form("/settings/schedule", schedule="daily", time="7pm")
        self.assertIn("Nothing was changed", self.follow(response)[1])
        _, response = self.form("/settings/backup", auto_backup="off")
        self.assertIn("Remember to back up yourself", self.follow(response)[1])
        self.assertEqual(self.form("/settings/backup", auto_backup="maybe")[0], HTTPStatus.BAD_REQUEST)
        _, response = self.form("/settings/run-pass")
        self.assertIn("No decisions were made.", self.follow(response)[1])

    def test_overview_keeps_the_catch_up_note_after_a_relaunch(self):
        # Void's 0.5.2 test (V052-2): the note vanished once the app had been opened again.
        now = datetime.now(UTC)
        set_setting(self.database, "schedule", "daily", now - timedelta(minutes=10))
        set_setting(self.database, "schedule_time", (now - timedelta(minutes=5)).astimezone().strftime("%H:%M"),
                    now - timedelta(minutes=10))
        self.assertIn("A scheduled pass is due", self.page("/"))
        self.assertEqual(tick(self.database, now, launch=True).trigger, "catch_up")
        self.server.started_at = utc_now()  # a later launch of the app, after the catch-up ran
        page = self.page("/")
        self.assertIn("A scheduled pass was missed while the app was closed. It ran once when the app opened", page)
        self.assertNotIn("A scheduled pass is due", page)
        self.assertIn("Catch-up after the app was closed", self.page("/settings"))
        self.assertNotIn("routes are off", self.page("/settings"))

    def test_catch_up_note_is_only_for_the_day_it_ran(self):
        from research_collector.app_screens import same_local_day
        now = datetime.now(UTC)
        self.assertTrue(same_local_day(now.isoformat(), now))
        self.assertFalse(same_local_day((now - timedelta(days=1)).isoformat(), now))
        self.assertFalse(same_local_day("not a time", now))

    def test_a_database_error_while_checking_is_explained_in_plain_language(self):
        # Review 2026-12-15: raw SQLite text was shown to the researcher.
        import sqlite3

        with patch("research_collector.web.assess_all", side_effect=sqlite3.OperationalError("disk I/O error")):
            status, page = self.form("/screening/check")
        self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertNotIn("disk I/O error", page)
        self.assertIn("error log", page)
        self.assertTrue(list((self.database.parent / "logs").glob("*")))

    def test_onboarding_steps_follow_the_data_and_can_be_hidden(self):
        page = self.page("/")
        self.assertIn("Getting started · 0 of 6 done", page)
        cid = self.article()
        self.form("/screening/check")
        record_decision(self.database, cid, "initial", "defer")
        self.assertIn("Getting started · 4 of 6 done", self.page("/"))
        _, response = self.form("/settings/onboarding", onboarding="hide")
        location, page = self.follow(response)
        self.assertEqual(location, "/")
        self.assertNotIn("Getting started ·", page)
        self.assertIn("Show the steps again", self.page())


class DuplicatePageTest(PageTest):
    PAGE = "/duplicates"

    def test_review_near_copy_choose_representative_and_split(self):
        self.assertIn("Nothing to review", self.page())
        long_text = "Transgender students in Moncton. " + FILLER * 6
        a = self.article(long_text, "First copy")
        b = self.article(long_text.replace("Tuesday", "Wednesday"), "Second copy")
        self.form("/screening/check")
        page = self.page()
        self.assertIn("Possible copy", page)
        self.assertIn("First copy", page)
        [(candidate,)] = self.sql("SELECT id FROM duplicate_candidates WHERE state = 'proposed'")
        self.assertEqual(self.form("/duplicates/pair", candidate="x", decision="confirm")[0], HTTPStatus.BAD_REQUEST)
        _, response = self.form("/duplicates/pair", candidate=str(candidate), decision="confirm")
        _, page = self.follow(response)
        self.assertIn("Confirmed as duplicates.", page)
        self.assertIn("Choose which copy represents this group", page)  # no confirmed dates yet
        _, response = self.form("/duplicates/representative", article=b)
        _, page = self.follow(response)
        self.assertIn(f"{b} now represents the group.", page)
        _, response = self.form("/duplicates/remove", article=a, note="Different event")
        _, page = self.follow(response)
        self.assertIn(f"{a} was removed from the group.", page)
        self.assertIn("No duplicate groups yet.", page)
        self.assertEqual(self.form("/duplicates/representative", article="../x")[0], HTTPStatus.BAD_REQUEST)


class LibraryAndCompareTest(PageTest):
    PAGE = "/library"

    def test_search_and_filters(self):
        self.article(headline="Moncton story")
        self.article("A story about libraries in Fredericton and some other words. " * 3, "Other story")
        assess_all(self.database)
        page = self.page("/library?q=fredericton&outlet=&year=&state=&term=")
        self.assertIn("1 article found", page)
        self.assertIn("<mark>Fredericton</mark>", page)
        self.assertIn("2 articles found", self.page())
        self.assertIn("Moncton story", self.page("/library?term=transgender"))
        self.assertNotIn("Other story", self.page("/library?term=transgender"))
        self.assertIn("No articles found", self.page("/library?state=included"))
        self.assertIn("2 articles found", self.page("/library?outlet=synthetic"))
        for bad in ("/library?state=nope", "/library?page=0", "/library?outlet=x", "/library?year=20", "/library?other=1"):
            self.assertEqual(self.get(bad)[0], HTTPStatus.NOT_FOUND, bad)
        self.assertNotIn("<script", self.page("/library?q=%3Cscript%3E"))

    def test_links_saved_without_a_title_show_everywhere(self):
        # Pasted links have no title. These pages used to fail with an error for them.
        cid = self.article(text="", headline=None)
        self.article(headline="Moncton story")
        for path in ("/screen?queue=to_check", "/library", "/library?q=examples", f"/screen/{cid}", "/reports",
                     "/duplicates", "/"):
            status, page = self.get(path)
            self.assertEqual(status, HTTPStatus.OK, path)
        self.assertIn("Untitled (no headline saved)", self.page("/screen?queue=to_check"))
        self.assertIn("Untitled (no headline saved)", self.page("/library"))
        self.assertIn("Untitled (no headline saved)", self.page(f"/screen/{cid}"))

    def test_search_reads_only_what_it_needs_and_matches_as_before(self):
        # Non-ASCII case folding uses Python's lower(), as before; excerpts come from the latest revision.
        first = self.article("Élèves à MONCTON parlent de l'École. " * 3, "First")
        import_manual_text(self.database, first, "Une révision sans le mot. " * 3, True)
        for n in range(3):
            self.article(f"Story {n} about Fredericton schools. " * 3, f"Story {n}")
        self.assertIn("No articles found", self.page("/library?q=%C3%A9cole"))  # only the old revision had it
        self.assertIn("1 article found", self.page("/library?q=R%C3%89VISION"))
        page = self.page("/library?q=FREDERICTON")
        self.assertIn("3 articles found", page)
        self.assertEqual(page.count("<mark>Fredericton</mark>"), 3)
        self.assertIn("1 article found", self.page("/library?q=first"))  # headline only, no excerpt mark
        from research_collector import library
        with patch.object(library, "PER_PAGE", 2):
            hits, total = library.search(self.database, library.Filters(q="fredericton"))
            self.assertEqual((len(hits), total), (2, 3))
            hits, total = library.search(self.database, library.Filters(q="fredericton", page=2))
            self.assertEqual((len(hits), total), (1, 3))
            self.assertIn("<mark>Fredericton</mark>", hits[0].excerpt)
            hits, _ = library.search(self.database, library.Filters())
            self.assertTrue(all(hit.excerpt and "<mark>" not in hit.excerpt for hit in hits))

    def test_compare_revisions_and_warning_when_included_version_is_old(self):
        cid = self.article()
        self.form("/screening/check")
        record_decision(self.database, cid, "initial", "include")
        record_decision(self.database, cid, "fulltext", "include")
        import_manual_text(self.database, cid, BOTH.replace("Moncton", "Saint John"), True)
        page = self.page(f"/screen/{cid}")
        self.assertIn("was included using revision 1, but revision 2 was saved later", page)
        self.assertIn("Compare revisions", page)
        page = self.page(f"/screen/{cid}/compare?a=1&b=2")
        self.assertIn("<del>Moncton.</del><ins>Saint John.</ins>", page)
        self.assertIn("1 removed, 2 added", page)
        for bad in (f"/screen/{cid}/compare?a=1&b=9", f"/screen/{cid}/compare?a=x", "/screen/ART-999999/compare",
                    f"/screen/{cid}/compare?c=1"):
            self.assertEqual(self.get(bad)[0], HTTPStatus.NOT_FOUND, bad)

    def test_shortcuts_only_on_the_active_stage(self):
        cid = self.article()
        self.form("/screening/check")
        page = self.page(f"/screen/{cid}")
        self.assertEqual(page.count('accesskey="i"'), 1)
        record_decision(self.database, cid, "initial", "include")
        page = self.page(f"/screen/{cid}")
        self.assertEqual(page.count('accesskey="i"'), 1)
        self.assertIn('value="include" class="success" accesskey="i">Include in study', page)
        help_page = self.page("/help")
        self.assertIn('id="shortcuts"', help_page)
        self.assertIn('id="browsers"', help_page)
        for name in ("Safari", "Firefox", "Google Chrome"):
            self.assertIn(name, help_page)
        self.assertIn("on a Mac (in Safari, Firefox and Chrome alike)", help_page)


class ReportsPageTest(PageTest):
    PAGE = "/reports"

    def test_reports_page_downloads_and_snapshots(self):
        page = self.page()
        self.assertIn("Preliminary.", page)
        self.assertIn("Totals reconcile", page)
        self.assertIn(" disabled>Final snapshot (after the study period ends)", page)
        for path, kind in (("/reports/research-log.csv", "text/csv"), ("/reports/research-log.xlsx", "spreadsheetml"),
                           ("/reports/outlet-table.docx", "wordprocessingml")):
            status, response = self.get(path)
            self.assertEqual(status, HTTPStatus.OK, path)
            self.assertIn(kind, response.split("\r\n\r\n")[0])
            self.assertIn("preliminary", response.split("\r\n\r\n")[0])
        _, response = self.form("/snapshots/create", kind="final", acknowledgement="")
        _, page = self.follow(response)
        self.assertIn("A final snapshot cannot be made yet", page)
        _, response = self.form("/snapshots/create", kind="preliminary", acknowledgement="")
        _, page = self.follow(response)
        self.assertIn("Preliminary snapshot 1 made: 0 articles", page)
        status, response = self.get("/snapshots/1/corpus.zip")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(self.get("/snapshots/2/corpus.zip")[0], HTTPStatus.NOT_FOUND)
        self.assertIn("research-log-preliminary-snapshot-1.xlsx", self.get("/snapshots/1/research-log.xlsx")[1])
        self.assertIn("Collection ID", self.get("/snapshots/1/research-log.csv")[1])
        self.assertEqual(self.form("/snapshots/create", kind="other", acknowledgement="")[0], HTTPStatus.BAD_REQUEST)

    def test_downloads_are_real_files(self):
        self.article()
        _, response = self.request("GET", "/reports/outlet-table.docx", headers={"Cookie": COOKIE})
        # The in-memory test client decodes text; check the payload starts as a ZIP.
        self.assertIn("PK", response.split("\r\n\r\n", 1)[1][:4])


class HelpPageTest(PageTest):
    # Review 2026-12-15, F17 and UI §2: help search, and a diagnostics report with research content left out.
    def test_help_search_shows_only_matching_sections(self):
        page = self.page("/help?q=dark+mode")
        self.assertIn("Colours and dark mode", page)
        self.assertNotIn("Keyboard shortcuts</h2>", page)
        self.assertIn("1 section matches", page)
        self.assertIn('value="dark mode"', page)  # the search keeps what was typed
        self.assertIn("No help section mentions", self.page("/help?q=zzqq"))
        self.assertIn("Keyboard shortcuts</h2>", self.page("/help"))
        self.assertNotIn("<script", self.page("/help?q=%3Cscript%3E"))

    def test_diagnostics_preview_and_download_leave_out_research_content(self):
        cid = self.article(headline="Secret invented headline")
        with closing(connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO screening_notes (article_id, note, recorded_at) "
                               "SELECT id, 'Secret invented note', ? FROM articles WHERE collection_id = ?",
                               (utc_now(), cid))
        page = self.page("/help/diagnostics")
        self.assertIn("Nothing is sent", page)
        self.assertIn("Schema", page)
        self.assertIn("articles: 1", page)
        status, response = self.get("/help/diagnostics.txt")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("research-collector-diagnostics", response)
        for text in (page, response):
            for secret in ("Secret invented", "examples.invalid", str(self.database.parent)):
                self.assertNotIn(secret, text)
        self.assertIn('href="/help/diagnostics"', self.page("/help"))


class ErrorPageTest(PageTest):
    def test_errors_are_full_pages_in_plain_language(self):
        status, page = self.get("/no-such-page")
        self.assertEqual(status, HTTPStatus.NOT_FOUND)
        self.assertIn("<h1>Page not found</h1>", page)
        self.assertIn('aria-label="Main"', page)  # signed in: the sidebar is there
        status, page = self.request("GET", "/")
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        self.assertIn("Open this page from the Research Collector app", page)
        self.assertNotIn('aria-label="Main"', page)  # not signed in: no navigation or data

    def test_unexpected_failure_shows_a_safe_page_and_logs_no_content(self):
        with patch("research_collector.web.FoundationHandler.help_page", side_effect=RuntimeError("secret text")):
            status, page = self.get("/help")
        self.assertEqual(status, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.assertIn("Your saved work is safe", page)
        self.assertNotIn("secret text", page)
        log = (self.database.parent / "logs" / "errors.log").read_text()
        self.assertIn("RuntimeError at", log)
        self.assertNotIn("secret text", log)


VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Structure(HTMLParser):
    """Collects what the accessibility smoke test needs."""

    def __init__(self):
        super().__init__()
        self.h1 = 0
        self.ids = []
        self.labels = set()
        self.controls = []
        self.tabindex = []
        self.buttons = []
        self.in_button = None
        self.lang = None
        self.label_depth = 0
        self.groups = []  # open fieldsets and radiogroups (True) or other elements (False), innermost last
        self.loose_radios = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "html":
            self.lang = attrs.get("lang")
        if tag not in VOID_TAGS:
            self.groups.append(tag == "fieldset" or attrs.get("role") == "radiogroup")
        if tag == "input" and attrs.get("type") == "radio" and not any(self.groups):
            self.loose_radios.append(attrs.get("name"))
        if tag == "h1":
            self.h1 += 1
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "label":
            self.label_depth += 1
            if "for" in attrs:
                self.labels.add(attrs["for"])
        if tag in ("input", "select", "textarea") and attrs.get("type") != "hidden" and "hidden" not in attrs:
            self.controls.append((tag, attrs.get("id"), self.label_depth > 0, attrs.get("name")))
        if "tabindex" in attrs:
            self.tabindex.append(attrs["tabindex"])
        if tag == "button":
            self.in_button = ""

    def handle_endtag(self, tag):
        if tag not in VOID_TAGS and self.groups:
            self.groups.pop()
        if tag == "label":
            self.label_depth -= 1
        if tag == "button" and self.in_button is not None:
            self.buttons.append(self.in_button.strip())
            self.in_button = None

    def handle_data(self, data):
        if self.in_button is not None:
            self.in_button += data


class WordingTest(PageTest):
    def test_no_page_asks_for_pasted_article_text(self):
        # There is no form for pasting article text, so no page may ask for it (review, December 11).
        for path in PAGES:
            page = self.page(path).lower()
            for phrase in ("paste it on", "paste the article", "paste the text"):
                self.assertNotIn(phrase, page, path)


    def test_no_page_says_the_data_is_synthetic(self):
        # Void enters real links and saved pages, so "Synthetic data only" is untrue (review, December 15).
        for path in PAGES:
            page = self.page(path)
            self.assertNotIn("Synthetic data only", page, path)
            self.assertIn("Development build", page, path)

class AccessibilitySmokeTest(PageTest):
    def test_every_page_meets_the_basics(self):
        cid = self.article()
        self.form("/screening/check")
        self.form("/backups/create")
        for path in PAGES + (f"/screen/{cid}", "/screen?queue=to_check"):
            page = self.page(path)
            structure = Structure()
            structure.feed(page.split("\r\n\r\n", 1)[1])
            self.assertEqual(structure.lang, "en", path)
            self.assertEqual(structure.h1, 1, path)
            duplicates = {i for i in structure.ids if structure.ids.count(i) > 1}
            self.assertEqual(duplicates, set(), path)
            for tag, control_id, wrapped, name in structure.controls:
                self.assertTrue(wrapped or control_id in structure.labels, f"{path}: {tag} {name} has no label")
            self.assertTrue(all(value in ("0", "-1") for value in structure.tabindex), path)
            self.assertTrue(all(structure.buttons), f"{path}: a button has no text")
            # Each set of radio buttons needs a group name for screen readers (review, November 27).
            self.assertEqual(structure.loose_radios, [], f"{path}: radio buttons outside a fieldset or radiogroup")
            self.assertIn("Skip to content", page)
            self.assertNotIn("<script", page)
            self.assertNotIn("<img", page)
            keys = re.findall(r'accesskey="(.)"', page)
            self.assertEqual(len(keys), len(set(keys)), f"{path}: repeated shortcut")

    def test_radios_checkboxes_and_file_pickers_show_a_focus_outline(self):
        # The soft ring that text fields get is too faint on these controls, which have no border to recolour.
        from research_collector.layout import STYLE
        rule = re.search(r"([^{}]*):focus-visible\{outline:3px solid var\(--accent\);\s*outline-offset:2px;box-shadow:none\}",
                         STYLE)
        self.assertIsNotNone(rule)
        for kind in ("radio", "checkbox", "file"):
            self.assertIn(f"input[type={kind}]", rule.group(1))
        self.assertGreater(STYLE.index(rule.group(0)), STYLE.index("input:focus,select:focus,textarea:focus{outline:none"))


class MonthsLabelTest(unittest.TestCase):
    def test_one_month_is_singular(self):
        from research_collector.web import months_progress
        self.assertEqual(months_progress({"pass_complete": 47, "not_run": 1}),
                         "Not run: 1 month; Pass complete: 47 months")
