"""Deciding whether an incoming record is a paper we already have.

Five tiers, tried in order of how much they can be trusted:

1. `doi`        — normalized DOI equality. Authoritative.
2. `arxiv`      — arXiv id equality. Authoritative.
3. `title_year` — exact normalized title, year within 1, same first-author surname.
4. `version`    — exact normalized title, shared author, and exactly one side a preprint.
5. `fuzzy`      — normalized title similarity >= threshold, same year, >= 1 shared author.

Tier 4 exists because the year window in tier 3 is the wrong test for a preprint: two to
four years between an arXiv posting and the journal version is ordinary, and treating the
posting as a separate publication double-counts the work in every list and every brief.
A preprint is a version of a paper, not a paper.

Tiers 1-4 decide on their own. Tier 5 never decides: it returns its best guess and marks
it ambiguous, and the flag stage turns that into a `fuzzy_duplicate` flag for the
verification agent. Two tier-5 candidates within `ambiguity_margin` of each other are
also ambiguous — a close second means the title alone cannot separate them.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from rapidfuzz import fuzz, process

from ..models import Paper, VenueType, WorkType
from ..store import PaperStore
from ..textutil import initial, surname

FUZZY_THRESHOLD = 0.95
AMBIGUITY_MARGIN = 0.02
FUZZY_SEARCH_LIMIT = 5


class MatchTier(StrEnum):
    DOI = "doi"
    ARXIV = "arxiv"
    TITLE_YEAR = "title_year"
    VERSION = "version"
    FUZZY = "fuzzy"
    NONE = "none"


@dataclass(slots=True)
class MatchResult:
    paper_id: str | None
    tier: MatchTier
    score: float = 1.0
    ambiguous: bool = False
    detail: str = ""

    @property
    def matched(self) -> bool:
        return self.paper_id is not None


def _same_first_author(left: Paper, right: Paper) -> bool:
    """Surname *and* given initial: 'Wei Zhang' and 'Jane Zhang' are not the same person."""
    if not left.authors or not right.authors:
        return False
    if len(left.authors) == 1 or len(right.authors) == 1:
        # ORCID work summaries often list only the profile owner. Such a record has no
        # meaningful first author, so requiring one to match just blocks the merge and
        # leaves a one-author phantom of a real paper in the store. The sole author must
        # still appear in the other list by surname *and* initial — surname alone would
        # merge one Zhang's paper into another Zhang's.
        sole, other = (left, right) if len(left.authors) == 1 else (right, left)
        return any(_same_person(sole.authors[0].name, author.name) for author in other.authors)
    if left.first_author_surname != right.first_author_surname:
        return False
    left_initial, right_initial = initial(left.authors[0].name), initial(right.authors[0].name)
    return not (left_initial and right_initial) or left_initial == right_initial


def _same_person(left: str, right: str) -> bool:
    if surname(left) != surname(right) or not surname(left):
        return False
    left_initial, right_initial = initial(left), initial(right)
    return not (left_initial and right_initial) or left_initial == right_initial


def shared_author_surnames(left: Paper, right: Paper) -> set[str]:
    return {a.surname for a in left.authors if a.surname} & {a.surname for a in right.authors if a.surname}


def find_match(
    incoming: Paper,
    store: PaperStore,
    *,
    fuzzy_threshold: float = FUZZY_THRESHOLD,
    ambiguity_margin: float = AMBIGUITY_MARGIN,
) -> MatchResult:
    if incoming.ids.doi:
        existing = store.by_doi(incoming.ids.doi)
        if existing is not None:
            return MatchResult(existing.paper_id, MatchTier.DOI, detail=f"doi {incoming.ids.doi}")

    if incoming.ids.arxiv_id:
        existing = store.by_arxiv(incoming.ids.arxiv_id)
        if existing is not None:
            return MatchResult(existing.paper_id, MatchTier.ARXIV, detail=f"arxiv {incoming.ids.arxiv_id}")

    for existing in store.by_title_norm(incoming.title_norm):
        if abs(existing.year - incoming.year) <= 1 and _same_first_author(existing, incoming):
            return MatchResult(existing.paper_id, MatchTier.TITLE_YEAR, detail="exact title, same first author")

    for existing in store.by_title_norm(incoming.title_norm):
        if _is_version_pair(existing, incoming) and shared_author_surnames(existing, incoming):
            return MatchResult(
                existing.paper_id,
                MatchTier.VERSION,
                detail=f"exact title; preprint and published version {existing.year} vs {incoming.year}",
            )

    return _fuzzy_match(incoming, store, fuzzy_threshold, ambiguity_margin)


def _is_version_pair(left: Paper, right: Paper) -> bool:
    """True when these are the preprint and the published form of one work.

    Requires exactly one side to be a preprint. Two preprints with the same title are
    not evidence of anything, and two published records with the same title are the case
    we must *not* collapse: a conference paper and its extended journal version are two
    publications by every convention this tool has to agree with.
    """
    return _is_preprint(left) != _is_preprint(right)


def _is_preprint(paper: Paper) -> bool:
    if paper.work_type == WorkType.PREPRINT or paper.ids.arxiv_id:
        return True
    return paper.venue is not None and paper.venue.type == VenueType.PREPRINT_SERVER


def _fuzzy_match(incoming: Paper, store: PaperStore, threshold: float, margin: float) -> MatchResult:
    titles = store.titles_norm()
    if not titles or not incoming.title_norm:
        return MatchResult(None, MatchTier.NONE)

    hits = process.extract(
        incoming.title_norm,
        titles,
        scorer=fuzz.token_sort_ratio,
        limit=FUZZY_SEARCH_LIMIT,
        score_cutoff=threshold * 100,
    )

    scored: list[tuple[float, Paper]] = []
    for title_norm, score, _ in hits:
        for existing in store.by_title_norm(title_norm):
            if existing.year != incoming.year:
                continue
            if not shared_author_surnames(existing, incoming):
                continue
            scored.append((score / 100.0, existing))

    if not scored:
        return MatchResult(None, MatchTier.NONE)

    scored.sort(key=lambda pair: -pair[0])
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else None
    close_call = runner_up is not None and (best_score - runner_up) <= margin

    detail = f"fuzzy title match {best_score:.3f} against {best.paper_id}"
    if close_call:
        detail += f"; runner-up within {margin} ({runner_up:.3f})"
    return MatchResult(best.paper_id, MatchTier.FUZZY, score=best_score, ambiguous=True, detail=detail)
