"""Reference-list loader tests. Every row is invented. None is a real article."""

from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_collector.coverage import reference_sensitivity
from research_collector.database import connect, initialize
from research_collector.reference import (
    REQUIRED_COLUMNS, TEMPLATE_COLUMNS, ReferenceFileError, load_reference_csv, template_csv,
)

HEADER = ",".join(TEMPLATE_COLUMNS)


def row(ref_id="R001", outlet="CBC News", url="https://www.cbc.ca/news/canada/new-brunswick/invented-story-1",
        published="2024-03-07", section="regional", eligible="yes", accessible="yes", duplicate_of="", **extra):
    cells = {
        "ref_id": ref_id, "outlet": outlet, "url": url, "headline": "Invented headline",
        "publication_date": published, "section": section, "how_found": "library database",
        "found_on": "2026-11-20", "found_by": "Void", "expected_eligible": eligible,
        "text_accessible": accessible, "notes": "", "gender_terms_seen": "", "education_terms_seen": "",
        "duplicate_of": duplicate_of, **extra,
    }
    return ",".join(cells[name] for name in TEMPLATE_COLUMNS)


class ReferenceLoaderTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.database = self.folder / "test.sqlite3"
        initialize(self.database)

    def load(self, *lines, header=HEADER, encoding="utf-8", prefix=b""):
        path = self.folder / "reference.csv"
        path.write_bytes(prefix + "\r\n".join((header, *lines)).encode(encoding) + b"\r\n")
        return load_reference_csv(self.database, path)

    def test_template_has_every_column_and_no_data(self):
        self.assertEqual(template_csv().strip().split(","), list(TEMPLATE_COLUMNS))
        self.assertTrue(set(REQUIRED_COLUMNS) <= set(TEMPLATE_COLUMNS))

    def test_valid_rows_become_reference_items(self):
        result = self.load(
            row(),
            row("R002", "ctv", "http://atlantic.ctvnews.ca/invented-story-2?utm_source=x", "2023-01-01",
                "national", "no", "unknown"),
            row("R003", "Global News", "https://globalnews.ca/news/invented-3/", "2025-06-30",
                "unknown", "unsure", "no"),
            "",  # blank lines are ignored
        )
        self.assertEqual(result.problems, [])
        self.assertEqual([r.ref_id for r in result.rows], ["R001", "R002", "R003"])
        items = result.items
        self.assertEqual([(i.outlet, i.year, i.eligible) for i in items],
                         [("CBC News", 2024, True), ("CTV News", 2023, False)])
        self.assertEqual(items[0].normalized_url, "https://cbc.ca/news/canada/new-brunswick/invented-story-1")
        self.assertNotIn("utm_source", items[1].normalized_url)
        self.assertEqual([r.ref_id for r in result.unsure], ["R003"])

    def test_byte_order_mark_and_mixed_case_header_are_accepted(self):
        result = self.load(row(), header=HEADER.upper(), prefix=b"\xef\xbb\xbf")
        self.assertEqual((len(result.rows), result.problems), (1, []))

    def test_each_problem_is_reported_with_its_line(self):
        result = self.load(
            row(),                                                   # line 2, fine
            row("R001", url="https://www.cbc.ca/news/other"),        # 3 duplicate id
            row("R004", outlet="Telegraph-Journal"),                 # 4 unknown outlet
            row("R005", url="https://globalnews.ca/news/wrong"),     # 5 host not this outlet
            row("R006", published="07/03/2024"),                     # 6 date format
            row("R007", section="local"),                            # 7 section
            row("R008", eligible="maybe"),                           # 8 eligibility
            row("R009", accessible="paywall"),                       # 9 accessibility
            row("R010", published="2022-12-31"),                     # 10 eligible but outside period
            row("R011"),                                             # 11 same URL as R001
            row("", url="https://www.cbc.ca/news/x"),                # 12 empty id
            row("R013", url="https://user:pw@www.cbc.ca/news/y"),    # 13 sign-in details
        )
        self.assertEqual([r.ref_id for r in result.rows], ["R001"])
        lines = {problem.line: problem.message for problem in result.problems}
        self.assertEqual(sorted(lines), list(range(3, 14)))
        self.assertIn("line 2", lines[3])
        self.assertIn("CBC News", lines[4])
        self.assertIn("selected source", lines[5])
        self.assertIn("YYYY-MM-DD", lines[6])
        self.assertIn("study period", lines[10])
        self.assertIn("duplicate_of", lines[11])
        self.assertIn("sign-in", lines[13])

    def test_negative_control_may_be_outside_the_period(self):
        result = self.load(row(published="2019-05-01", eligible="no"))
        self.assertEqual(result.problems, [])

    def test_marked_duplicates_are_kept_but_not_counted(self):
        result = self.load(row(), row("R002", duplicate_of="R001"), row("R003", duplicate_of="R999",
                                                                         url="https://www.cbc.ca/news/z"))
        self.assertEqual([r.ref_id for r in result.duplicates], ["R002", "R003"])
        self.assertEqual(len(result.items), 1)
        self.assertEqual([(p.line, p.ref_id) for p in result.problems], [(4, "R003")])

    def test_unreadable_files_are_refused_whole(self):
        with self.assertRaisesRegex(ReferenceFileError, "Missing columns: url"):
            self.load("R001", header="ref_id,outlet")
        with self.assertRaisesRegex(ReferenceFileError, "UTF-8"):
            self.load(row(), row("R002", outlet="CBC News", url="https://www.cbc.ca/news/café"),
                      encoding="cp1252")
        with self.assertRaisesRegex(ReferenceFileError, "twice"):
            self.load(row(), header=HEADER + ",notes")

    def test_extra_cells_are_reported(self):
        result = self.load(row() + ",surplus")
        self.assertEqual(len(result.problems), 1)
        self.assertIn("more cells", result.problems[0].message)

    def test_sensitivity_from_reference_list(self):
        result = self.load(
            row(),
            row("R002", url="https://www.cbc.ca/news/canada/new-brunswick/invented-story-2"),
            row("R003", url="https://www.cbc.ca/news/invented-negative", eligible="no"),
        )
        found = {"https://cbc.ca/news/canada/new-brunswick/invented-story-1"}
        sensitivity = reference_sensitivity(result.items, found)[("CBC News", 2024)]
        self.assertEqual((sensitivity.found, sensitivity.denominator, sensitivity.negative_controls), (1, 2, 1))

    def test_period_comes_from_project(self):
        with closing(connect(self.database)) as connection:
            start, end = connection.execute("SELECT start_date, end_date FROM projects WHERE id = 1").fetchone()
        self.assertEqual((date.fromisoformat(start), date.fromisoformat(end)), (date(2023, 1, 1), date(2026, 12, 31)))


if __name__ == "__main__":
    unittest.main()
