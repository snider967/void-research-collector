"""Word count, version words-1 (client decision R03 and the technical specification).

Counts the main article body including quotations. Headlines, subtitles,
bylines and separate captions are not passed in. A word is a run of letters
or digits. These count as one word:
- words joined by an apostrophe or hyphen: Don't, Non-binary, trans-inclusive
- numbers with internal points or commas: 3.5, 1,000
- a trailing plus sign: LGBTQIA+, 2SLGBTQIA+
- letter-and-point abbreviations: N.B., U.S., e.g.
Punctuation, symbols and emoji are not words. Words separated by a dash or
slash count separately: "and/or" is two words.

Examples from the specification: New Brunswick 2, Non-binary 1, Don't 1,
Policy 713 2, 2026 1. Changing these rules needs a new version.
"""

import re
import unicodedata

VERSION = "words-1"

_JOINERS = "'’ʼ\\-‐‑"
TOKEN = re.compile(
    r"(?:[^\W\d_]\.){2,}"  # N.B., U.S., e.g.
    rf"|[^\W_]+(?:(?:[{_JOINERS}]|(?<=\d)[.,](?=\d))[^\W_]+)*\+?"
)


def words(text: str) -> list[str]:
    return TOKEN.findall(unicodedata.normalize("NFC", text or ""))


def count_words(text: str) -> int:
    return len(words(text))
