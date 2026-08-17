"""Merging a newly fetched record into the one we already hold.

Each field has a source precedence order: the record from the higher-ranked source wins,
and `field_provenance` remembers which source that was, so a later pull from a
lower-ranked source cannot quietly overwrite better data.

Merging also reports *conflicts* — sources disagreeing on year, venue or author count.
Conflicts do not block the merge; they are handed to the flag stage, which decides
whether the verification agent needs to look at the record.

`paper_id` never changes on merge. A record that started life with a hash-based id keeps
it even once a DOI shows up, so ids stay stable for anything referencing them; the DOI
is still recorded in `ids` and indexed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime

from rapidfuzz import fuzz

from ..models import Flag, Paper, PaperIds, SourceName, Venue, VenueType, Version, WorkType
from ..textutil import normalize_title

# Bibliographic facts a preprint record must never contribute to a published one.
PREPRINT_MUST_NOT_SET = frozenset({"venue", "work_type", "publication_date", "year"})

# Lower index wins. Sources not listed for a field rank last.
FIELD_PRECEDENCE: dict[str, tuple[SourceName, ...]] = {
    "title": (SourceName.CROSSREF, SourceName.DBLP, SourceName.KITOPEN, SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.ARXIV),
    "venue": (SourceName.CROSSREF, SourceName.DBLP, SourceName.KITOPEN, SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.ARXIV),
    "abstract": (SourceName.SEMANTIC_SCHOLAR, SourceName.OPENALEX, SourceName.ARXIV, SourceName.CROSSREF),
    "authors": (SourceName.CROSSREF, SourceName.KITOPEN, SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.DBLP, SourceName.ARXIV),
    "topics": (SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.ARXIV),
    "open_access": (SourceName.OPENALEX, SourceName.ARXIV, SourceName.CROSSREF),
    "citations": (SourceName.SEMANTIC_SCHOLAR, SourceName.OPENALEX, SourceName.CROSSREF),
    "work_type": (SourceName.CROSSREF, SourceName.DBLP, SourceName.KITOPEN, SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.ARXIV),
    "publication_date": (SourceName.CROSSREF, SourceName.OPENALEX, SourceName.DBLP, SourceName.ARXIV),
    "year": (SourceName.CROSSREF, SourceName.OPENALEX, SourceName.DBLP, SourceName.ARXIV),
    "urls": (SourceName.OPENALEX, SourceName.ARXIV, SourceName.CROSSREF, SourceName.SEMANTIC_SCHOLAR),
    "is_retracted": (SourceName.CROSSREF, SourceName.OPENALEX),
}

# Fields whose value, once it comes from Crossref via a DOI, is treated as settled.
DOI_AUTHORITATIVE_FIELDS = frozenset({"venue", "publication_date", "year", "work_type", "is_retracted"})

VENUE_CONFLICT_SIMILARITY = 0.8
AUTHOR_COUNT_CONFLICT = 2
YEAR_CONFLICT = 1
# Above this, author lists are routinely truncated ("and 84 others") by some sources.
LARGE_AUTHOR_LIST = 20


@dataclass(slots=True)
class MergeOutcome:
    paper: Paper
    changed_fields: list[str] = dataclass_field(default_factory=list)
    conflicts: list[str] = dataclass_field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.changed_fields)


def rank(field_name: str, source: SourceName | str | None) -> int:
    order = FIELD_PRECEDENCE.get(field_name, ())
    if source is None:
        return len(order) + 1
    try:
        return order.index(SourceName(source))
    except ValueError:
        return len(order) + 1


def primary_source(paper: Paper) -> SourceName | None:
    return paper.sources[0].source if paper.sources else None


def merge_paper(existing: Paper, incoming: Paper, *, now: datetime) -> MergeOutcome:
    """Fold `incoming` into a copy of `existing` and report what changed."""
    merged = existing.model_copy(deep=True)
    outcome = MergeOutcome(paper=merged)
    source = primary_source(incoming)
    if source is None:
        return outcome

    _detect_conflicts(existing, incoming, outcome)
    _merge_ids(merged, incoming.ids, outcome)
    _merge_versions(merged, incoming, outcome, source)

    # A preprint that folds into a published record contributes its abstract and its ids,
    # never its bibliography: the posting year and the preprint server are facts about the
    # posting, not about the paper. Without this the merged record's year depended on
    # which source happened to be fetched first.
    skip = PREPRINT_MUST_NOT_SET if _is_preprint(incoming) and not _is_preprint(merged) else frozenset()

    for field_name in (
        "title",
        "abstract",
        "venue",
        "authors",
        "topics",
        "open_access",
        "citations",
        "work_type",
        "publication_date",
        "year",
        "urls",
        "is_retracted",
    ):
        if field_name in skip:
            continue
        _merge_field(merged, incoming, field_name, source, outcome)

    # `title_norm` is the dedupe key, so it has to follow whichever title won above.
    # Leaving it stale lets a record display one title and match on another.
    merged.title_norm = normalize_title(merged.title)

    _merge_collections(merged, incoming)
    _merge_short_name(merged, incoming)
    _merge_sources(merged, incoming)
    _merge_flags(merged, incoming)
    merged.tracked_for = sorted(set(merged.tracked_for) | set(incoming.tracked_for))
    merged.first_seen = min(merged.first_seen, incoming.first_seen)
    if outcome.changed:
        merged.last_updated = now
    return outcome


# --------------------------------------------------------------------------------------
# Field-by-field
# --------------------------------------------------------------------------------------


def _is_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, dict, str)) and not value:
        return True
    return False


def _merge_field(merged: Paper, incoming: Paper, field_name: str, source: SourceName, outcome: MergeOutcome) -> None:
    new_value = getattr(incoming, field_name)
    if _is_empty(new_value):
        return
    # A default work_type carries no information; do not let it displace a real one.
    if field_name == "work_type" and new_value == WorkType.OTHER:
        return
    if field_name == "is_retracted" and new_value is False:
        return
    if field_name == "citations" and new_value.count == 0:
        return

    current = getattr(merged, field_name)
    current_source = merged.field_provenance.get(field_name)

    if _is_empty(current):
        _apply(merged, field_name, new_value, source, outcome)
        return

    incoming_rank = rank(field_name, source)
    current_rank = rank(field_name, current_source)

    # Crossref speaks for the DOI record; nothing downgrades those fields.
    if field_name in DOI_AUTHORITATIVE_FIELDS and current_source == SourceName.CROSSREF and source != SourceName.CROSSREF:
        return

    if field_name == "topics":
        _merge_topics(merged, incoming, outcome)
        return

    if incoming_rank < current_rank and current != new_value:
        _apply(merged, field_name, new_value, source, outcome)
    elif field_name == "citations" and source == SourceName.SEMANTIC_SCHOLAR:
        # Citation counts are a moving number, not a fact about the paper: always refresh
        # from the highest-precedence source that reported one.
        _apply(merged, field_name, new_value, source, outcome)


def _apply(merged: Paper, field_name: str, value: object, source: SourceName, outcome: MergeOutcome) -> None:
    setattr(merged, field_name, value)
    merged.field_provenance[field_name] = str(source)
    if field_name not in outcome.changed_fields:
        outcome.changed_fields.append(field_name)


def _merge_topics(merged: Paper, incoming: Paper, outcome: MergeOutcome) -> None:
    """Topics are additive across sources, deduped by lowercased label."""
    seen = {topic.label.lower() for topic in merged.topics}
    added = [topic for topic in incoming.topics if topic.label.lower() not in seen]
    if added:
        merged.topics = merged.topics + added
        if "topics" not in outcome.changed_fields:
            outcome.changed_fields.append("topics")


def _merge_ids(merged: Paper, incoming_ids: PaperIds, outcome: MergeOutcome) -> None:
    for field_name, value in incoming_ids.model_dump(exclude_none=True).items():
        if getattr(merged.ids, field_name) is None:
            setattr(merged.ids, field_name, value)
            if "ids" not in outcome.changed_fields:
                outcome.changed_fields.append("ids")
        elif getattr(merged.ids, field_name) != value:
            outcome.conflicts.append(f"{field_name} differs: {getattr(merged.ids, field_name)!r} vs {value!r}")


def _merge_short_name(merged: Paper, incoming: Paper) -> None:
    """Keep the acronym a source like DBLP supplies, even when another source wins the
    venue field with the full proceedings title."""
    if merged.venue is None or incoming.venue is None or merged.venue.short_name:
        return
    candidate = incoming.venue.short_name or incoming.venue.name
    if candidate and _looks_like_an_acronym(_clean_venue_name(candidate)) and len(merged.venue.name) > 25:
        merged.venue = merged.venue.model_copy(update={"short_name": _clean_venue_name(candidate).upper()})


def _merge_versions(merged: Paper, incoming: Paper, outcome: MergeOutcome, source: SourceName) -> None:
    """Keep the published record as the paper and file the preprint under `versions`."""
    incoming_is_preprint = _is_preprint(incoming) or bool(incoming.ids.arxiv_id)
    merged_is_preprint = merged.work_type == WorkType.PREPRINT

    if incoming_is_preprint and not merged_is_preprint:
        _record_version(merged, incoming, outcome)
    elif merged_is_preprint and not incoming_is_preprint and incoming.ids.doi:
        # The published version has arrived: demote what we held to a version entry and
        # take its bibliography wholesale. Applying only `work_type` left the record
        # typed as a journal article while still showing the posting's year and CoRR as
        # its venue — so the same paper looked different depending on fetch order.
        _record_version(merged, merged, outcome)
        for field_name in ("work_type", *sorted(PREPRINT_MUST_NOT_SET)):
            value = getattr(incoming, field_name)
            if not _is_empty(value):
                _apply(merged, field_name, value, source, outcome)


def _record_version(merged: Paper, preprint: Paper, outcome: MergeOutcome) -> None:
    key = preprint.ids.arxiv_id or preprint.ids.doi
    if key and any((v.ids.arxiv_id or v.ids.doi) == key for v in merged.versions):
        return
    merged.versions = merged.versions + [
        Version(
            ids=PaperIds(arxiv_id=preprint.ids.arxiv_id, doi=preprint.ids.doi if not merged.ids.doi else None),
            published_on=preprint.publication_date,
            venue=preprint.venue,
            work_type=WorkType.PREPRINT,
        )
    ]
    if "versions" not in outcome.changed_fields:
        outcome.changed_fields.append("versions")


def _merge_collections(merged: Paper, incoming: Paper) -> None:
    """Collection membership is additive: each repository speaks only for its own tags."""
    extra = [label for label in incoming.collections if label not in merged.collections]
    if extra:
        merged.collections = sorted(merged.collections + extra)


def _merge_sources(merged: Paper, incoming: Paper) -> None:
    by_source = {ref.source: ref for ref in merged.sources}
    for ref in incoming.sources:
        by_source[ref.source] = ref
    merged.sources = sorted(by_source.values(), key=lambda ref: str(ref.source))


def _merge_flags(merged: Paper, incoming: Paper) -> None:
    seen = {(flag.code, flag.detail) for flag in merged.flags}
    extra: list[Flag] = [flag for flag in incoming.flags if (flag.code, flag.detail) not in seen]
    if extra:
        merged.flags = merged.flags + extra


# --------------------------------------------------------------------------------------
# Conflict detection (input to the flag stage)
# --------------------------------------------------------------------------------------


def _detect_conflicts(existing: Paper, incoming: Paper, outcome: MergeOutcome) -> None:
    left_source = primary_source(existing)
    right_source = primary_source(incoming)
    label = f"{left_source} vs {right_source}"
    preprint_pair = _is_preprint(existing) != _is_preprint(incoming)

    # A preprint posted in 2019 and published in 2022 is one work with two dates, not two
    # sources contradicting each other; `_merge_versions` already models that.
    if not preprint_pair and abs(existing.year - incoming.year) > YEAR_CONFLICT:
        outcome.conflicts.append(f"year disagreement ({label}): {existing.year} vs {incoming.year}")

    if venues_conflict(existing.venue, incoming.venue):
        outcome.conflicts.append(
            f"venue disagreement ({label}): {existing.venue.name!r} vs {incoming.venue.name!r}"  # type: ignore[union-attr]
        )

    _detect_author_conflict(existing, incoming, label, outcome)


def _is_preprint(paper: Paper) -> bool:
    return paper.work_type == WorkType.PREPRINT or (paper.venue is not None and _is_preprint_venue(paper.venue))


def _detect_author_conflict(existing: Paper, incoming: Paper, label: str, outcome: MergeOutcome) -> None:
    if not existing.authors or not incoming.authors:
        return
    counts = (len(existing.authors), len(incoming.authors))
    # A single-author record is a stub (an ORCID work summary lists no coauthors at all),
    # and long author lists get truncated differently by every source, so neither says
    # anything about who actually wrote the paper.
    if min(counts) <= 1 or max(counts) >= LARGE_AUTHOR_LIST:
        return
    if abs(counts[0] - counts[1]) > AUTHOR_COUNT_CONFLICT:
        outcome.conflicts.append(f"author count disagreement ({label}): {counts[0]} vs {counts[1]}")


# Names different sources use for the same preprint server.
PREPRINT_ALIASES = frozenset({"arxiv", "corr", "biorxiv", "medrxiv", "ssrn", "hal", "chemrxiv", "preprint"})


def venues_conflict(left: Venue | None, right: Venue | None) -> bool:
    """True only when two sources genuinely disagree about where a paper appeared.

    Not a disagreement: a preprint server against a journal (that is the preprint/published
    pair, which `_merge_versions` handles), an acronym against a full conference name, or a
    dotted abbreviation against its expansion.
    """
    if left is None or right is None:
        return False
    if _is_preprint_venue(left) or _is_preprint_venue(right):
        return False

    left_name, right_name = _clean_venue_name(left.name), _clean_venue_name(right.name)
    if fuzz.token_sort_ratio(left_name, right_name) / 100.0 >= VENUE_CONFLICT_SIMILARITY:
        return False
    if _acronym_match(left_name, right_name) or _acronym_match(right_name, left_name):
        return False
    if _abbreviation_match(left_name, right_name) or _abbreviation_match(right_name, left_name):
        return False
    # DBLP names a conference by its acronym ('BuildSys') where Crossref gives the full
    # proceedings title. That pairing is the norm, not a disagreement — and the merge
    # keeps the acronym as `short_name` anyway.
    return not _acronym_against_full_name(left, right, left_name, right_name)


def _clean_venue_name(name: str) -> str:
    """Drop DBLP's volume suffix: 'ACL (1)' -> 'acl'."""
    return re.sub(r"\s*\(\d+\)\s*$", "", name.strip().lower())


def _looks_like_an_acronym(name: str) -> bool:
    return len(name) <= 12 and len(name.split()) <= 2


def _acronym_against_full_name(left: Venue, right: Venue, left_name: str, right_name: str) -> bool:
    conference = VenueType.CONFERENCE in (left.type, right.type) or VenueType.WORKSHOP in (left.type, right.type)
    if not conference:
        return False
    short, long = sorted((left_name, right_name), key=len)
    return _looks_like_an_acronym(short) and len(long) > 25


def _is_preprint_venue(venue: Venue) -> bool:
    return venue.type == VenueType.PREPRINT_SERVER or venue.name.strip().lower() in PREPRINT_ALIASES


def _acronym_match(short: str, long: str) -> bool:
    """'aaai' against 'proceedings of the aaai conference on ...'."""
    compact = re.sub(r"[^a-z0-9]", "", short)
    if not 2 <= len(compact) <= 10:
        return False
    if compact in re.sub(r"[^a-z0-9]", "", long):
        return True
    initials = "".join(word[0] for word in re.findall(r"[a-z0-9]+", long) if word not in _STOPWORDS)
    return compact in initials


def _abbreviation_match(short: str, long: str) -> bool:
    """'trans. mach. learn. res.' against 'transactions on machine learning research'."""
    short_tokens = [token for token in re.findall(r"[a-z0-9]+", short) if token not in _STOPWORDS]
    long_tokens = [token for token in re.findall(r"[a-z0-9]+", long) if token not in _STOPWORDS]
    if not short_tokens or len(short_tokens) > len(long_tokens):
        return False
    index = 0
    for token in short_tokens:
        while index < len(long_tokens) and not long_tokens[index].startswith(token):
            index += 1
        if index == len(long_tokens):
            return False
        index += 1
    return True


_STOPWORDS = frozenset({"the", "of", "on", "in", "for", "and", "a", "an", "proceedings", "conference", "annual"})
