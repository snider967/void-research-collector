"""Research log, Word and Excel files, reconciliation, snapshots, corpus export and the schedule.

Every article is invented. Publisher-labelled articles use test-only permission
records inside a temporary database, so no real permission is implied.
"""

from contextlib import closing
import csv
from datetime import UTC, date, datetime, timedelta
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
import xml.dom.minidom
import zipfile

from research_collector.articles import add_manual_url, import_manual_text
from research_collector.backup import create_backup
from research_collector.database import connect, initialize
from research_collector.finalize import (
    FinalizeError, can_finalize, corpus_export, create_snapshot, final_checks, snapshot_docx, snapshot_outlets,
)
from research_collector.office import safe_cell, to_csv, to_docx, to_xlsx
from research_collector.permissions import find_route, record_permission
from research_collector.reports import current_docx, current_totals, log_csv, log_xlsx, research_log
from research_collector.research import counting
from research_collector.research.assessment import assess_all, set_publication_date
from research_collector.research.screening import record_decision
from research_collector.schedule import last_due, passes, run_pass, set_setting, settings, status, tick

TEXT = ("Transgender students and their teachers met with the school board in Moncton on Tuesday. "
        "The province said the change would take effect this fall, and parents asked for more information. ")


def allow_text(database, slug, *operations):
    with closing(connect(database)) as connection, connection:
        route = find_route(connection, slug, "manual-entry")
        for operation in operations:
            record_permission(connection, route, operation, "permitted", "test only", "synthetic test")


class ReportTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "research.sqlite3"
        initialize(self.database)
        allow_text(self.database, "cbc", "text_retention")
        allow_text(self.database, "ctv", "text_retention", "export")
        self.serial = 0

    def article(self, slug="cbc", text=TEXT * 3, include=True, headline="Invented story"):
        self.serial += 1
        host = {"cbc": "https://www.cbc.ca/news/canada/new-brunswick/x-1.", "ctv": "https://atlantic.ctvnews.ca/x-",
                "synthetic": "https://examples.invalid/r/"}[slug]
        cid = add_manual_url(self.database, slug, f"{host}{self.serial}", headline).collection_id
        self.assertEqual(import_manual_text(self.database, cid, text, True).status, "added")
        set_publication_date(self.database, cid, date(2024, 5, self.serial))
        assess_all(self.database)
        if include:
            record_decision(self.database, cid, "initial", "include")
            self.assertEqual(record_decision(self.database, cid, "fulltext", "include").status, "recorded")
        return cid

    def test_a_screening_problem_means_the_totals_do_not_reconcile(self):
        with patch("research_collector.reports.included_totals", return_value=([], ["Two copies are included."])):
            totals = current_totals(self.database)
        self.assertFalse(totals.reconciled)
        self.assertIn("Two copies are included.", totals.problems)

    def test_totals_reconcile_and_samples_never_count(self):
        self.article("cbc")
        self.article("ctv", TEXT * 2)
        self.article("synthetic")
        excluded = self.article("cbc", include=False)
        record_decision(self.database, excluded, "initial", "exclude", "not_nb_focus")
        totals = current_totals(self.database)
        self.assertTrue(totals.reconciled)
        self.assertEqual(totals.problems, [])
        self.assertEqual({name: (a, w) for name, a, w in totals.outlets}, {
            "CBC News": (1, counting.count_words(TEXT * 3)), "CTV News": (1, counting.count_words(TEXT * 2)),
            "Global News": (0, 0)})
        self.assertEqual(totals.samples_included, 1)
        log = research_log(self.database)
        self.assertEqual(len(log), 4)
        self.assertEqual([row.research_id for row in log if row.research_id], ["NB-000001", "NB-000002", "NB-000003"])
        self.assertEqual(log[3].initial_reason, "No New Brunswick focus")

    def test_csv_guards_against_formulas_and_round_trips(self):
        self.article("cbc", headline="=HYPERLINK(\"x\") story")
        rows = list(csv.reader(io.StringIO(log_csv(self.database).decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "Collection ID")
        self.assertEqual(rows[1][4], "'=HYPERLINK(\"x\") story")
        self.assertEqual(safe_cell("@x"), "'@x")
        self.assertEqual(safe_cell("plain"), "plain")
        self.assertEqual(to_csv(["a"], [[-5]]).decode("utf-8-sig"), "a\r\n-5\r\n")  # numbers stay numbers

    def test_xlsx_and_docx_are_well_formed_and_hold_the_totals(self):
        self.article("cbc")
        workbook = zipfile.ZipFile(io.BytesIO(log_xlsx(self.database)))
        for name in workbook.namelist():
            xml.dom.minidom.parseString(workbook.read(name))
        sheets = workbook.read("xl/workbook.xml").decode()
        for title in ("All articles", "Included", "Excluded", "Totals", "About"):
            self.assertIn(f'name="{title}"', sheets)
        self.assertIn("PRELIMINARY", workbook.read("xl/worksheets/sheet5.xml").decode())
        document = zipfile.ZipFile(io.BytesIO(current_docx(self.database)))
        body = document.read("word/document.xml").decode()
        xml.dom.minidom.parseString(body)
        self.assertIn("PRELIMINARY", body)
        self.assertIn(">CBC<", body)
        self.assertIn(f">{counting.count_words(TEXT * 3):,}<", body)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT format, label FROM export_history ORDER BY id").fetchall(),
                             [("research-log.xlsx", "preliminary"), ("outlet-table.docx", "preliminary")])

    def test_office_writers_with_awkward_text(self):
        payload = to_xlsx([("A/B: sheet [1]", [["h"], ["bad \x01 char & <tag>"], [3]], None)])
        archive = zipfile.ZipFile(io.BytesIO(payload))
        sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        xml.dom.minidom.parseString(sheet)
        self.assertIn("bad  char &amp; &lt;tag&gt;", sheet)
        self.assertIn("<v>3</v>", sheet)
        docx = zipfile.ZipFile(io.BytesIO(to_docx("T", ["p"], ["x"], [["<y>"]], [])))
        xml.dom.minidom.parseString(docx.read("word/document.xml"))

    def test_checks_read_the_data_and_block_a_final_snapshot(self):
        cid = self.article("cbc")
        pending = self.article("cbc", include=False)
        before_end = final_checks(self.database, today=date(2026, 11, 26))
        state = {c.key: c.ok for c in before_end}
        self.assertEqual(state, {"period": False, "collection": False, "checked": True, "screening": False,
                                 "duplicates": True, "unavailable": True, "reconciliation": True, "backup": False})
        with self.assertRaisesRegex(FinalizeError, "study period has ended"):
            create_snapshot(self.database, "final", "x" * 30, today=date(2026, 11, 26))
        record_decision(self.database, pending, "initial", "exclude", "not_nb_focus")
        create_backup(self.database)
        after_end = final_checks(self.database, today=date(2027, 1, 5))
        ok, reasons = can_finalize(after_end, "")
        self.assertFalse(ok)
        self.assertIn("acknowledgement", reasons[-1])
        snapshot_id = create_snapshot(self.database, "final", "Coverage limits: publisher routes were off.",
                                      today=date(2027, 1, 5))
        self.assertEqual(snapshot_outlets(self.database, snapshot_id)[0][:2], ("CBC News", 1))
        body = zipfile.ZipFile(io.BytesIO(snapshot_docx(self.database, snapshot_id))).read("word/document.xml").decode()
        self.assertIn("FINAL", body)
        # Snapshots never change: later decisions do not alter this one.
        record_decision(self.database, cid, "fulltext", "exclude", "other", "Test change")
        self.assertEqual(snapshot_outlets(self.database, snapshot_id)[0][:2], ("CBC News", 1))
        with closing(connect(self.database)) as connection, self.assertRaises(Exception):
            connection.execute("UPDATE corpus_snapshots SET article_total = 9")

    def test_a_snapshot_keeps_its_own_research_log(self):
        # Review 2026-12-15, F09: the log must match the snapshot's corpus, not today's live data.
        from research_collector.finalize import snapshot_log_csv, snapshot_log_xlsx

        cid = self.article("cbc")
        snapshot_id = create_snapshot(self.database, "preliminary", today=date(2026, 11, 26))
        record_decision(self.database, cid, "fulltext", "exclude", "other", "Test change")
        rows = list(csv.reader(io.StringIO(snapshot_log_csv(self.database, snapshot_id).decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "Collection ID")
        [row] = [r for r in rows[1:] if r[0] == cid]
        self.assertEqual(row[15], "Included")  # as it was when the snapshot was made
        live = list(csv.reader(io.StringIO(log_csv(self.database).decode("utf-8-sig"))))
        self.assertEqual([r for r in live[1:] if r[0] == cid][0][15], "Excluded")
        workbook = zipfile.ZipFile(io.BytesIO(snapshot_log_xlsx(self.database, snapshot_id)))
        self.assertIn(f"snapshot {snapshot_id}", workbook.read("xl/sharedStrings.xml").decode()
                      if "xl/sharedStrings.xml" in workbook.namelist() else
                      "".join(workbook.read(n).decode() for n in workbook.namelist() if n.startswith("xl/worksheets")))
        with closing(connect(self.database)) as connection, self.assertRaises(Exception):
            connection.execute("DELETE FROM snapshot_logs")

    def test_a_check_made_before_the_text_changed_does_not_count(self):
        cid = self.article("cbc", include=False)
        checked = lambda: {c.key: c for c in final_checks(self.database, today=date(2027, 1, 5))}["checked"]
        self.assertTrue(checked().ok)
        import_manual_text(self.database, cid, TEXT * 4, True)
        stale = checked()
        self.assertFalse(stale.ok)
        self.assertIn("changed since", stale.detail)
        assess_all(self.database)
        self.assertTrue(checked().ok)

    def test_a_check_clears_when_an_article_goes_back_to_an_earlier_state(self):
        # Review 2026-12-15: a check matching an older state was reused, not made current,
        # so the article stayed "changed since checked" for ever.
        cid = self.article("cbc", include=False)
        checked = lambda: {c.key: c for c in final_checks(self.database, today=date(2027, 1, 5))}["checked"]
        set_publication_date(self.database, cid, date(2024, 6, 1))
        assess_all(self.database)
        self.assertTrue(checked().ok)
        set_publication_date(self.database, cid, date(2024, 5, 1))  # the date it was first checked with
        self.assertFalse(checked().ok)
        assess_all(self.database)
        self.assertTrue(checked().ok)

    def test_a_duplicate_group_without_a_representative_blocks_finalizing(self):
        # Review 2026-12-15: a group whose dates tie has no representative and must not pass.
        from research_collector.research.duplicates import detect_duplicates, set_representative

        first = self.article("cbc", include=False)
        second = self.article("ctv", include=False)
        for cid in (first, second):
            set_publication_date(self.database, cid, date(2024, 5, 1))
        assess_all(self.database)
        self.assertEqual(len(detect_duplicates(self.database).needs_decision), 1)
        duplicates = lambda: {c.key: c for c in final_checks(self.database, today=date(2027, 1, 5))}["duplicates"]
        self.assertFalse(duplicates().ok)
        self.assertIn("representative", duplicates().detail)
        set_representative(self.database, first)
        self.assertTrue(duplicates().ok)

    def test_preliminary_snapshot_any_time_and_corpus_export_obeys_permissions(self):
        self.article("cbc")  # text kept, export not permitted
        self.article("ctv")  # text kept and export permitted
        snapshot_id = create_snapshot(self.database, "preliminary", today=date(2026, 11, 26))
        payload, exported, restricted = corpus_export(self.database, snapshot_id)
        self.assertEqual((exported, restricted), (1, 1))
        archive = zipfile.ZipFile(io.BytesIO(payload))
        names = sorted(name.split("/", 1)[1] for name in archive.namelist())
        self.assertEqual(names, ["NB-000002.txt", "README.txt", "metadata.csv"])
        meta = archive.read(f"corpus-snapshot-{snapshot_id}/metadata.csv").decode("utf-8-sig")
        self.assertIn("No: export not permitted for this route", meta)
        self.assertIn("PRELIMINARY", archive.read(f"corpus-snapshot-{snapshot_id}/README.txt").decode())


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "research.sqlite3"
        initialize(self.database)

    def test_manual_is_the_default_and_nothing_runs(self):
        self.assertEqual(settings(self.database)["schedule"], "manual")
        self.assertIsNone(tick(self.database, datetime(2026, 11, 26, 15, tzinfo=UTC)))
        self.assertEqual(passes(self.database), [])

    def test_missed_pass_catches_up_once_on_launch(self):
        enabled = datetime(2026, 11, 20, 8, tzinfo=UTC)
        set_setting(self.database, "schedule_time", "09:00", enabled)
        set_setting(self.database, "schedule", "daily", enabled)
        later = datetime(2026, 11, 26, 18, tzinfo=UTC)  # several days later
        self.assertIsNotNone(status(self.database, later).missed)
        result = tick(self.database, later, launch=True)
        self.assertEqual((result.trigger, result.outcome), ("catch_up", "complete"))
        self.assertIn("No decisions were made.", result.summary)
        # Only one catch-up, however many days were missed.
        self.assertIsNone(tick(self.database, later + timedelta(minutes=1)))
        self.assertEqual(len(passes(self.database)), 1)

    def test_due_while_open_runs_as_scheduled(self):
        enabled = datetime(2026, 11, 20, 8, tzinfo=UTC)
        set_setting(self.database, "schedule", "daily", enabled)
        due = last_due(datetime(2026, 11, 26, 18, tzinfo=UTC), "09:00")
        result = tick(self.database, due + timedelta(seconds=30))
        self.assertEqual(result.trigger, "scheduled")

    def test_turned_on_after_the_time_waits_for_tomorrow(self):
        now = datetime(2026, 11, 26, 18, tzinfo=UTC)
        set_setting(self.database, "schedule", "daily", now)
        self.assertIsNone(status(self.database, now + timedelta(minutes=1)).missed)

    def test_invalid_settings_are_refused(self):
        for key, value in (("schedule", "hourly"), ("schedule_time", "25:00"), ("nope", "x")):
            with self.assertRaises(ValueError):
                set_setting(self.database, key, value)

    def test_daily_backup_runs_with_the_tick(self):
        tick(self.database, datetime(2026, 11, 26, 15, tzinfo=UTC))
        from research_collector.backup import list_backups

        self.assertEqual([b.kind for b in list_backups(self.database)], ["daily"])
        set_setting(self.database, "auto_backup", "off")
        tick(self.database, datetime(2026, 11, 27, 15, tzinfo=UTC))
        self.assertEqual(len(list_backups(self.database)), 1)

    def test_manual_pass(self):
        result = run_pass(self.database, "manual")
        self.assertEqual(result.outcome, "complete")
        # Since 0.7.0 the routes can be on, so the summary must not say they are off.
        self.assertNotIn("routes are off", result.summary)
        self.assertIn("press Start on Collect", result.summary)

    def test_an_unexpected_error_still_closes_the_pass(self):
        with patch("research_collector.research.assessment.assess_all", side_effect=LookupError("gone")):
            result = run_pass(self.database, "manual")
        self.assertEqual(result.outcome, "failed")
        self.assertIsNotNone(result.finished_at)
        # Review 2026-12-15: the summary is plain language; the class name goes to the error log only.
        self.assertNotIn("LookupError", result.summary)
        self.assertIn("error log", result.summary)

    def test_due_time_follows_the_clock_change(self):
        previous = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.__setitem__("TZ", previous) if previous is not None else os.environ.pop("TZ"))
        os.environ["TZ"] = "America/Moncton"
        time.tzset()
        # November 1, 2026, 03:00 local, just after the change from daylight to standard time:
        # the last 09:00 was the day before, at 09:00 daylight time (12:00 UTC).
        self.assertEqual(last_due(datetime(2026, 11, 1, 7, tzinfo=UTC), "09:00"), datetime(2026, 10, 31, 12, tzinfo=UTC))
        # March 8, 2026, 05:00 local, after the change to daylight time: the last 09:00 was March 7 at 13:00 UTC.
        self.assertEqual(last_due(datetime(2026, 3, 8, 8, tzinfo=UTC), "09:00"), datetime(2026, 3, 7, 13, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
