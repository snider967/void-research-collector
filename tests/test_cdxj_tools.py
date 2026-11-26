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
import probe_reference_list  # noqa: E402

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


class ReferenceProbeTest(unittest.TestCase):
    """The whole-list probe, on an invented summary and invented index blocks. No network."""

    REFERENCE = (
        "ref_id,outlet,url,headline,publication_date\r\n"
        "R1,Global News,https://globalnews.ca/news/111/invented-one/,A,2023-05-01\r\n"
        "R2,Global News,https://www.globalnews.ca/news/222/invented-two,B,2024-02-01\r\n"
        "R3,CBC News,https://www.cbc.ca/news/canada/new-brunswick/invented-1.333,C,2023-09-09\r\n"
        "R4,CTV News,not a link,D,2024-01-01\r\n"
        "R5,CTV News,,E,2024-01-01\r\n"
    ).encode()

    def test_keys_and_variants_match_the_one_url_pilot(self):
        url = "https://globalnews.ca" + probe_cdxj_static.PATH + "/"
        self.assertEqual(probe_reference_list.keys_for(url), (probe_cdxj_static.URL_KEY, probe_cdxj_static.URL_KEY + "/"))
        self.assertEqual(set(probe_reference_list.variants_for(url)), set(probe_cdxj_static.URL_VARIANTS))
        self.assertEqual(probe_reference_list.url_key("HTTP://WWW.CBC.CA/News/A?b=2&a=1#x"), "ca,cbc)/news/a?a=1&b=2")
        self.assertEqual(probe_reference_list.keys_for("https://www.cbc.ca/"), ("ca,cbc)/",))
        for bad in ("ftp://cbc.ca/x", "https:///x", "notaurl"):
            with self.assertRaises(ValueError):
                probe_reference_list.url_key(bad)

    def test_plan_reads_the_list_and_never_touches_the_network(self):
        rows = probe_reference_list.read_reference(self.REFERENCE)
        self.assertEqual([r["ref_id"] for r in rows], ["R1", "R2", "R3", "R4"])  # blank link skipped
        self.assertIn("problem", rows[3])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reference.csv"
            path.write_bytes(self.REFERENCE)
            from io import StringIO
            from unittest.mock import patch
            with patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                    patch("sys.stdout", new=StringIO()) as out:
                self.assertEqual(probe_reference_list.main([str(path), "--collection", "CC-MAIN-2023-23"]), 0)
            result = json.loads(out.getvalue())
        self.assertEqual((result["usable"], len(result["problems"])), (3, 1))
        self.assertEqual(result["max_summary_requests"], 16 + 16 * 3)
        self.assertEqual(result["max_block_bytes"], 3 * probe_cdxj_static.MAX_SHARD_BYTES)
        with self.assertRaises(SystemExit), patch("sys.stderr", new=StringIO()):
            probe_reference_list.main([str(path), "--collection", "../etc"])

    def test_live_run_finds_captures_shares_blocks_and_counts_by_outlet(self):
        rows = probe_reference_list.read_reference(self.REFERENCE)
        keys = sorted({k for r in rows if "keys" in r for k in r["keys"]} | {f"ca,cbc)/news/{n:04d}" for n in range(300)}
                      | {f"ca,globalnews)/news/{n:04d}" for n in range(300)})
        lines = {key: cdxj_line(f"https://{key}", key=key) for key in keys}
        # R1 is captured; R2 and R3 are absent from their blocks.
        lines["ca,globalnews)/news/111/invented-one"] = cdxj_line(
            "https://globalnews.ca/news/111/invented-one/", key="ca,globalnews)/news/111/invented-one")
        lines.pop("ca,globalnews)/news/222/invented-two")
        lines.pop("ca,globalnews)/news/222/invented-two/")
        lines.pop("ca,cbc)/news/canada/new-brunswick/invented-1.333")
        lines.pop("ca,cbc)/news/canada/new-brunswick/invented-1.333/")
        blocks, summary, offset = {}, [], 0
        ordered = sorted(lines)
        for index in range(0, len(ordered), 20):
            chunk = ordered[index:index + 20]
            data = gzip.compress("".join(lines[k] for k in chunk).encode())
            blocks[offset] = data
            summary.append(f"{chunk[0]} 20230101000000\tcdx-00001.gz\t{offset}\t{len(data)}\t{index}\n")
            offset += len(data)
        summary_bytes = "".join(summary).encode()
        calls = []

        def fetch(base, name, start, stop, total=None, etag=None):
            calls.append((name, start))
            return summary_bytes[start:stop] if name == "cluster.idx" else blocks[start][: stop - start]

        result = probe_reference_list.run_live(rows, "CC-MAIN-2023-23", 32, fetch_range=fetch,
                                               identity=lambda base, collection: (len(summary_bytes), "etag"))
        by_ref = {r["ref_id"]: r["result"] for r in result["results"]}
        self.assertEqual(by_ref, {"R1": "capture_found", "R2": "no_match_in_selected_blocks",
                                  "R3": "no_match_in_selected_blocks", "R4": "not_checked"})
        self.assertEqual(result["by_outlet"]["Global News"], {"checked": 2, "found": 1})
        self.assertEqual(result["by_outlet"]["CBC News"], {"checked": 1, "found": 0})
        block_reads = [c for c in calls if c[0] != "cluster.idx"]
        self.assertEqual(len(block_reads), len(set(block_reads)))  # a block shared by two links is read once
        self.assertLessEqual(result["summary_requests"], 16 + 16 * 3)
        # A byte budget smaller than one block stops that link as "untestable", never an unbounded read.
        from unittest.mock import patch
        with patch.object(probe_cdxj_static, "MAX_SHARD_BYTES", 100):
            small = probe_reference_list.run_live(rows, "CC-MAIN-2023-23", 1, fetch_range=fetch,
                                                  identity=lambda base, collection: (len(summary_bytes), "etag"))
        self.assertEqual({r["result"] for r in small["results"]}, {"untestable", "not_checked"})
        self.assertEqual(small["block_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
