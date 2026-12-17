"""Source adapter contracts and the offline sample adapters.

Only adapters whose ``network`` is ``"none"`` exist in this build. Publisher
adapters are added only after their routes are authorized.
"""

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from .errorlog import log_error


@dataclass(frozen=True)
class Candidate:
    url: str
    title_hint: str | None = None
    published_hint: date | None = None  # a date the source states, kept as a hint (not a confirmed date)


@dataclass(frozen=True)
class DiscoveryPage:
    candidates: tuple[Candidate, ...]
    next_checkpoint: int | None  # None when the route reports no further pages


@dataclass(frozen=True)
class RetrievedText:
    body_text: str
    complete: bool
    headline: str | None = None  # read from the page; kept only where the article has none yet
    published: date | None = None
    byline: str | None = None


class AdapterError(Exception):
    """A classified failure. ``error_class`` must be one of database.ERROR_CLASSES."""

    def __init__(self, error_class: str, detail: str, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.error_class = error_class
        self.detail = detail
        self.retry_after = retry_after


class RunStopped(Exception):
    """The researcher pressed Stop before the request was sent. Not a failure: the step is simply not done."""


class DiscoveryAdapter(Protocol):
    version: str
    network: str

    def discover(self, checkpoint: int) -> DiscoveryPage: ...


class RetrievalAdapter(Protocol):
    version: str
    network: str

    def retrieve(self, url: str) -> RetrievedText: ...


SAMPLE_PAGES = (
    (
        Candidate("https://examples.invalid/story/school-board", "Sample school board story"),
        Candidate("https://examples.invalid/story/classroom", "Sample classroom story"),
    ),
    (
        Candidate("https://examples.invalid/story/classroom", "Sample classroom story"),
        Candidate("https://examples.invalid/story/library", "Sample library story"),
    ),
)


@dataclass
class SampleDiscovery:
    """Deterministic offline pages. ``failures`` maps a checkpoint to errors raised in order."""

    pages: tuple[tuple[Candidate, ...], ...] = SAMPLE_PAGES
    failures: dict[int, list[AdapterError]] = field(default_factory=dict)
    version: str = "synthetic-v1"
    network: str = "none"
    calls: int = 0

    def discover(self, checkpoint: int) -> DiscoveryPage:
        self.calls += 1
        pending = self.failures.get(checkpoint)
        if pending:
            raise pending.pop(0)
        if not 0 <= checkpoint < len(self.pages):
            raise AdapterError("invalid_data", "The saved sample checkpoint is unsupported.")
        following = checkpoint + 1
        return DiscoveryPage(self.pages[checkpoint], following if following < len(self.pages) else None)


@dataclass
class SampleRetrieval:
    """Offline article text keyed by URL. Missing URLs raise a classified error."""

    texts: dict[str, RetrievedText] = field(default_factory=dict)
    version: str = "synthetic-v1"
    network: str = "none"
    calls: int = 0

    def retrieve(self, url: str) -> RetrievedText:
        self.calls += 1
        if url not in self.texts:
            raise AdapterError("parser_failure", "No sample text exists for this address.")
        return self.texts[url]


# Offline text for the sample discovery links. The library story is left out
# on purpose, so the retrieval screen shows how an article whose text cannot
# be read stays in the collection for the researcher to resolve.
SAMPLE_TEXTS = {
    "https://examples.invalid/story/school-board": RetrievedText(
        "Sample text. A school board met to discuss a policy for students.\n\n"
        "This paragraph is made up for testing and is not from any publisher.",
        True,
    ),
    "https://examples.invalid/story/classroom": RetrievedText(
        "Sample text. A teacher described a classroom.\n\n"
        "The rest of this made-up article is missing, so it is saved as incomplete.",
        False,
    ),
}


def sample_retrieval() -> SampleRetrieval:
    return SampleRetrieval(dict(SAMPLE_TEXTS))


def unexpected(database: Path, error: Exception) -> AdapterError:
    """An adapter defect, logged without content and described in plain language."""
    log_error(database, error)
    return AdapterError("internal", "An unexpected problem stopped this step. Nothing was lost; the details are in the error log.")
