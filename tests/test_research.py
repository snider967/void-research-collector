"""Research engine tests (v0.3.0 slice). Every article here is invented. None is real."""

from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from research_collector.articles import add_manual_url, import_manual_text
from research_collector.database import (
    SCHEMA_V2, SCHEMA_VERSION, connect, initialize, install_foundation, upgrade_to_v3, upgrade_to_v4,
)
from research_collector.research import counting, language
from research_collector.research.assessment import assess_all, assess_article, set_publication_date
from research_collector.research.criteria import (
    SOURCE_EDUCATION_TERMS, SOURCE_GENDER_TERMS, criteria_hash, criteria_terms,
)
from research_collector.research.duplicates import (
    decide_candidate, detect_duplicates, remove_from_group, set_representative,
)
from research_collector.research.matching import Matcher, group_results
from research_collector.research.screening import (
    included_totals, record_decision, save_note, screening_state, undo,
)

FILLER = (
    "The province said the change would take effect this fall, and officials from the department were asked "
    "about the timeline at a news conference on Tuesday. Several parents who spoke afterward said they had "
    "not been told what the new rules would mean for their children, and they would like more information. "
)
BOTH = "Transgender students and their teachers met with the school board. " + FILLER * 2
ONE_GROUP = "Teachers and students met with the school board about the budget. " + FILLER * 2
FRENCH = (
    "Les élèves et les enseignants de la province ont rencontré le conseil scolaire. Selon le ministère, "
    "les changements sont prévus pour cet automne et ils ont été annoncés par le ministre dans un communiqué. "
    "Des parents ont dit qu'ils ne sont pas certains de ce que cela veut dire pour leurs enfants à l'école. "
) * 2


class Base(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        initialize(self.database)
        self.serial = 0

    def article(self, text=BOTH, complete=True, published="2024-05-01", source="researcher", headline=None):
        self.serial += 1
        cid = add_manual_url(self.database, "synthetic", f"https://examples.invalid/story/{self.serial}",
                             headline).collection_id
        if text is not None:
            self.assertEqual(import_manual_text(self.database, cid, text, complete).status, "added")
        if published:
            set_publication_date(self.database, cid, date.fromisoformat(published), source)
        return cid

    def sql(self, query, *parameters):
        with closing(connect(self.database)) as connection:
            return connection.execute(query, parameters).fetchall()


class CriteriaTest(Base):
    def test_source_lists_are_kept_exactly(self):
        self.assertEqual(len(SOURCE_GENDER_TERMS), 17)
        self.assertEqual(len(SOURCE_EDUCATION_TERMS), 17)
        self.assertIn("LGBGTQIA+", SOURCE_GENDER_TERMS)  # the source spelling is not corrected
        terms = {(t.source_entry, t.text) for t in criteria_terms()}
        self.assertIn(("non-binary/nonbinary", "non-binary"), terms)
        self.assertIn(("non-binary/nonbinary", "nonbinary"), terms)
        self.assertIn(("school/schools", "schools"), terms)
        self.assertNotIn("LGBTQIA+", {t.text for t in criteria_terms()})  # no unapproved aliases

    def test_criteria_version_one_is_stored_and_immutable(self):
        (row,) = self.sql("SELECT sequence, criteria_sha256 FROM config_versions")
        self.assertEqual(row, (1, criteria_hash()))
        with closing(connect(self.database)) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute("UPDATE config_versions SET reason = 'x'")


class MatchingTest(unittest.TestCase):
    matcher = Matcher()

    def found(self, text, field="body"):
        return [(m.term, m.method, m.status) for m in self.matcher.find({field: text})]

    def test_plus_signs_and_word_boundaries(self):
        self.assertEqual(self.found("LGBTQ+ youth"), [("LGBTQ+", "exact", "accepted")])
        self.assertEqual(self.found("LGBTQ youth"), [])
        self.assertEqual(self.found("2SLGBTQIA+ people"), [("2SLGBTQIA+", "exact", "accepted")])
        self.assertEqual(self.found("LGBGTQIA+ people"), [("LGBGTQIA+", "exact", "accepted")])
        self.assertEqual(self.found("LGTB group"), [])  # acronyms are never fuzzy
        self.assertEqual(self.found("notebooks and transportation and transfer"), [])
        self.assertEqual(self.found("SCHOOLS"), [("school/schools".split("/")[1], "exact", "accepted")])

    def test_ambiguous_trans_goes_to_review(self):
        (match,) = self.matcher.find({"body": "The trans-Canadian route"})
        self.assertEqual((match.term, match.status), ("trans", "review"))
        self.assertIn("hyphen", match.note)
        (match,) = self.matcher.find({"body": "near the Trans Canada Highway"})
        self.assertEqual(match.status, "review")
        self.assertEqual(self.found("support for trans youth"), [("trans", "exact", "accepted")])

    def test_normalized_variants_and_offsets(self):
        text = "“Two Spirit” and two‑spirit and non binary and school‐board"
        matches = self.matcher.find({"body": text})
        self.assertEqual([(m.term, m.method) for m in matches], [
            ("Two-Spirit", "normalized"), ("Two-Spirit", "normalized"), ("non-binary", "normalized"),
            ("school", "exact"), ("school board", "normalized"),
        ])
        for match in matches:
            self.assertEqual(text[match.start:match.end], match.surface)
        ligature = "ﬁve LGBT"  # the ligature expands to two characters
        (match,) = self.matcher.find({"body": ligature})
        self.assertEqual(ligature[match.start:match.end], "LGBT")

    def test_phrases_stay_inside_one_field_and_paragraph(self):
        self.assertEqual(self.found("school\nboard"), [("school", "exact", "accepted"),
                                                       ("school board", "normalized", "accepted")])
        self.assertEqual(self.found("school\n\nboard"), [("school", "exact", "accepted")])
        matches = self.matcher.find({"headline": "Rules for the school", "body": "board members"})
        self.assertEqual([m.term for m in matches], ["school"])
        self.assertEqual(matches[0].field, "headline")

    def test_fuzzy_is_conservative_and_review_only(self):
        self.assertEqual(self.found("queen"), [])  # one letter changed in a 5-letter word
        self.assertEqual(self.found("teachre"), [("teacher", "fuzzy", "review")])  # adjacent swap
        # Known noise, accepted because fuzzy matches only go to review: "teaches" is one edit from
        # the 8-letter term "teachers". Calibration may tighten this.
        self.assertEqual(self.found("teaches"), [("teachers", "fuzzy", "review")])
        self.assertEqual(self.found("studnet"), [("student", "fuzzy", "review")])
        self.assertEqual(self.found("curriculm"), [("curriculum", "fuzzy", "review")])
        self.assertEqual(self.found("pronouns"), [("pronouns", "exact", "accepted")])

    def test_group_results(self):
        matches = self.matcher.find({"body": "studnet and LGBT"})
        self.assertEqual(group_results(matches, ("gender", "education")),
                         {"gender": "met", "education": "review"})
        self.assertEqual(group_results([], ("gender",)), {"gender": "not_met"})


class LanguageAndCountTest(unittest.TestCase):
    def test_language(self):
        self.assertEqual(language.detect(BOTH).label, "english")
        self.assertEqual(language.detect(FRENCH).label, "not_english")
        self.assertEqual(language.detect("Short English text.").label, "uncertain")
        self.assertEqual(language.detect(FRENCH[:300] + " " + FILLER[:300]).label, "uncertain")

    def test_word_count_examples(self):
        for text, expected in (("New Brunswick", 2), ("Non-binary", 1), ("Don't", 1), ("Policy 713", 2),
                               ("2026", 1), ("LGBTQIA+", 1), ("N.B.", 1), ("1,000 and 3.5", 3),
                               ("and/or", 2), ("“Yes,” she said — twice.", 4), ("", 0)):
            with self.subTest(text=text):
                self.assertEqual(counting.count_words(text), expected)


class AssessmentTest(Base):
    def test_meets_criteria(self):
        result = assess_article(self.database, self.article())
        self.assertEqual((result.status, result.reasons, result.created), ("meets_criteria", [], True))
        (row,) = self.sql("SELECT gender_result, education_result, word_count FROM assessments")
        self.assertEqual(row, ("met", "met", counting.count_words(BOTH)))
        self.assertGreater(self.sql("SELECT COUNT(*) FROM keyword_matches")[0][0], 2)

    def test_objective_mismatches(self):
        cases = {
            "keyword_criteria": self.article(ONE_GROUP),
            "outside_date_range": self.article(published="2022-12-31"),
            "not_english": self.article(FRENCH + " transgender school"),
        }
        for code, cid in cases.items():
            with self.subTest(code=code):
                result = assess_article(self.database, cid)
                self.assertEqual(result.status, "mismatch")
                self.assertIn(code, [r["code"] for r in result.reasons if r["kind"] == "mismatch"])

    def test_uncertainty_is_never_a_mismatch(self):
        cases = {
            "education_not_found": self.article("Transgender youth spoke. " + FILLER * 2, complete=False),
            "date_unknown": self.article(published="2024-01-01", source="hint"),
            "education_review": self.article("Transgender studnets spoke. " + FILLER * 2),
            "language_uncertain": self.article("Transgender students in school."),
        }
        for code, cid in cases.items():
            with self.subTest(code=code):
                result = assess_article(self.database, cid)
                self.assertEqual(result.status, "needs_review")
                self.assertIn(code, [r["code"] for r in result.reasons])

    def test_incomplete_text_is_never_declared_not_english(self):
        result = assess_article(self.database, self.article(FRENCH + " transgender school", complete=False))
        self.assertEqual(result.status, "needs_review")
        self.assertNotIn("not_english", [r["code"] for r in result.reasons if r["kind"] == "mismatch"])
        self.assertIn("language_uncertain", [r["code"] for r in result.reasons])

    def test_no_text_is_unresolved_and_headline_is_searched(self):
        cid = self.article(text=None, headline="Transgender students and the school board")
        result = assess_article(self.database, cid)
        self.assertEqual(result.status, "unresolved")
        fields = {row[0] for row in self.sql("SELECT field FROM keyword_matches")}
        self.assertEqual(fields, {"headline"})

    def test_rerun_is_idempotent_and_new_text_keeps_decisions(self):
        cid = self.article(ONE_GROUP)
        first = assess_article(self.database, cid)
        self.assertFalse(assess_article(self.database, cid).created)
        record_decision(self.database, cid, "initial", "exclude", "keyword_criteria")
        import_manual_text(self.database, cid, BOTH, True)
        second = assess_article(self.database, cid)
        self.assertTrue(second.created)
        self.assertNotEqual(first.assessment_id, second.assessment_id)
        self.assertIn("changed_after_decision", [r["code"] for r in second.reasons])
        self.assertEqual(screening_state(self.database, cid)["initial"].action, "exclude")
        self.assertEqual(len(assess_all(self.database)), 1)

    def test_geographic_evidence_is_recorded_but_not_decisive(self):
        cid = self.article("In Moncton, N.B., transgender students and teachers met. " + FILLER * 2)
        assess_article(self.database, cid)
        (geography,) = self.sql("SELECT geography_json FROM assessments")
        self.assertIn("Moncton", geography[0])
        self.assertIn("N.B.", geography[0])


class DuplicateTest(Base):
    def test_exact_copies_grouped_with_earliest_representative(self):
        a = self.article(published="2024-05-02")
        b = self.article(published="2024-05-01")
        self.article(ONE_GROUP)
        report = detect_duplicates(self.database)
        self.assertEqual((report.exact_grouped, report.needs_decision), (1, []))
        (rep,) = self.sql("SELECT collection_id FROM articles WHERE id = "
                          "(SELECT representative_article_id FROM duplicate_groups)")
        self.assertEqual(rep[0], b)
        self.assertEqual(detect_duplicates(self.database).exact_grouped, 0)  # idempotent
        self.assertIn("represents", set_representative(self.database, a))

    def test_exact_copies_with_far_apart_confirmed_dates_are_only_proposed(self):
        # Review 2026-12-15, TECH §5: exact copies are grouped only after a metadata sanity check.
        self.article(published="2024-01-10")
        self.article(published="2024-09-10")
        report = detect_duplicates(self.database)
        self.assertEqual((report.exact_grouped, report.exact_proposed, report.near_proposed), (0, 1, 0))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM duplicate_members")[0][0], 0)
        (candidate,) = self.sql("SELECT id, method, evidence FROM duplicate_candidates WHERE state = 'proposed'")
        self.assertEqual(candidate[1], "exact")
        self.assertIn('"dates_days_apart": 244', candidate[2])
        self.assertEqual(detect_duplicates(self.database).exact_proposed, 0)  # not proposed again
        self.assertEqual(decide_candidate(self.database, candidate[0], True), "Confirmed as duplicates.")

    def test_exact_copies_a_few_days_apart_are_still_grouped(self):
        self.article(published="2024-05-01")
        self.article(published="2024-05-03")
        self.assertEqual(detect_duplicates(self.database).exact_grouped, 1)

    def test_dates_entered_after_grouping_choose_the_representative(self):
        later = self.article(published=None)
        earlier = self.article(published=None)
        detect_duplicates(self.database)
        self.assertEqual(self.sql("SELECT representative_article_id FROM duplicate_groups"), [(None,)])
        set_publication_date(self.database, later, date(2024, 2, 1))
        set_publication_date(self.database, earlier, date(2024, 1, 1))
        (rep,) = self.sql("SELECT collection_id FROM articles WHERE id = "
                          "(SELECT representative_article_id FROM duplicate_groups)")
        self.assertEqual(rep[0], earlier)

    def test_unknown_or_tied_dates_need_the_researcher(self):
        self.article(published=None)
        self.article()
        self.assertEqual(len(detect_duplicates(self.database).needs_decision), 1)

    def test_near_copies_are_proposed_not_grouped(self):
        a = self.article(BOTH)
        self.article(BOTH + " An editor's note was added later.")
        self.article(ONE_GROUP)
        report = detect_duplicates(self.database)
        self.assertEqual((report.exact_grouped, report.near_proposed), (0, 1))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM duplicate_members")[0][0], 0)
        (candidate,) = self.sql("SELECT id FROM duplicate_candidates WHERE state = 'proposed'")
        self.assertEqual(decide_candidate(self.database, candidate[0], True), "Confirmed as duplicates.")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM duplicate_members")[0][0], 2)
        self.assertIn("removed", remove_from_group(self.database, a, "Different editions"))
        self.assertEqual(self.sql("SELECT status FROM duplicate_groups")[0][0], "dissolved")
        self.assertEqual(detect_duplicates(self.database).near_proposed, 0)  # not proposed again

    def test_rejected_pair_stays_rejected(self):
        self.article(BOTH)
        self.article(BOTH + " Updated.")
        detect_duplicates(self.database)
        (candidate,) = self.sql("SELECT id FROM duplicate_candidates")
        decide_candidate(self.database, candidate[0], False)
        detect_duplicates(self.database)
        self.assertEqual(self.sql("SELECT state FROM duplicate_candidates"), [("rejected",)])


class ScreeningTest(Base):
    def test_exclusion_needs_a_reason(self):
        cid = self.article()
        self.assertEqual(record_decision(self.database, cid, "initial", "exclude").status, "refused")
        self.assertEqual(record_decision(self.database, cid, "initial", "exclude", "other").status, "refused")
        self.assertEqual(record_decision(self.database, cid, "initial", "exclude", "other", "Opinion piece "
                                         "about Nova Scotia").status, "recorded")

    def test_two_stages_and_permanent_research_ids(self):
        first, second, partial = self.article(), self.article(ONE_GROUP + " LGBT"), self.article(complete=False)
        self.assertEqual(record_decision(self.database, first, "fulltext", "include").status, "refused")
        record_decision(self.database, first, "initial", "include")
        self.assertEqual(record_decision(self.database, first, "fulltext", "include").research_id, "NB-000001")
        record_decision(self.database, partial, "initial", "include")
        self.assertIn("complete text", record_decision(self.database, partial, "fulltext", "include").message)
        record_decision(self.database, second, "initial", "include")
        self.assertEqual(record_decision(self.database, second, "fulltext", "include").research_id, "NB-000002")
        record_decision(self.database, first, "fulltext", "exclude", "not_nb_focus")
        self.assertEqual(screening_state(self.database, first)["research_id"], "NB-000001")
        self.assertEqual(record_decision(self.database, first, "fulltext", "include").research_id, "NB-000001")
        self.assertEqual(record_decision(self.database, first, "fulltext", "include").status, "unchanged")

    def test_undo_walks_back_and_respects_stage_order(self):
        cid = self.article()
        record_decision(self.database, cid, "initial", "defer")
        record_decision(self.database, cid, "initial", "include")
        record_decision(self.database, cid, "fulltext", "include")
        self.assertEqual(undo(self.database, cid, "initial").status, "refused")
        self.assertEqual(record_decision(self.database, cid, "initial", "exclude", "duplicate").status, "refused")
        undo(self.database, cid, "fulltext")
        undo(self.database, cid, "initial")
        self.assertEqual(screening_state(self.database, cid)["initial"].action, "defer")
        undo(self.database, cid, "initial")
        self.assertIsNone(screening_state(self.database, cid)["initial"])
        self.assertEqual(undo(self.database, cid, "initial").status, "refused")
        with closing(connect(self.database)) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM screening_events")

    def test_only_the_representative_copy_can_be_included(self):
        early = self.article(published="2024-01-01")
        late = self.article(published="2024-01-05")
        detect_duplicates(self.database)
        for cid in (early, late):
            record_decision(self.database, cid, "initial", "include")
        self.assertIn("Another copy", record_decision(self.database, late, "fulltext", "include").message)
        self.assertEqual(record_decision(self.database, early, "fulltext", "include").status, "recorded")
        self.assertIn("Undo that inclusion", set_representative(self.database, late))

    def test_notes_keep_history(self):
        cid = self.article()
        self.assertTrue(save_note(self.database, cid, "First thought"))
        self.assertFalse(save_note(self.database, cid, "First thought"))
        self.assertTrue(save_note(self.database, cid, "Second thought"))
        self.assertEqual(screening_state(self.database, cid)["note"], "Second thought")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM screening_notes")[0][0], 2)

    def test_included_totals_use_the_included_version(self):
        cid = self.article()
        assess_article(self.database, cid)
        record_decision(self.database, cid, "initial", "include")
        record_decision(self.database, cid, "fulltext", "include")
        import_manual_text(self.database, cid, BOTH + " A later correction added words.", True)
        totals, problems = included_totals(self.database, include_samples=True)
        counted = [t for t in totals if t.articles]
        self.assertEqual((len(counted), counted[0].outlet, counted[0].words, problems),
                         (1, "Sample source (not counted)", counting.count_words(BOTH), []))
        totals, _ = included_totals(self.database)  # sample articles never reach outlet totals
        self.assertEqual([(t.outlet, t.articles) for t in totals],
                         [("CBC News", 0), ("CTV News", 0), ("Global News", 0)])


class MigrationTest(unittest.TestCase):
    def test_v4_database_upgrades_to_v5(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "v4.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("PRAGMA foreign_keys = OFF")
                with connection:
                    install_foundation(connection)
                    for statement in SCHEMA_V2:
                        connection.execute(statement)
                    upgrade_to_v3(connection)
                    upgrade_to_v4(connection)
                    connection.execute("PRAGMA user_version = 4")
            initialize(path)
            with closing(connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM config_versions").fetchone()[0], 1)
                self.assertEqual(connection.execute(
                    "SELECT next_value FROM id_counters WHERE kind = 'NB'").fetchone()[0], 1)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM articles WHERE origin = 'foundation_demo'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
