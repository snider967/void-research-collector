"""Repeatable checks for the offline Common Crawl developer tools. No network."""

import gzip
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from check_cdxj_capture import find_captures  # noqa: E402
from plan_cdxj_ranges import IndexRange, plan_ranges  # noqa: E402
import probe_cdxj_static  # noqa: E402

URL = "https://example.invalid/story/"
KEY = "invalid,example)/story"


def cdxj_line(url, timestamp="20230601120000", status="200", key=KEY):
    return f"{key} {timestamp} {json.dumps({'url': url, 'status': status})}\n"


class CaptureCheckerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def write(self, name, text, compress=False):
        path = self.directory / name
        if compress:
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                handle.write(text)
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def test_plain_and_gzip_inputs_return_each_capture_with_status(self):
        text = cdxj_line(URL) + cdxj_line(URL, "20230602120000", "301") + cdxj_line(URL + "other")
        for path in (self.write("a.cdxj", text), self.write("a.gz", text, compress=True)):
            captures = find_captures(path, URL)
            self.assertEqual([(c["timestamp"], c["status"]) for c in captures],
                             [("20230601120000", "200"), ("20230602120000", "301")])

    def test_concatenated_gzip_members_are_read(self):
        path = self.directory / "joined.gz"
        path.write_bytes(gzip.compress(cdxj_line(URL).encode()) + gzip.compress(cdxj_line(URL, "20230603000000").encode()))
        self.assertEqual(len(find_captures(path, URL)), 2)

    def test_literal_absence_is_a_block_scoped_no_match(self):
        self.assertEqual(find_captures(self.write("b.cdxj", cdxj_line(URL + "x")), URL), [])

    def test_empty_truncated_and_malformed_inputs_raise(self):
        truncated = self.directory / "t.gz"
        truncated.write_bytes(gzip.compress(cdxj_line(URL).encode())[:-8])
        cases = [
            self.write("empty.cdxj", ""),
            truncated,
            self.write("bad-json.cdxj", f"{KEY} 20230601120000 {{not json\n"),
            self.write("bad-time.cdxj", f"{KEY} 2023060112 {json.dumps({'url': URL})}\n"),
            self.write("no-url.cdxj", f"{KEY} 20230601120000 {json.dumps({'status': '200'})}\n"),
        ]
        for path in cases:
            with self.subTest(path=path.name), self.assertRaises((ValueError, EOFError, OSError)):
                find_captures(path, URL)
        with self.assertRaises(OSError):
            find_captures(self.directory / "missing.cdxj", URL)


class RangePlannerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.summary = Path(directory.name) / "cluster.idx"

    def write(self, rows):
        self.summary.write_text("".join("\t".join(map(str, row)) + "\n" for row in rows), encoding="utf-8")

    def test_selects_preceding_block_and_all_blocks_starting_with_key(self):
        self.write([
            ("a,a)/ 20230101000000", "cdx-00000.gz", 0, 100, 1),
            (f"{KEY} 20230101000000", "cdx-00000.gz", 100, 50, 2),
            (f"{KEY} 20230601000000", "cdx-00001.gz", 0, 70, 3),
            ("z,z)/ 20230101000000", "cdx-00001.gz", 70, 10, 4),
        ])
        self.assertEqual(
            plan_ranges(self.summary, KEY, 1000),
            [IndexRange("cdx-00000.gz", 0, 100), IndexRange("cdx-00000.gz", 100, 50), IndexRange("cdx-00001.gz", 0, 70)],
        )
        self.assertEqual(IndexRange("cdx-00000.gz", 100, 50).range_header, "bytes=100-149")

    def test_key_before_first_block_and_prefix_boundary(self):
        self.write([("b,b)/ 20230101000000", "cdx-00000.gz", 0, 10, 1)])
        self.assertEqual(plan_ranges(self.summary, "a,a)/", 100), [])
        self.write([
            ("a,a)/ 20230101000000", "cdx-00000.gz", 0, 10, 1),
            (f"{KEY}x 20230101000000", "cdx-00000.gz", 10, 10, 2),  # longer key, not a match
        ])
        self.assertEqual(plan_ranges(self.summary, KEY, 100), [IndexRange("cdx-00000.gz", 0, 10)])

    def test_budget_and_malformed_inputs_are_refused(self):
        self.write([(f"{KEY} 20230101000000", "cdx-00000.gz", 0, 500, 1)])
        with self.assertRaisesRegex(ValueError, "byte budget"):
            plan_ranges(self.summary, KEY, 100)
        for rows, message in (
            ([("b 1", "cdx-00000.gz", 0, 1, 1), ("a 1", "cdx-00000.gz", 1, 1, 2)], "sorted"),
            ([("a 1", "../etc/passwd", 0, 1, 1)], "shard"),
            ([("a 1", "cdx-00000.gz", 0, 0, 1)], "offset or length"),
        ):
            self.write(rows)
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                plan_ranges(self.summary, "c", 100)
        self.summary.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "empty"):
            plan_ranges(self.summary, KEY, 100)
        with self.assertRaisesRegex(ValueError, "single CDXJ URL key"):
            plan_ranges(self.summary, "a b", 100)


class StaticProbeTest(unittest.TestCase):
    """The probe's bisection must agree with the offline planner on the same summary."""

    def summary_bytes(self, keys):
        return "".join(
            f"{key} 20230101000000\tcdx-{index // 50:05d}.gz\t{index * 1000}\t{900 + index % 7}\t{index}\n"
            for index, key in enumerate(keys)
        ).encode()

    def test_probe_selection_matches_planner(self):
        keys = sorted(f"ca,example)/news/{n:05d}" for n in range(0, 4000, 3))
        data = self.summary_bytes(keys)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cluster.idx"
            path.write_bytes(data)
            comparisons = 0
            for target in ("ca,example)/news/00000", "ca,example)/news/01500", "ca,example)/news/01501",
                           "ca,example)/news/03999", "a,first)/", "zz,last)/"):
                summary = probe_cdxj_static.Summary(len(data), lambda start, stop: data[start:stop])
                self.assertEqual(probe_cdxj_static.select_ranges(summary, target),
                                 plan_ranges(path, target, 10**9))
                self.assertLessEqual(summary.requests, probe_cdxj_static.MAX_SUMMARY_REQUESTS)
                comparisons += 1
            self.assertEqual(comparisons, 6)

    def test_probe_request_budget_is_enforced(self):
        data = self.summary_bytes(sorted(f"k{n:06d}" for n in range(200000)))
        summary = probe_cdxj_static.Summary(len(data), lambda start, stop: b"x" * (stop - start))
        with self.assertRaises(ValueError):
            probe_cdxj_static.select_ranges(summary, "k100000")

    def test_probe_url_variants_cover_scheme_host_and_slash(self):
        self.assertEqual(len(set(probe_cdxj_static.URL_VARIANTS)), 8)


if __name__ == "__main__":
    unittest.main()
