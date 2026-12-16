"""Screening screens and the app shell. Every article here is invented."""

from contextlib import closing
from datetime import date
from http import HTTPStatus
import re

from research_collector.articles import add_manual_url, import_manual_text
from research_collector.database import connect
from research_collector.research.assessment import set_publication_date

from test_screens import COOKIE, ScreenTest

FILLER = (
    "The province said the change would take effect this fall, and officials from the department were asked "
    "about the timeline at a news conference on Tuesday. Several parents who spoke afterward said they had "
    "not been told what the new rules would mean for their children, and they would like more information. "
)
BOTH = "Transgender students and their teachers met with the school board in Moncton.\n\n" + FILLER * 2


class ScreeningScreenTest(ScreenTest):
    PAGE = "/screen"

    def article(self, text=BOTH, complete=True, headline="Invented story", published="2024-05-01"):
        serial = len(self.sql("SELECT id FROM articles")) + 1
        cid = add_manual_url(self.database, "synthetic", f"https://examples.invalid/screen/{serial}", headline).collection_id
        if text:
            import_manual_text(self.database, cid, text, complete)
        if published:
            set_publication_date(self.database, cid, date.fromisoformat(published))
        return cid

    def sql(self, query, *parameters):
        with closing(connect(self.database)) as connection:
            return connection.execute(query, parameters).fetchall()

    def decide(self, cid, stage, action, reason="", detail="", queue=""):
        return self.form("/screening/decision", article=cid, queue=queue, stage=stage, action=action,
                         reason=reason, detail=detail)

    def test_mismatches_and_unclear_articles_wait_in_a_separate_review_queue(self):
        # Review 2026-12-15, UI §2 Screen: a separate review queue for unresolved extraction, ambiguity and mismatches.
        from research_collector.finalize import final_checks
        from research_collector.research.workspace import queue_rows

        clear = self.article(headline="Clear invented story")
        odd = self.article(headline="Odd invented story", published="2020-01-01")  # outside the study period
        self.form("/screening/check")
        queues = {row.collection_id: row.queue for row in queue_rows(self.database)}
        self.assertEqual((queues[clear], queues[odd]), ("initial", "review"))
        page = self.page("/screen?queue=review")
        self.assertIn("Odd invented story", page)
        self.assertNotIn("Clear invented story", page)
        self.assertNotIn("Odd invented story", self.page("/screen?queue=initial"))
        self.decide(clear, "initial", "include")
        self.decide(clear, "fulltext", "include")
        screening = {c.key: c for c in final_checks(self.database, today=date(2027, 1, 5))}["screening"]
        self.assertFalse(screening.ok)  # the article in review is still waiting for a decision
        self.decide(odd, "initial", "exclude", reason="outside_date_range")
        self.assertEqual({row.collection_id: row.queue for row in queue_rows(self.database)}[odd], "excluded")

    def test_exact_copies_far_apart_are_explained_on_duplicates(self):
        self.article(published="2024-01-10")
        self.article(published="2024-09-10")
        _, response = self.form("/screening/check")
        self.assertIn("dates far apart", self.notice(response)[1])
        self.assertIn("Same text, but published 244 days apart", self.page("/duplicates"))

    def test_overview_counts_and_continue_where_you_left_off(self):
        # Review 2026-12-15, UI §2 Home and T09: excluded and duplicate counts, continue the last item.
        first, second = self.article(headline="First invented story"), self.article(headline="Second invented story")
        self.form("/screening/check")
        self.decide(first, "initial", "exclude", reason="not_nb_focus")
        page = self.page("/")
        self.assertRegex(page, r'Excluded</div><div class="value">1<')
        self.assertIn("Duplicates to resolve", page)
        self.assertNotIn("Continue where you left off", page)
        self.page(f"/screen/{second}?queue=initial")
        page = self.page("/")
        self.assertIn("Continue where you left off", page)
        self.assertIn(f'href="/screen/{second}?queue=initial"', page)
        untitled = self.article(headline="")
        self.form("/screening/check")
        self.page(f"/screen/{untitled}")
        self.assertIn("Untitled (no headline saved)</a>", self.page("/"))
        # Screen without a queue reopens the last queue used.
        self.page("/screen?queue=excluded")
        self.assertIn('aria-current=page>Excluded', self.page("/screen"))

    def notice(self, response):
        location = response.split("Location: ")[1].split("\r\n")[0]
        page = self.page(location)
        found = re.search(r"<p role='status'>(.*?)</p>", page)
        return location, (found.group(1) if found else None), page

    def test_check_then_both_stages_with_research_id_and_undo(self):
        cid = self.article()
        page = self.page()
        self.assertIn("1 not checked yet.", page)
        status, response = self.form("/screening/check")
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        location, message, page = self.notice(response)
        self.assertEqual(location, "/screen")
        self.assertIn("Checked 1 article", message)
        self.assertIn("No decisions were made.", message)
        self.assertIn(f">{cid}</a>", page)
        self.assertIn("Meets the automated checks", page)

        page = self.page(f"/screen/{cid}?queue=initial")
        self.assertIn('<mark class="gender" title="Queer and gender-related terms: transgender">Transgender</mark>', page)
        self.assertIn('class="geography"', page)
        self.assertIn("1 of 1 in Initial screening", page)
        self.assertIn("Available after the article is included at the initial stage.", page)

        _, response = self.decide(cid, "initial", "include", queue="initial")
        location, message, page = self.notice(response)
        self.assertEqual(location, f"/screen/{cid}?queue=initial")
        self.assertIn("included at initial screening. It is now waiting for full-text screening. You can undo this below.", message)
        self.assertIn("Include in study", page)
        self.assertIn(f">{cid}</a>", self.page("/screen?queue=fulltext"))

        _, response = self.decide(cid, "fulltext", "include", queue="fulltext")
        _, message, page = self.notice(response)
        self.assertIn("Its research ID is NB-000001.", message)
        self.assertIn("NB-000001", self.page("/screen?queue=included"))

        _, response = self.form("/screening/undo", article=cid, queue="fulltext", stage="initial")
        self.assertIn("Undo the full-text inclusion first.", self.notice(response)[1])
        _, response = self.form("/screening/undo", article=cid, queue="fulltext", stage="fulltext")
        _, message, page = self.notice(response)
        self.assertIn("the last decision was undone", message)
        self.assertIn("Undone", page)  # history keeps every event
        self.assertEqual(len(self.sql("SELECT id FROM screening_events")), 3)

    def test_exclusion_needs_reason_and_other_needs_explanation(self):
        cid = self.article()
        self.form("/screening/check")
        _, response = self.decide(cid, "initial", "exclude")
        self.assertEqual(self.notice(response)[1], "Choose a reason for the exclusion. Nothing was changed.")
        _, response = self.decide(cid, "initial", "exclude", reason="other")
        self.assertEqual(self.notice(response)[1], "Explain the reason in the note when you choose Other. Nothing was changed.")
        self.assertEqual(self.sql("SELECT id FROM screening_events"), [])
        _, response = self.decide(cid, "initial", "exclude", reason="not_nb_focus")
        _, _, page = self.notice(response)
        self.assertIn("Excluded: No New Brunswick focus", page)
        self.assertIn(f">{cid}</a>", self.page("/screen?queue=excluded"))

    def test_fulltext_include_needs_complete_text(self):
        cid = self.article(complete=False)
        self.form("/screening/check")
        self.decide(cid, "initial", "include")
        page = self.page(f"/screen/{cid}")
        self.assertIn("Only part of this article", page)
        _, response = self.decide(cid, "fulltext", "include")
        self.assertEqual(self.notice(response)[1], "Full-text inclusion needs the article&#x27;s complete text. Nothing was changed.")

    def test_defer_queue_and_next_article(self):
        first, second = self.article(), self.article()
        self.form("/screening/check")
        page = self.page(f"/screen/{first}?queue=initial")
        self.assertIn(f'href="/screen/{second}?queue=initial" accesskey="n">Next', page)
        self.decide(first, "initial", "defer", queue="initial")
        self.assertIn(f">{first}</a>", self.page("/screen?queue=initial_deferred"))
        # The deferred article has left the queue, so its page offers the next one waiting.
        page = self.page(f"/screen/{first}?queue=initial")
        self.assertIn(f'href="/screen/{second}?queue=initial" accesskey="n">Next', page)

    def test_note_and_date_forms(self):
        cid = self.article(published=None)
        self.form("/screening/check")
        self.assertIn("The original publication date is not confirmed.", self.page(f"/screen/{cid}"))
        _, response = self.form("/screening/date", article=cid, queue="", date="07/03/2024")
        self.assertIn("Nothing was changed", self.notice(response)[1])
        # Review 2026-12-15: a future date is refused (TECH §3, T01).
        _, response = self.form("/screening/date", article=cid, queue="", date="2099-01-01")
        self.assertIn("cannot be in the future", self.notice(response)[1])
        self.assertEqual(self.sql("SELECT published_date FROM articles WHERE collection_id = ?", cid), [(None,)])
        _, response = self.form("/screening/date", article=cid, queue="", date="2024-03-07")
        _, message, page = self.notice(response)
        self.assertIn("Publication date saved and the article was checked again.", message)
        self.assertIn('value="2024-03-07"', page)
        self.assertIn("Meets the automated checks", page)
        _, response = self.form("/screening/note", article=cid, queue="", note="First <b>note</b>")
        _, message, page = self.notice(response)
        self.assertEqual(message, "Note saved.")
        self.assertIn("First &lt;b&gt;note&lt;/b&gt;", page)
        _, response = self.form("/screening/note", article=cid, queue="", note="First <b>note</b>")
        self.assertEqual(self.notice(response)[1], "The note had no changes.")

    def test_values_are_escaped_and_bad_requests_refused(self):
        cid = self.article(headline="<script>alert(1)</script> story")
        self.form("/screening/check")
        page = self.page(f"/screen/{cid}")
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertEqual(self.request("GET", "/screen/ART-999999", headers={"Cookie": COOKIE})[0], HTTPStatus.NOT_FOUND)
        self.assertEqual(self.request("GET", "/screen?queue=nope", headers={"Cookie": COOKIE})[0], HTTPStatus.NOT_FOUND)
        self.assertEqual(self.request("GET", "/screen?other=1", headers={"Cookie": COOKIE})[0], HTTPStatus.NOT_FOUND)
        self.assertEqual(self.request("GET", "/screen")[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.decide("../etc", "initial", "include")[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.decide(cid, "final", "include")[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.decide(cid, "initial", "undo")[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.decide("ART-999999", "initial", "include")[0], HTTPStatus.NOT_FOUND)
        status, _ = self.form("/screening/check", csrf="wrong")
        self.assertEqual(status, HTTPStatus.FORBIDDEN)
        self.assertEqual(self.sql("SELECT id FROM screening_events"), [])


class ShellTest(ScreenTest):
    def test_every_page_has_navigation_with_the_current_page_marked(self):
        for path, label in (("/", "Overview"), ("/collect", "Collect"), ("/screen", "Screen"),
                            ("/reference", "Reference list"), ("/sources", "Sources")):
            page = self.page(path)
            self.assertRegex(page, rf'aria-current=page><svg[^>]*>.*?</svg>{re.escape(label)}<')
            self.assertEqual(page.split("</style>")[1].count("aria-current=page"), 1 if path != "/screen" else 2)  # nav, plus queue tab
            self.assertIn('action="/quit"', page)
            self.assertIn("Skip to content", page)
            self.assertNotIn("<script", page)

    def test_overview_counts_come_from_the_database(self):
        page = self.page("/")
        self.assertIn('<div class="label">Articles saved</div><div class="value">0</div>', page)
        add_manual_url(self.database, "synthetic", "https://examples.invalid/x", "X")
        self.assertIn('<div class="label">Articles saved</div><div class="value">1</div>', self.page("/"))
        self.assertIn("Live collection runs only when you start it", page)

    def test_version_is_shown_and_matches_the_package(self):
        import tomllib
        from pathlib import Path
        from research_collector import __version__
        project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(__version__, project["project"]["version"])
        self.assertIn(f"Version {__version__}", self.page("/"))
