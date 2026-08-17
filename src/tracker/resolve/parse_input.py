"""Working out what the user actually typed.

`tracker add` accepts a profile link, a bare identifier, or a name with optional hints
("Jane Zhang, KIT"). This module is pure string handling — no network, no model — so the
common case (a link to a profile) resolves without any guessing at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..models import SourceName
from ..sources.base import Hints
from ..textutil import normalize_orcid

_BARE_ORCID = re.compile(r"^\s*(\d{4}-\d{4}-\d{4}-\d{3}[\dxX])\s*$")
_BARE_OPENALEX = re.compile(r"^\s*(A\d{6,})\s*$", re.IGNORECASE)
_URL = re.compile(r"^\s*(https?://|www\.)", re.IGNORECASE)

# Profile links we recognise but cannot use as a source of works.
_UNSUPPORTED = {
    "scholar.google": "Google Scholar has no usable API and blocks scraping",
    "researchgate.net": "ResearchGate does not expose a public API",
    "linkedin.com": "LinkedIn is not a bibliographic source",
}


@dataclass(slots=True)
class ParsedInput:
    raw: str
    name: str | None = None
    source: SourceName | None = None
    author_id: str | None = None
    hints: Hints = field(default_factory=Hints)
    note: str | None = None  # explanation when we recognised but cannot use the input

    @property
    def is_direct(self) -> bool:
        """True when the input named a specific author record at a specific source."""
        return self.source is not None and self.author_id is not None


def parse_input(raw: str, *, adapters: dict[SourceName, object] | None = None, hints: Hints | None = None) -> ParsedInput:
    """Classify the input. `adapters` supply the per-source URL parsers."""
    text = raw.strip()
    parsed = ParsedInput(raw=text, hints=hints or Hints())

    orcid = _BARE_ORCID.match(text)
    if orcid:
        parsed.source = SourceName.ORCID
        parsed.author_id = normalize_orcid(orcid.group(1))
        parsed.hints.orcid = parsed.author_id
        return parsed

    openalex = _BARE_OPENALEX.match(text)
    if openalex:
        parsed.source = SourceName.OPENALEX
        parsed.author_id = openalex.group(1).upper()
        return parsed

    if _URL.match(text) or "/" in text and "." in text:
        return _parse_url(text, parsed, adapters or {})

    name, inline_hints = _split_hints(text)
    parsed.name = name
    if inline_hints and not parsed.hints.affiliation:
        parsed.hints.affiliation = inline_hints
    return parsed


def _parse_url(text: str, parsed: ParsedInput, adapters: dict[SourceName, object]) -> ParsedInput:
    lowered = text.lower()
    for fragment, reason in _UNSUPPORTED.items():
        if fragment in lowered:
            parsed.note = f"{fragment} is not a supported source: {reason}"
            return parsed

    for source, adapter in adapters.items():
        author_id = adapter.parse_url(text)  # type: ignore[attr-defined]
        if author_id:
            parsed.source = source
            parsed.author_id = author_id
            if source == SourceName.ORCID:
                parsed.hints.orcid = author_id
            return parsed

    parsed.hints.homepage = text
    parsed.note = "link is not a recognised author profile; searching by name instead"
    return parsed


def _split_hints(text: str) -> tuple[str, str | None]:
    """'Jane Zhang, KIT' -> ('Jane Zhang', 'KIT'); 'Zhang, Jane' stays one name."""
    if "," not in text:
        return text, None
    head, tail = (part.strip() for part in text.split(",", 1))
    if not tail:
        return head, None
    # A trailing single capitalised word is far more likely a given name than an
    # affiliation: 'Zhang, Jane' is one person, 'Zhang, KIT' is a hint.
    tail_words = tail.split()
    looks_like_given_name = len(tail_words) == 1 and tail_words[0].istitle() and not tail_words[0].isupper()
    if looks_like_given_name:
        return f"{tail} {head}", None
    return head, tail
