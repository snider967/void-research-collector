"""The Automatic collection panel on Collect. No network: the collector is replaced by a stand-in."""

from http import HTTPStatus

from research_collector.live_collection import LaneStatus, LANES, route_switches
from test_app_pages import PageTest


class StandInCollector:
    def __init__(self):
        self.started = self.stopped = 0
        self.alive = False

    def running(self):
        return self.alive

    def start(self):
        self.started += 1
        self.alive = True
        return True

    def stop(self):
        self.stopped += 1
        self.alive = False

    def status(self):
        return {lane: LaneStatus() for lane in LANES}


class LivePanelTest(PageTest):
    PAGE = "/collect"

    def setUp(self):
        super().setUp()
        self.stand_in = StandInCollector()
        self.server.collector = self.stand_in

    def live(self, **fields):
        return self.form("/live", **{"action": "", "route": "", "value": "", **fields})

    def test_refresh_reloads_the_page_rather_than_jumping_within_it(self):
        # After any button the page is at /collect#live, where a link to
        # /collect#live would only scroll, not reload.
        page = self.page()
        self.assertIn('<a href="/collect">Refresh</a>', page)

    def test_every_route_starts_off_and_can_be_switched(self):
        page = self.page()
        self.assertIn("Automatic collection", page)
        self.assertTrue(all(not on for *_, on in route_switches(self.database)))
        _, response = self.live(action="switch", route="ctv:sitemap", value="on")
        self.assertIn("Location: /collect#live", response)
        self.assertIn(("ctv", "sitemap"), {(s, k) for s, k, _, on in route_switches(self.database) if on})

    def test_unapproved_routes_and_unknown_values_are_refused(self):
        for fields in ({"action": "switch", "route": "cbc:article-pages", "value": "on"},
                       {"action": "switch", "route": "ctv:sitemap", "value": "maybe"},
                       {"action": "scope", "value": "everything"},
                       {"action": "launch"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.live(**fields)[0], HTTPStatus.BAD_REQUEST)

    def test_start_needs_a_route_switched_on(self):
        _, response = self.live(action="start")
        _, page = self.follow(response)
        self.assertEqual(self.stand_in.started, 0)
        self.assertIn("Turn on at least one route", page)
        self.live(action="switch", route="global:news-sitemap", value="on")
        self.live(action="start")
        self.assertEqual(self.stand_in.started, 1)
        self.assertIn("Collecting now.", self.page())
        self.live(action="stop")
        self.assertEqual(self.stand_in.stopped, 1)

    def test_download_choice_is_saved(self):
        self.live(action="scope", value="all")
        self.assertIn('value="all" checked', self.page())

    def test_the_page_has_no_scripts(self):
        self.assertNotIn("<script", self.page())
