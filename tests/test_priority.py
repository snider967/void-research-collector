"""Download tiers from an address and headline, before any page is opened. Invented addresses."""

import unittest

from research_collector.priority import NB_LIKELY, NOT_ARTICLE, OTHER, download_tier


class DownloadTierTest(unittest.TestCase):
    def test_new_brunswick_sections_are_nb_likely(self):
        for url in ("https://www.ctvnews.ca/atlantic/new-brunswick/article/council-meets-on-budget/",
                    "https://www.cbc.ca/news/canada/new-brunswick/harbour-repairs-1.7000001",
                    "https://globalnews.ca/new-brunswick/news/some-story/"):
            with self.subTest(url=url):
                self.assertEqual(download_tier(url, None), NB_LIKELY)

    def test_nb_places_in_the_address_or_headline_are_nb_likely(self):
        cases = [
            ("https://globalnews.ca/news/1000001/nb-policy-schools-review/", None),
            ("https://globalnews.ca/news/1000002/fredericton-bridge-closure/", None),
            ("https://www.ctvnews.ca/canada/article/ferry-service-returns-to-saint-john/", None),
            ("https://globalnews.ca/news/1000003/x/", "Moncton council votes on transit"),
            ("https://globalnews.ca/news/1000004/x/", "Province reviews Policy 713"),
            ("https://globalnews.ca/news/1000005/x/", "N.B. premier speaks"),
        ]
        for url, title in cases:
            with self.subTest(url=url, title=title):
                self.assertEqual(download_tier(url, title), NB_LIKELY)

    def test_both_keyword_lists_in_the_headline_are_nb_likely(self):
        self.assertEqual(download_tier("https://globalnews.ca/news/1000006/x/",
                                       "Students rally over pronouns policy"), NB_LIKELY)

    def test_other_articles_are_kept_for_later(self):
        for url, title in (("https://globalnews.ca/news/1000007/toronto-transit-fares/", None),
                           ("https://www.ctvnews.ca/atlantic/nova-scotia/article/diesel-price/", None),
                           ("https://globalnews.ca/news/1000008/x/", "Students return to school")):
            with self.subTest(url=url):
                self.assertEqual(download_tier(url, title), OTHER)

    def test_words_must_match_whole(self):
        # "nb" inside another word, "trans" inside "transit": no match.
        self.assertEqual(download_tier("https://globalnews.ca/news/1000009/snbx-transit/", None), OTHER)

    def test_videos_and_non_articles_are_never_downloaded_automatically(self):
        for url in ("https://globalnews.ca/video/1000010/new-brunswick-weather/",
                    "https://www.ctvnews.ca/atlantic/new-brunswick/video/clip-name/",
                    "https://globalnews.ca/halifax/weather/CAXX0001",
                    # robots.txt disallows CTV's old /*-1.* addresses
                    "https://atlantic.ctvnews.ca/new-brunswick-school-story-1.6400000"):
            with self.subTest(url=url):
                self.assertEqual(download_tier(url, None), NOT_ARTICLE)


if __name__ == "__main__":
    unittest.main()
