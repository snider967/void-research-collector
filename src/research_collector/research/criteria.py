"""Versioned study criteria, transcribed from the client's Data Collection Plan.

The two keyword lists below are the exact source lists in
docs/REQUIREMENTS.md section 1, including the source spelling LGBGTQIA+.
Do not edit them without Void's approval. A change creates a new criteria
version. Earlier assessments keep the version they were made with.

Approved rules and implementation settings are kept apart. The settings are
developer proposals that still need calibration (docs/RISK_REGISTER.md).
"""

from dataclasses import dataclass
from hashlib import sha256
import json

QUEER_GROUP = "gender"
EDUCATION_GROUP = "education"
GROUPS = (QUEER_GROUP, EDUCATION_GROUP)
GROUP_LABELS = {
    QUEER_GROUP: "Queer and gender-related terms",
    EDUCATION_GROUP: "Education-related terms",
}

SOURCE_GENDER_TERMS = (
    "2SLGBTQIA+", "LGBGTQIA+", "LGBTQ+", "LGBTQ2+", "LGBT", "queer", "transgender", "trans",
    "non-binary/nonbinary", "Two-Spirit", "gender identity", "gender expression", "sexual orientation",
    "pronouns", "gender diversity", "gender ideology", "SOGI",
)
SOURCE_EDUCATION_TERMS = (
    "education", "school/schools", "student/students", "teacher/teachers", "curriculum",
    "sex education", "sexual education", "sexuality education", "school board", "school district",
    "public education", "classroom", "parental rights", "school policy", "Policy 713", "school library",
    "books",
)

APPROVED_RULES = {
    "study_period": ["2023-01-01", "2026-12-31"],
    "language": "English",
    "keyword_rule": "At least one keyword from each list",
    "fields": ["headline", "subtitle", "body"],
    "lists": {QUEER_GROUP: list(SOURCE_GENDER_TERMS), EDUCATION_GROUP: list(SOURCE_EDUCATION_TERMS)},
    "slash_alternatives": "Each alternative is matched as its own term. The source notation is kept.",
    "aliases": {},  # none approved yet; each alias needs Void's approval
}

IMPLEMENTATION_SETTINGS = {
    "matching_version": "match-1",
    "normalization": "NFKC and case folding per character, Unicode dashes, apostrophes and spaces unified",
    "phrase_separators": "spaces, hyphens or one line break between the words of a phrase",
    "boundaries": "a match may not touch another letter, digit or underscore",
    "fuzzy": {
        "enabled": True,
        "outcome": "review only",
        "single_words_only": True,
        "exact_only": "terms under 5 letters, and terms with capitals after the first letter, digits or +",
        "5_to_7_letters": "one adjacent transposition, or one doubled or undoubled letter",
        "8_or_more_letters": "one edit, including an adjacent transposition",
    },
    # The technical specification names trans-Canadian as an ambiguous
    # contextual match. These terms go to review when they join another
    # word with a hyphen, or come before a capitalized word.
    "context_review_terms": ["trans"],
    "geographic_evidence_terms": [
        "New Brunswick", "N.B.", "NB", "New Brunswicker", "New Brunswickers", "Fredericton", "Moncton",
        "Saint John", "Dieppe", "Riverview", "Bathurst", "Miramichi", "Edmundston", "Campbellton",
        "Sackville", "Oromocto", "Quispamsis", "Rothesay", "Shediac", "Woodstock", "Sussex",
        "Anglophone South", "Anglophone East", "Anglophone West", "Anglophone North",
        "Francophone Sud", "Francophone Nord-Est", "Francophone Nord-Ouest", "Policy 713",
    ],
    "language_version": "lang-1",
    "word_count_version": "words-1",
    "duplicate_version": "dup-1",
}


@dataclass(frozen=True)
class Term:
    group: str
    source_entry: str  # exactly as written in the source list
    text: str  # one match term after expanding slash alternatives


def expand(entry: str) -> tuple[str, ...]:
    """Split slash-separated source alternatives into separate terms."""
    return tuple(part.strip() for part in entry.split("/") if part.strip())


def criteria_terms(rules: dict = APPROVED_RULES) -> tuple[Term, ...]:
    terms = []
    for group in GROUPS:
        for entry in rules["lists"][group]:
            terms.extend(Term(group, entry, text) for text in expand(entry))
        for alias, target in sorted(rules.get("aliases", {}).get(group, {}).items()):
            terms.append(Term(group, target, alias))
    return tuple(terms)


def alias_texts(rules: dict = APPROVED_RULES) -> frozenset[str]:
    return frozenset(
        alias for group in GROUPS for alias in rules.get("aliases", {}).get(group, {})
    )


def criteria_document() -> dict:
    return {"approved_rules": APPROVED_RULES, "implementation_settings": IMPLEMENTATION_SETTINGS}


def criteria_json(document: dict | None = None) -> str:
    return json.dumps(document or criteria_document(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def criteria_hash(document: dict | None = None) -> str:
    return sha256(criteria_json(document).encode("utf-8")).hexdigest()


def algorithm_versions(settings: dict = IMPLEMENTATION_SETTINGS) -> str:
    return "+".join(settings[key] for key in (
        "matching_version", "language_version", "word_count_version",
    ))
