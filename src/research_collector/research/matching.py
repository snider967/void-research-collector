"""Keyword matching with evidence that points back into the original text.

Methods:
- exact: the original text equals the term, ignoring case.
- normalized: equal after Unicode, dash, apostrophe and phrase-separator
  normalization (for example "Two Spirit" or "school-board").
- alias: an approved alias. None are approved yet.
- fuzzy: a near spelling of a single word. Always routed to review.

A match is "accepted" (counts toward a group) or "review" (needs the
researcher). Fuzzy matches and ambiguous contexts are always "review".
Fields are searched separately, so no phrase spans two fields.
"""

from dataclasses import dataclass
import re
import unicodedata

from .criteria import IMPLEMENTATION_SETTINGS, Term, alias_texts, criteria_terms

DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹘﹣－"), "-")
APOSTROPHES = dict.fromkeys(map(ord, "‘’ʼ′＇"), "'")
SPACES = dict.fromkeys(map(ord, "      \t"), " ")
WORD = re.compile(r"[^\W_]+")
SEPARATOR = r"(?:[ -]*\n[ -]*|[ -]+)"


@dataclass(frozen=True)
class Match:
    group: str
    source_entry: str
    term: str
    field: str
    start: int  # offsets in the original field text
    end: int
    surface: str  # the original text that matched
    method: str  # exact, normalized, alias or fuzzy
    status: str  # accepted or review
    note: str | None = None


_PIECES: dict[str, str] = {}  # character -> its normalized form; a pure function, so it is cached


def _piece(character: str) -> str:
    piece = _PIECES.get(character)
    if piece is None:
        piece = unicodedata.normalize("NFKC", character).translate(DASHES).translate(APOSTROPHES)
        piece = _PIECES[character] = piece.translate(SPACES).casefold()
    return piece


_RECENT: dict[str, tuple[str, tuple[int, ...]]] = {}  # the last few texts; geography re-reads the same fields


def normalize_with_map(text: str) -> tuple[str, tuple[int, ...]]:
    """Normalize character by character and map each output character to its source offset."""
    result = _RECENT.get(text)
    if result is None:
        if len(_RECENT) >= 4:
            _RECENT.clear()
        result = _RECENT[text] = _normalize(text)
    return result


def _normalize(text: str) -> tuple[str, tuple[int, ...]]:
    pieces = [_PIECES.get(character) or _piece(character) for character in text]
    normalized = "".join(pieces)
    if len(normalized) == len(text) and all(len(piece) == 1 for piece in pieces):
        return normalized, tuple(range(len(text)))
    offsets: list[int] = []
    for index, piece in enumerate(pieces):
        offsets.extend([index] * len(piece))
    return normalized, tuple(offsets)


def _term_pattern(term: str) -> re.Pattern:
    normalized, _ = normalize_with_map(term)
    words = re.split(r"[ -]+", normalized)
    body = SEPARATOR.join(re.escape(word) for word in words)
    return re.compile(rf"(?<!\w){body}(?!\w)")


def _is_exact_only(term: str) -> bool:
    letters = term.replace("-", "")
    return (
        len(letters) < 5 or not letters.isalpha() or any(character.isupper() for character in term[1:])
        or " " in term or "-" in term
    )


def _damerau_one(a: str, b: str) -> bool:
    """True when a and b differ by exactly one edit (insert, delete, substitute or adjacent swap)."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        return len(diffs) == 2 and diffs[1] == diffs[0] + 1 and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    for i in range(len(longer)):
        if longer[:i] + longer[i + 1:] == shorter:
            return True
    return False


def _tight_one(term: str, word: str) -> bool:
    """For 5 to 7 letter terms: an adjacent swap, or one doubled or undoubled letter."""
    if len(term) == len(word):
        diffs = [i for i in range(len(term)) if term[i] != word[i]]
        return (len(diffs) == 2 and diffs[1] == diffs[0] + 1
                and term[diffs[0]] == word[diffs[1]] and term[diffs[1]] == word[diffs[0]])
    shorter, longer = (term, word) if len(term) < len(word) else (word, term)
    if len(longer) != len(shorter) + 1:
        return False
    for i in range(len(longer)):
        if longer[:i] + longer[i + 1:] == shorter:
            neighbours = longer[i - 1:i] + longer[i + 1:i + 2]
            return longer[i] in neighbours
    return False


def fuzzy_close(term: str, word: str) -> bool:
    if len(term) >= 8:
        return _damerau_one(term, word)
    return _tight_one(term, word)


class Matcher:
    def __init__(self, terms: tuple[Term, ...] | None = None, settings: dict = IMPLEMENTATION_SETTINGS,
                 aliases: frozenset[str] | None = None):
        self.terms = criteria_terms() if terms is None else terms
        self.settings = settings
        self.aliases = alias_texts() if aliases is None else aliases
        self.patterns = [(term, _term_pattern(term.text)) for term in self.terms]
        self.context_terms = {normalize_with_map(t)[0] for t in settings["context_review_terms"]}
        self.all_term_forms = {normalize_with_map(term.text)[0] for term in self.terms}
        fuzzy = settings["fuzzy"]
        self.fuzzy_terms = [
            (term, normalize_with_map(term.text)[0]) for term in self.terms
            if fuzzy["enabled"] and not _is_exact_only(term.text) and term.text not in self.aliases
        ]
        self._fuzzy_cache: dict[str, tuple] = {}  # word -> the fuzzy terms it is close to

    def _close_terms(self, candidate: str) -> tuple:
        close = self._fuzzy_cache.get(candidate)
        if close is None:
            close = tuple(
                term for term, form in self.fuzzy_terms
                if abs(len(form) - len(candidate)) <= 1 and fuzzy_close(form, candidate)
            )
            if len(self._fuzzy_cache) > 200_000:
                self._fuzzy_cache.clear()
            self._fuzzy_cache[candidate] = close
        return close

    def find(self, fields: dict[str, str | None]) -> list[Match]:
        matches: list[Match] = []
        for field, text in fields.items():
            if text:
                matches.extend(self._find_in(field, text))
        return sorted(matches, key=lambda m: (m.field, m.start, m.end, m.group, m.term))

    def _find_in(self, field: str, text: str) -> list[Match]:
        normalized, offsets = normalize_with_map(text)
        found = []
        for term, pattern in self.patterns:
            for hit in pattern.finditer(normalized):
                start, end = offsets[hit.start()], offsets[hit.end() - 1] + 1
                surface = text[start:end]
                if term.text in self.aliases:
                    method = "alias"
                elif surface.casefold() == term.text.casefold():
                    method = "exact"
                else:
                    method = "normalized"
                status, note = "accepted", None
                if hit.group() in self.context_terms:
                    note = self._context_note(text, start, end)
                    if note:
                        status = "review"
                found.append(Match(term.group, term.source_entry, term.text, field, start, end, surface,
                                   method, status, note))
        found.extend(self._fuzzy(field, text, normalized, offsets))
        return found

    @staticmethod
    def _context_note(text: str, start: int, end: int) -> str | None:
        before, after = text[max(0, start - 2):start], text[end:end + 2]
        if (len(after) == 2 and after[0] in "-‐‑" and after[1].isalpha()) or (
                len(before) == 2 and before[1] in "-‐‑" and before[0].isalpha()):
            return "Joined to another word with a hyphen. It may not refer to gender."
        following = re.match(r"[  ]+([^\W\d_])", text[end:])
        if following and following.group(1).isupper():
            return "Followed by a capitalized word, as in a place or road name. It may not refer to gender."
        return None

    def _fuzzy(self, field, text, normalized, offsets) -> list[Match]:
        found = []
        if not self.fuzzy_terms:
            return found
        for word in WORD.finditer(normalized):
            candidate = word.group()
            if candidate in self.all_term_forms or not candidate.isalpha():
                continue
            for term in self._close_terms(candidate):
                    start, end = offsets[word.start()], offsets[word.end() - 1] + 1
                    found.append(Match(term.group, term.source_entry, term.text, field, start, end,
                                       text[start:end], "fuzzy", "review",
                                       f"Spelled close to \"{term.text}\". Confirm it is the same word."))
        return found


def group_results(matches: list[Match], groups: tuple[str, ...]) -> dict[str, str]:
    """met (an accepted match), review (only review matches) or not_met, per group."""
    results = {}
    for group in groups:
        statuses = {match.status for match in matches if match.group == group}
        results[group] = "met" if "accepted" in statuses else "review" if statuses else "not_met"
    return results


def geographic_evidence(fields: dict[str, str | None], settings: dict = IMPLEMENTATION_SETTINGS) -> list[Match]:
    """Highlights New Brunswick evidence. It is never a criterion or a decision."""
    key = tuple(settings["geographic_evidence_terms"])
    matcher = _GEOGRAPHY.get(key)
    if matcher is None:
        terms = tuple(Term("geography", text, text) for text in key)
        no_fuzzy = dict(settings, fuzzy=dict(settings["fuzzy"], enabled=False), context_review_terms=[])
        matcher = _GEOGRAPHY[key] = Matcher(terms, no_fuzzy, frozenset())
    return matcher.find(fields)


_GEOGRAPHY: dict[tuple[str, ...], Matcher] = {}  # built once per term list; matchers hold no per-text state
