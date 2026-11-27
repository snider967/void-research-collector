"""Appearance settings: light or dark, the main colour and the highlight colours.

Void asked for colour customization (V052-7, November 27). Every choice is a
fixed, named preset rather than a free colour picker, so text always keeps at
least WCAG AA contrast (4.5:1) in both light and dark appearance; the tests
check every preset. The settings live in the app's settings table, so they are
part of backups, and they only change how pages look, never any data.
"""

from __future__ import annotations

# Base tokens for each appearance. The accent and highlight tokens are added
# from the chosen presets.
LIGHT = {
    "bg": "#f5f5f7", "sidebar": "#ececef", "surface": "#fff", "surface-2": "#f9f9fb", "text": "#1d1d1f",
    "muted": "#6e6e73", "border": "#d8d8dd", "hairline": "rgba(0,0,0,.08)",
    "ok": "#1f7a35", "ok-soft": "#e5f4e8", "warn": "#9a4a00", "warn-soft": "#fdf0e1", "bad": "#c4001a",
    "bad-soft": "#fde8ea", "info": "#5b3cc4", "info-soft": "#efebfb",
    "shadow": "0 1px 2px rgba(0,0,0,.05),0 1px 1px rgba(0,0,0,.03)", "on-accent": "#fff",
}
DARK = {
    "bg": "#1c1c1e", "sidebar": "#232326", "surface": "#2c2c2e", "surface-2": "#323235", "text": "#f5f5f7",
    "muted": "#a1a1a6", "border": "#48484a", "hairline": "rgba(255,255,255,.09)",
    "ok": "#5fd17a", "ok-soft": "#1f3a26", "warn": "#ffb35c", "warn-soft": "#3d2c17", "bad": "#ff6b6b",
    "bad-soft": "#41201f", "info": "#b9a5ff", "info-soft": "#2e2847",
    "shadow": "0 1px 2px rgba(0,0,0,.4)", "on-accent": "#0b1220",
}

# name: (label, (light accent, hover, soft), (dark accent, hover, soft))
ACCENTS = {
    "blue": ("Blue", ("#0066cc", "#0058b0", "#e8f1fc"), ("#4da3ff", "#6cb3ff", "#1d3550")),
    "forest": ("Forest green", ("#35594c", "#2b493e", "#e6efea"), ("#7fc4a6", "#98d2b8", "#1f3a30")),
    "teal": ("Teal", ("#00707a", "#005c64", "#e0f2f3"), ("#4fc9d4", "#72d6df", "#163b3f")),
    "purple": ("Purple", ("#6b3fc4", "#5a32a8", "#efe9fb"), ("#b79cff", "#c8b3ff", "#2e2847")),
    "rose": ("Rose", ("#b0244f", "#951d42", "#fbe7ed"), ("#ff8fb0", "#ffa8c2", "#44202c")),
    "graphite": ("Graphite", ("#4a4a50", "#3a3a3f", "#ececef"), ("#c7c7cc", "#d8d8dc", "#3a3a3d")),
}

# name: (label, {strength: (light, dark)})
HIGHLIGHTS = {
    "yellow": ("Yellow", {"soft": ("#fff0b3", "#5a4a12"), "strong": ("#ffd84d", "#7a6200")}),
    "blue": ("Blue", {"soft": ("#d6ebff", "#1b3d5e"), "strong": ("#9fd0ff", "#1f5d99")}),
    "green": ("Green", {"soft": ("#e3f5e1", "#22422a"), "strong": ("#a8e6a1", "#2f6b3a")}),
    "pink": ("Pink", {"soft": ("#fde2ec", "#5a2338"), "strong": ("#ffb3cf", "#8a2f55")}),
    "orange": ("Orange", {"soft": ("#ffe1c2", "#5c3514"), "strong": ("#ffc285", "#7f4310")}),
    "purple": ("Purple", {"soft": ("#ebe2fb", "#3d2c5e"), "strong": ("#cdb8ff", "#5e3fa0")}),
}

THEMES = {"system": "Follow the Mac's setting", "light": "Always light", "dark": "Always dark"}
STRENGTHS = {"soft": "Soft (easier on the eyes)", "strong": "Strong (easier to spot)"}
# Setting key -> the highlight group it colours, in the order shown.
MARK_KEYS = {"mark_gender": "Gender terms", "mark_education": "Education terms", "mark_geography": "Place names"}

DEFAULTS = {"theme": "system", "accent": "blue", "mark_gender": "yellow", "mark_education": "blue",
            "mark_geography": "green", "mark_strength": "soft"}
CHOICES = {"theme": tuple(THEMES), "accent": tuple(ACCENTS), "mark_strength": tuple(STRENGTHS),
           **{key: tuple(HIGHLIGHTS) for key in MARK_KEYS}}


def tokens(values: dict[str, str], dark: bool) -> dict[str, str]:
    """Every colour token for one appearance, with unknown values falling back to the defaults."""
    pick = lambda key: values.get(key) if values.get(key) in CHOICES[key] else DEFAULTS[key]
    result = dict(DARK if dark else LIGHT)
    accent, hover, soft = ACCENTS[pick("accent")][2 if dark else 1]
    result.update({"accent": accent, "accent-hover": hover, "accent-soft": soft})
    strength = pick("mark_strength")
    for key, token in (("mark_gender", "mark-g"), ("mark_education", "mark-e"), ("mark_geography", "mark-geo")):
        result[token] = HIGHLIGHTS[pick(key)][1][strength][1 if dark else 0]
    return result


def _block(values: dict[str, str], dark: bool) -> str:
    return ";".join(f"--{name}:{value}" for name, value in tokens(values, dark).items())


def theme_css(values: dict[str, str] | None = None) -> str:
    """The :root rules for the chosen appearance (defaults when values is None)."""
    values = values or {}
    theme = values.get("theme") if values.get("theme") in THEMES else "system"
    if theme == "light":
        return f":root{{color-scheme:light;--radius:12px;{_block(values, False)}}}"
    if theme == "dark":
        return f":root{{color-scheme:dark;--radius:12px;{_block(values, True)}}}"
    return (f":root{{color-scheme:light dark;--radius:12px;{_block(values, False)}}}"
            f"@media (prefers-color-scheme:dark){{:root{{{_block(values, True)}}}}}")


def duplicate_highlights(values: dict[str, str]) -> bool:
    chosen = [values[key] for key in MARK_KEYS]
    return len(set(chosen)) != len(chosen)
