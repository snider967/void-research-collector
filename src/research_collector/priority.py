"""Download order for discovered links (ADR 2026-12-16), decided from the address and headline only.

Tier 0, New Brunswick likely: downloaded automatically. Tier 1, other:
saved and counted, downloaded when the researcher asks. Tier 2, videos and
other non-article pages, and addresses robots.txt forbids: never downloaded
automatically.

A tier is an order, not a decision. It never screens an article out:
screening and counts still use the full text and the approved criteria.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from .research.criteria import IMPLEMENTATION_SETTINGS, SOURCE_EDUCATION_TERMS, SOURCE_GENDER_TERMS, expand

NB_LIKELY, OTHER, NOT_ARTICLE = 0, 1, 2

NB_SECTIONS = ("/new-brunswick/", "/canada/new-brunswick/", "/atlantic/new-brunswick/")
# Addresses that are not articles, by publisher path.
NOT_ARTICLE_PATHS = re.compile(r"/(video|videos|weather|gallery|photos|podcasts?|live|tag|author)(/|$)")
CTV_OLD_ADDRESS = re.compile(r"-1\.\d+")  # disallowed in CTV's robots.txt (/*-1.*)
CTV_HOSTS = ("ctvnews.ca", "www.ctvnews.ca", "atlantic.ctvnews.ca")


def _words(text: str) -> str:
    text = re.sub(r"[^a-z0-9.+]+", " ", text.lower().replace("n.b.", " nb "))
    return f" {' '.join(text.split())} "


def _phrases(terms) -> tuple[str, ...]:
    return tuple(_words(text).strip() for term in terms for text in expand(term))


NB_TERMS = _phrases(IMPLEMENTATION_SETTINGS["geographic_evidence_terms"])
GENDER_TERMS = _phrases(SOURCE_GENDER_TERMS)
EDUCATION_TERMS = _phrases(SOURCE_EDUCATION_TERMS)


def _has(words: str, phrases: tuple[str, ...]) -> bool:
    return any(phrase and f" {phrase} " in words for phrase in phrases)


def download_tier(url: str, title: str | None) -> int:
    parts = urlsplit(url)
    path = unquote(parts.path).lower()
    host = (parts.hostname or "").lower()
    if NOT_ARTICLE_PATHS.search(path) or host in CTV_HOSTS and CTV_OLD_ADDRESS.search(path):
        return NOT_ARTICLE
    if any(section in path for section in NB_SECTIONS):
        return NB_LIKELY
    words = _words(path.replace("-", " ").replace("/", " ") + " " + (title or ""))
    if _has(words, NB_TERMS) or _has(words, GENDER_TERMS) and _has(words, EDUCATION_TERMS):
        return NB_LIKELY
    return OTHER
