"""Appearance settings (V052-7): light or dark, the main colour and the highlight colours."""

from http import HTTPStatus
import re

from research_collector import appearance
from research_collector.schedule import settings

from test_app_pages import PageTest

FIELDS = dict(appearance.DEFAULTS)


def luminance(colour: str) -> float:
    colour = colour.lstrip("#")
    if len(colour) == 3:
        colour = "".join(c * 2 for c in colour)
    channels = [int(colour[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(a: str, b: str) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class PresetContrastTest(PageTest):
    def test_every_preset_keeps_aa_contrast_in_light_and_dark(self):
        for accent in appearance.ACCENTS:
            for strength in appearance.STRENGTHS:
                for highlight in appearance.HIGHLIGHTS:
                    values = {**FIELDS, "accent": accent, "mark_strength": strength, "mark_gender": highlight}
                    for dark in (False, True):
                        with self.subTest(accent=accent, strength=strength, highlight=highlight, dark=dark):
                            t = appearance.tokens(values, dark)
                            for background in ("surface", "bg", "sidebar"):
                                self.assertGreaterEqual(contrast(t["accent"], t[background]), 4.5)  # links
                            self.assertGreaterEqual(contrast(t["on-accent"], t["accent"]), 4.5)  # buttons
                            self.assertGreaterEqual(contrast(t["on-accent"], t["accent-hover"]), 4.5)
                            self.assertGreaterEqual(contrast(t["text"], t["accent-soft"]), 4.5)  # notices
                            self.assertGreaterEqual(contrast(t["accent"], t["accent-soft"]), 4.5)  # accent badges
                            self.assertGreaterEqual(contrast(t["text"], t["mark-g"]), 4.5)  # highlighted words

    def test_defaults_match_the_original_colours(self):
        light, dark = appearance.tokens({}, False), appearance.tokens({}, True)
        self.assertEqual((light["accent"], light["mark-g"], light["mark-e"], light["mark-geo"]),
                         ("#0066cc", "#fff0b3", "#d6ebff", "#e3f5e1"))
        self.assertEqual((dark["accent"], dark["mark-g"]), ("#4da3ff", "#5a4a12"))
        self.assertIn("@media (prefers-color-scheme:dark)", appearance.theme_css())
        # Unknown stored values fall back to the defaults rather than breaking the page.
        self.assertEqual(appearance.tokens({"accent": "</style>"}, False)["accent"], "#0066cc")


class AppearancePageTest(PageTest):
    PAGE = "/settings"

    def save(self, **changes):
        return self.form("/settings/appearance", **{**FIELDS, **changes})

    def test_saving_applies_to_every_page_and_reset_restores_the_original(self):
        page = self.page()
        self.assertIn('id="appearance"', page)
        self.assertIn('name="theme" value="system" checked', page)
        _, response = self.save(theme="dark", accent="forest", mark_strength="strong", mark_gender="pink")
        _, page = self.follow(response)
        self.assertIn("Appearance saved.", page)
        self.assertIn('name="accent" value="forest" checked', page)
        self.assertEqual(settings(self.database)["accent"], "forest")
        for path in ("/", "/screen", "/help"):
            other = self.page(path)
            self.assertIn(":root{color-scheme:dark;", other)
            self.assertNotIn("prefers-color-scheme:dark", other)
            self.assertIn("--accent:#7fc4a6", other)
            self.assertIn("--mark-g:#8a2f55", other)
        _, response = self.save(theme="dark", accent="forest", mark_strength="strong", mark_gender="pink")
        self.assertIn("Nothing was changed", self.follow(response)[1])
        _, response = self.form("/settings/appearance/reset")
        _, page = self.follow(response)
        self.assertIn("back to the original colours", page)
        self.assertIn("prefers-color-scheme:dark", page)
        self.assertEqual({k: settings(self.database)[k] for k in FIELDS}, FIELDS)

    def test_light_theme_has_no_dark_rules(self):
        self.save(theme="light")
        page = self.page("/")
        self.assertIn(":root{color-scheme:light;", page)
        self.assertNotIn("prefers-color-scheme:dark", page)

    def test_refusals_change_nothing(self):
        _, response = self.save(mark_education="yellow")  # the same colour as gender terms
        self.assertRegex(self.follow(response)[1], r"<p role='alert'>Choose a different highlight colour for each group")
        _, response = self.save(accent="red")
        self.assertIn("<p role='alert'>Choose one of the options shown. Nothing was changed.", self.follow(response)[1])
        self.assertEqual({k: settings(self.database)[k] for k in FIELDS}, FIELDS)
        status, _ = self.form("/settings/appearance", theme="dark")  # missing fields
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    def test_appearance_needs_the_form_token(self):
        status, _ = self.request("POST", "/settings/appearance", body=b"theme=dark",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertIn(status, (HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN))
        self.assertEqual(settings(self.database)["theme"], "system")

    def test_each_radio_group_is_labelled(self):
        page = self.page()
        section = page[page.index('id="appearance"'):page.index('id="criteria-title"')]
        for legend in ("Light or dark", "Main colour", "Highlight strength", "Gender terms", "Education terms",
                       "Place names"):
            self.assertIn(f"<legend>{legend}</legend>", section)
        self.assertEqual(len(re.findall(r'type="radio" name="accent"', section)), len(appearance.ACCENTS))
