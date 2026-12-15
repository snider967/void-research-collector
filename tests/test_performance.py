"""v0.5.1 performance paths must give exactly the results of the simple per-article code. Synthetic data only."""

from contextlib import closing
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unicodedata
import unittest

from research_collector.articles import add_manual_url, import_manual_text
from research_collector.database import SCHEMA_V7, SCHEMA_VERSION, connect, initialize
from research_collector.research import matching
from research_collector.research.assessment import assess_all
from research_collector.research.screening import effective, effective_all, record_decision, undo
from research_collector.research.workspace import _queue, queue_rows

BODY = ("The school board in Moncton met teachers and parents about the province policy on transgender "
        "students in every classroom. ") * 6


def reference_normalize(text):
    """The original character-by-character normalization, kept here as the reference."""
    out, offsets = [], []
    for index, character in enumerate(text):
        piece = unicodedata.normalize("NFKC", character).translate(matching.DASHES).translate(matching.APOSTROPHES)
        piece = piece.translate(matching.SPACES).casefold()
        for produced in piece:
            out.append(produced)
            offsets.append(index)
    return "".join(out), offsets


class PerformancePathsTest(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.database = Path(self.folder.name) / "research.sqlite3"
        initialize(self.database)

    def tearDown(self):
        self.folder.cleanup()

    def _articles(self, count):
        ids = []
        for i in range(count):
            cid = add_manual_url(self.database, "synthetic", f"https://examples.invalid/p/{i}", f"Story {i}").collection_id
            import_manual_text(self.database, cid, BODY + f" Unique{i}.", True)
            ids.append(cid)
        return ids

    def test_normalization_matches_reference(self):
        samples = ["", "plain ascii text", "Two‑Spirit school—board ‘quoted’ ﬁne ß İstanbul",
                   "Ⅻ ㎏ ﬃ ½ é tab\there", "MIXED Case ＦＵＬＬ width"]
        for text in samples:
            normalized, offsets = matching.normalize_with_map(text)
            expected, expected_offsets = reference_normalize(text)
            self.assertEqual((normalized, list(offsets)), (expected, expected_offsets), text)

    def test_fuzzy_cache_matches_uncached_search(self):
        matcher = matching.Matcher()
        text = "The scool bord and the studnets met the teachrs. " * 3
        first = matcher.find({"body": text})
        fresh = matching.Matcher().find({"body": text})
        self.assertEqual(first, fresh)
        self.assertEqual(matcher.find({"body": text}), first)

    def test_effective_all_and_queue_rows_match_per_article_rules(self):
        ids = self._articles(12)
        assess_all(self.database)
        rng = random.Random(3)
        for _ in range(60):
            cid = rng.choice(ids)
            choice = rng.random()
            if choice < 0.2:
                undo(self.database, cid, rng.choice(["initial", "fulltext"]))
            elif choice < 0.6:
                action = rng.choice(["include", "exclude", "defer"])
                record_decision(self.database, cid, "initial", action,
                                "not_nb_focus" if action == "exclude" else None)
            else:
                action = rng.choice(["include", "exclude", "defer"])
                record_decision(self.database, cid, "fulltext", action,
                                "keyword_criteria" if action == "exclude" else None)
        with closing(connect(self.database)) as connection:
            bulk = effective_all(connection)
            article_ids = dict(connection.execute("SELECT collection_id, id FROM articles"))
            for cid in ids:
                for stage in ("initial", "fulltext"):
                    self.assertEqual(bulk.get((article_ids[cid], stage)), effective(connection, article_ids[cid], stage))
            expected = {}
            for cid in ids:
                article_id = article_ids[cid]
                assessed = connection.execute("SELECT automated_status FROM assessments WHERE article_id = ? "
                                              "ORDER BY id DESC LIMIT 1", (article_id,)).fetchone()
                expected[cid] = _queue(assessed is not None, effective(connection, article_id, "initial"),
                                       effective(connection, article_id, "fulltext"), assessed and assessed[0])
        self.assertEqual({row.collection_id: row.queue for row in queue_rows(self.database)}, expected)

    def test_schema_7_adds_the_indexes(self):
        self.assertGreaterEqual(SCHEMA_VERSION, 7)
        with closing(connect(self.database)) as connection:
            names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        for statement in SCHEMA_V7:
            self.assertIn(statement.split()[2], names)


if __name__ == "__main__":
    unittest.main()
