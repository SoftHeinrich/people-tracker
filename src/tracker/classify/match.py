"""Stage 2 — the deterministic matcher.

Rules decide first, and they decide most of it: a venue whose acronym or full title is
in the table needs no model, and a paper that is not a conference paper needs no lookup
at all. Only what rules cannot settle — a venue string that resembles several table
entries, or none exactly — is handed on as *candidates*, which is all the model is ever
allowed to choose among.

Two rules are worth stating because they are judgment calls, not mechanics:

* rankability is decided on the work type **or** the venue type. Crossref routinely
  files conference proceedings as `journal-article` (the dispute the pull verifier
  already knows about), so trusting the work type alone would drop real conference
  papers out of the taxonomy.
* an acronym that matches two entries with different ranks is not a match. ICC, CC and
  SP mean different conferences in different communities, and picking the first row
  would silently invent a rank.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..models import Paper, VenueType, WorkType
from .models import ClassificationMethod, ClassificationStatus, RankAssignment
from .taxonomy import CoreEntry, CoreRank, Taxonomy, normalize_acronym, significant_tokens

#: Work types CORE ranks. Everything else — a journal article, a preprint, a thesis, a
#: dataset — is `not-applicable`, which is an answer rather than a gap.
RANKABLE_WORK_TYPES = frozenset({WorkType.CONFERENCE_PAPER})

#: ... unless the venue itself says conference, whatever the work type claims.
RANKABLE_VENUE_TYPES = frozenset({VenueType.CONFERENCE})

#: Words a venue string uses about itself when it is a satellite of a bigger event. DBLP
#: files a co-located workshop under its *host* conference's key — a decade of VANET
#: workshops sit under `conf/mobicom/`, SEAMS papers under `conf/icse/` — so a key alone
#: would promote a workshop to its host's rank. Matched against the entry's own title,
#: because CORE ranks workshops too: WETICE is a workshop in the table's own words and
#: must not be refused by this.
SATELLITE_WORDS = ("workshop", "companion", "doctoral", "tutorial", "poster", "demo", "student")

#: Below this fuzzy title score a table entry is not even a candidate worth showing.
CANDIDATE_FLOOR = 70
MAX_CANDIDATES = 6

#: How much of an entry's title has to appear in the venue string for a chosen entry to
#: count as supported. Two significant words ("software engineering") is a real overlap;
#: one ("systems") is a coincidence.
SUPPORT_TOKENS = 2


@dataclass(slots=True)
class MatchResult:
    """Either an assignment the rules stand behind, or candidates for the model."""

    assignment: RankAssignment | None = None
    candidates: list[CoreEntry] = field(default_factory=list)
    detail: str = ""


def match_paper(paper: Paper, taxonomy: Taxonomy, *, now: datetime, run_id: str | None = None) -> MatchResult:
    def assign(
        rank: CoreRank,
        status: ClassificationStatus,
        method: ClassificationMethod,
        *,
        entry: CoreEntry | None = None,
        matched_on: str | None = None,
        reasoning: str | None = None,
    ) -> RankAssignment:
        return RankAssignment(
            paper_id=paper.paper_id,
            rank=rank,
            status=status,
            method=method,
            entry_key=entry.key if entry else None,
            entry_acronym=entry.acronym if entry else None,
            entry_title=entry.title if entry else None,
            edition=entry.edition if entry else None,
            matched_on=matched_on,
            venue_name=paper.venue.name if paper.venue else None,
            confidence=1.0,
            checked_by="rules",
            reasoning=reasoning,
            taxonomy_version=taxonomy.version,
            taxonomy_digest=taxonomy.digest,
            run_id=run_id,
            classified_at=now,
        )

    if not is_rankable(paper):
        return MatchResult(
            assignment=assign(
                CoreRank.NOT_APPLICABLE,
                ClassificationStatus.NOT_APPLICABLE,
                ClassificationMethod.NOT_APPLICABLE,
                reasoning=f"CORE ranks conferences; this is a {paper.work_type} record",
            ),
            detail="not a conference paper",
        )

    venue = paper.venue
    if venue is None or not (venue.name or venue.short_name):
        return MatchResult(
            assignment=assign(
                CoreRank.UNKNOWN,
                ClassificationStatus.UNMATCHED,
                ClassificationMethod.NO_MATCH,
                reasoning="the record carries no venue to look up",
            ),
            detail="no venue",
        )

    # 1. the acronym, from the short name and from the venue string itself
    for probe in _acronym_probes(venue.short_name, venue.name):
        hits = _unambiguous(taxonomy.by_acronym(probe))
        if hits is not None:
            entry = hits
            method = (
                ClassificationMethod.EXACT_ACRONYM
                if normalize_acronym(entry.acronym) == normalize_acronym(probe)
                else ClassificationMethod.ALIAS
            )
            return MatchResult(
                assignment=assign(entry.rank, ClassificationStatus.RULE_OK, method, entry=entry, matched_on=probe),
                detail=f"{method} on {probe!r}",
            )

    # 2. the full title, as the table spells it
    if venue.name:
        hits = _unambiguous(taxonomy.by_title(venue.name))
        if hits is not None:
            return MatchResult(
                assignment=assign(
                    hits.rank,
                    ClassificationStatus.RULE_OK,
                    ClassificationMethod.EXACT_TITLE,
                    entry=hits,
                    matched_on=venue.name,
                ),
                detail=f"exact title on {venue.name!r}",
            )

    # 3. two independent signals from the rest of the record.
    #
    # Neither is the venue string, which is where the first two rules gave up: the DBLP
    # key names the venue where the string cannot be read at all ('Proceedings DCC'99
    # Data Compression Conference (Cat. No. PR00096)'), and a table title quoted verbatim
    # inside a long proceedings string identifies the entry it came from. Both are
    # checkable after the fact, which is what separates them from a model's guess.
    #
    # Where both fire and disagree, neither decides. The disagreement is real — DBLP's
    # filing and the venue string genuinely point at different entries for SEAMS papers
    # at ICSE — and a paper two signals cannot agree on is exactly the paper a human or
    # a model should look at.
    from_key = dblp_entry(paper, taxonomy)
    from_title = taxonomy.longest_title_within(venue.name) if venue.name else None
    if from_key and from_title and from_key.key != from_title.key:
        from_key = from_title = None

    if from_key is not None:
        return MatchResult(
            assignment=assign(
                from_key.rank,
                ClassificationStatus.RULE_OK,
                ClassificationMethod.DBLP_KEY,
                entry=from_key,
                matched_on=paper.ids.dblp_key,
                reasoning=(
                    f"the DBLP key files this under {from_key.acronym}"
                    + (", and the venue string quotes that entry's title" if from_title else "")
                ),
            ),
            detail=f"dblp key on {paper.ids.dblp_key!r}",
        )
    if from_title is not None:
        return MatchResult(
            assignment=assign(
                from_title.rank,
                ClassificationStatus.RULE_OK,
                ClassificationMethod.TITLE_SUBSTRING,
                entry=from_title,
                matched_on=from_title.title,
                reasoning=f"the venue string quotes the table's title for {from_title.acronym} verbatim",
            ),
            detail=f"title substring on {from_title.acronym!r}",
        )

    # 4. neither settles it: offer candidates, or state that there are none
    candidates = [entry for entry, _ in taxonomy.nearest(venue.name or venue.short_name or "", MAX_CANDIDATES, CANDIDATE_FLOOR)]
    for probe in _acronym_probes(venue.short_name, venue.name):
        for entry in taxonomy.by_acronym(probe):
            if entry.key not in {candidate.key for candidate in candidates}:
                candidates.append(entry)
    if not candidates:
        return MatchResult(
            assignment=assign(
                CoreRank.UNKNOWN,
                ClassificationStatus.UNMATCHED,
                ClassificationMethod.NO_MATCH,
                matched_on=venue.name or venue.short_name,
                reasoning=f"no entry in {taxonomy.version} resembles this venue",
            ),
            detail="no candidate",
        )
    return MatchResult(candidates=candidates[:MAX_CANDIDATES], detail=f"{len(candidates)} candidates")


def dblp_entry(paper: Paper, taxonomy: Taxonomy) -> CoreEntry | None:
    """The table entry the record's own DBLP key names, if it names one unambiguously.

    `conf/icassp/HartensteinSB97` says ICASSP where the venue string says '1997 IEEE
    International Conference on Acoustics, Speech, and Signal Processing'. The key is
    curated per venue, so it survives the reformatting, the 'Cat. No.' suffixes and the
    ordinals that defeat every string rule.

    Refused for a satellite event: see `SATELLITE_WORDS`.
    """
    acronym = dblp_venue_acronym(paper.ids.dblp_key)
    if not acronym:
        return None
    entry = _unambiguous(taxonomy.by_acronym(acronym))
    if entry is None:
        return None
    venue_text = " ".join(
        part for part in ((paper.venue.name if paper.venue else None), (paper.venue.short_name if paper.venue else None)) if part
    ).lower()
    entry_text = f"{entry.title} {entry.acronym}".lower()
    if any(word in venue_text for word in SATELLITE_WORDS) and not any(word in entry_text for word in SATELLITE_WORDS):
        return None
    return entry


def dblp_venue_acronym(dblp_key: str | None) -> str | None:
    """The venue segment of a DBLP key: `conf/icse/GrassiMM13` -> `icse`.

    Only `conf/`. A `journals/` key names a journal, which CORE does not rank, and the
    work-type rule has already answered for those.
    """
    parts = (dblp_key or "").split("/")
    if len(parts) > 2 and parts[0] == "conf" and parts[1].strip():
        return parts[1].strip()
    return None


def is_rankable(paper: Paper) -> bool:
    if paper.work_type in RANKABLE_WORK_TYPES:
        return True
    return paper.venue is not None and paper.venue.type in RANKABLE_VENUE_TYPES


def supports(entry: CoreEntry, *, venue_name: str | None, venue_short: str | None) -> bool:
    """Is this entry actually plausible for this venue string?

    The check exists because the model picks an index, and an index is easy to get
    wrong: without this, a batch where the model drifts by one row would attach an A*
    conference to an unrelated venue and nothing downstream would notice. It is deliberately
    weak — it rejects the unrelated, not the merely uncertain.
    """
    haystack = normalize_acronym(f"{venue_short or ''} {venue_name or ''}")
    if entry.acronym_norm and entry.acronym_norm in haystack:
        return True
    if any(alias and alias in haystack for alias in entry.alias_norms):
        return True
    overlap = significant_tokens(entry.title) & significant_tokens(venue_name or "")
    return len(overlap) >= SUPPORT_TOKENS


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _acronym_probes(short_name: str | None, name: str | None) -> list[str]:
    """Strings worth trying as an acronym, in decreasing order of trust.

    A DBLP or Crossref record usually carries the acronym in `short_name`. Failing that,
    a venue named 'ICSE' or 'ESEC/FSE 2024' is its own acronym, and one written
    'International Conference on Software Engineering (ICSE)' carries it in brackets.
    """
    probes: list[str] = []
    if short_name and short_name.strip():
        probes.append(short_name.strip())
    if name:
        text = name.strip()
        if text and len(text.split()) <= 2:
            probes.append(text)
        if "(" in text and text.endswith(")"):
            inner = text.rsplit("(", 1)[1][:-1].strip()
            if inner and len(inner.split()) <= 2:
                probes.append(inner)
    seen: set[str] = set()
    unique: list[str] = []
    for probe in probes:
        key = normalize_acronym(probe)
        if key and key not in seen:
            seen.add(key)
            unique.append(probe)
    return unique


def _unambiguous(entries: list[CoreEntry]) -> CoreEntry | None:
    """One entry, or several that agree on the rank. Otherwise the rules stay silent."""
    if not entries:
        return None
    if len({entry.rank for entry in entries}) > 1:
        return None
    return entries[0]
