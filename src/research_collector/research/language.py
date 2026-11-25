"""A small deterministic English check, version lang-1.

It compares the share of common English and French function words. New
Brunswick is bilingual, so French is the main non-English case. The result
is "english", "not_english" or "uncertain". Only a clear result counts as
evidence. Short, mixed or other-language text is "uncertain", which sends
the article to review instead of excluding it.
"""

from dataclasses import dataclass
import re

VERSION = "lang-1"
MIN_WORDS = 30

# Words that are common in one language and rare in the other. Shared forms
# such as "a", "on", "plus" and "en" are left out of both lists.
ENGLISH = frozenset("""
the and of to in is that for it with as was are be by this at from or have an they but not has
were which their will said he she his her we been would who more about there what when also than
its into after over had our you can these those them only because could should
""".split())
FRENCH = frozenset("""
le la les de des du et est un une que qui dans pour pas sur au aux avec ce cette il elle ont sont
été par ses leur leurs nous vous mais ou où aussi être fait été comme selon entre très sans
""".split())
WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?")


@dataclass(frozen=True)
class LanguageResult:
    label: str
    words: int
    english_share: float
    french_share: float
    version: str = VERSION

    def as_dict(self) -> dict:
        return {"label": self.label, "words": self.words, "english_share": round(self.english_share, 3),
                "french_share": round(self.french_share, 3), "version": self.version}


def detect(text: str) -> LanguageResult:
    words = [word.casefold() for word in WORD.findall(text or "")]
    total = len(words)
    if total == 0:
        return LanguageResult("uncertain", 0, 0.0, 0.0)
    english = sum(word in ENGLISH for word in words) / total
    french = sum(word in FRENCH for word in words) / total
    if total < MIN_WORDS:
        label = "uncertain"
    elif english >= 0.20 and french < 0.05:
        label = "english"
    elif french >= 0.15 and english < 0.05:
        label = "not_english"
    else:
        label = "uncertain"
    return LanguageResult(label, total, english, french)
