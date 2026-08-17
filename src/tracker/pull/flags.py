"""Deterministic rules that decide which records the verification agent has to look at.

The rules are deliberately cheap and deliberately incomplete: they catch the shapes of
problem that are mechanically detectable, and they *refuse* to make the judgment calls —
is this the same Wei Zhang? is this really the published version of that preprint? —
which is exactly what stage 7 hands to the LLM.

A record with no flags skips the LLM entirely, so keeping this file honest is what keeps
the run cheap. A record with flags cannot reach the store until it is verified.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..models import Flag, FlagCode, FlagSeverity, Paper, VenueType, WorkType

if TYPE_CHECKING:  # avoids a circular import at runtime
    from .pipeline import Attribution, PaperContext, PullServices

MAX_PLAUSIBLE_AUTHORS = 200
MIN_TITLE_LENGTH = 10

# Surnames common enough that a name-only match means very little on its own.
HIGH_COLLISION_SURNAMES = frozenset(
    {
        "wang", "zhang", "li", "liu", "chen", "yang", "huang", "zhao", "wu", "zhou", "xu", "sun", "ma", "zhu",
        "hu", "guo", "he", "gao", "lin", "luo", "zheng", "liang", "song", "xie", "tang", "han", "cao", "deng",
        "kim", "lee", "park", "choi", "jung", "kang",
        "nguyen", "tran", "pham",
        "singh", "kumar", "sharma", "patel", "gupta", "shah",
        "garcia", "rodriguez", "martinez", "lopez", "gonzalez", "hernandez", "perez", "sanchez", "silva", "santos",
        "muller", "schmidt", "schneider", "fischer", "weber", "meyer", "wagner", "becker", "hoffmann",
        "smith", "jones", "brown", "williams", "davis", "miller", "wilson", "taylor", "anderson", "thomas",
        "ali", "khan", "hassan", "ahmed", "hussain", "rahman",
        "sato", "suzuki", "takahashi", "tanaka", "yamamoto", "watanabe", "ito", "nakamura", "kobayashi",
        "rossi", "russo", "ferrari", "esposito",
        "dubois", "martin", "bernard", "petit",
    }
)

_CONSORTIUM = re.compile(r"consortium|collaboration|group|team|network|initiative", re.IGNORECASE)
_NON_ARTICLE_TITLE = re.compile(
    r"^\s*(erratum|corrigendum|correction to|editorial|front ?matter|back ?matter|table of contents|index|"
    r"author index|subject index|list of reviewers|preface|foreword|acknowledg)",
    re.IGNORECASE,
)
_RETRACTION = re.compile(r"\bretract(ed|ion)?\b|\bwithdrawn\b|\bexpression of concern\b", re.IGNORECASE)


Corpus = dict[str, tuple[set[str], set[str]]]


def evaluate_flags(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    """Run every rule; return the flags that fired, most severe first.

    `corpus` maps researcher_id -> (known coauthor surnames, known affiliation strings);
    see `pipeline.build_corpus`.
    """
    flags: list[Flag] = []
    for rule in (
        _weak_attribution,
        _homonym_risk,
        _fuzzy_duplicate,
        _source_conflict,
        _missing_core,
        _type_ambiguous,
        _implausible,
        _retraction_signal,
    ):
        flags.extend(rule(paper, context, services, corpus))

    severity_order = {FlagSeverity.BLOCK: 0, FlagSeverity.WARN: 1, FlagSeverity.INFO: 2}
    flags.sort(key=lambda flag: severity_order[flag.severity])
    return flags


# --------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------


def _weak_attribution(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    """A name-only authorship match that the researcher's own corpus does not corroborate."""
    from .pipeline import Attribution

    flags: list[Flag] = []
    for researcher_id, strength in context.attribution.items():
        if strength is not Attribution.BY_NAME:
            continue
        coauthors, affiliations = corpus.get(researcher_id, (set(), set()))
        shared_coauthors = coauthors & {author.surname for author in paper.authors if author.surname}
        shared_affiliation = _affiliation_overlap(paper, researcher_id, affiliations)

        if len(shared_coauthors) >= 2 or shared_affiliation:
            continue
        detail = (
            f"{researcher_id} matched by name only; "
            f"{len(shared_coauthors)} known coauthor(s), affiliation overlap: {shared_affiliation}"
        )
        if not coauthors and not affiliations:
            detail += " (no prior corpus to compare against)"
        flags.append(Flag(code=FlagCode.WEAK_ATTRIBUTION, severity=FlagSeverity.WARN, detail=detail))
    return flags


def _affiliation_overlap(paper: Paper, researcher_id: str, known: set[str]) -> bool:
    from ..textutil import normalize_title

    if not known:
        return False
    for author in paper.authors:
        if author.tracked_researcher_id != researcher_id:
            continue
        for raw in author.raw_affiliations:
            normalized = normalize_title(raw)
            if any(normalized and (normalized in candidate or candidate in normalized) for candidate in known):
                return True
    return False


def _homonym_risk(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    from .pipeline import Attribution

    flags: list[Flag] = []
    for researcher_id, strength in context.attribution.items():
        if strength is Attribution.BY_ID:
            continue
        researcher = services.researcher(researcher_id)
        if researcher is None:
            continue
        from ..textutil import surname as to_surname

        family = to_surname(researcher.display_name)
        if family not in HIGH_COLLISION_SURNAMES:
            continue
        coauthors, _ = corpus.get(researcher_id, (set(), set()))
        if coauthors & {author.surname for author in paper.authors if author.surname}:
            continue
        flags.append(
            Flag(
                code=FlagCode.HOMONYM_RISK,
                severity=FlagSeverity.WARN,
                detail=f"surname {family!r} is high-collision and this record shares no known coauthor",
            )
        )
    return flags


def _fuzzy_duplicate(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    if not context.match_ambiguous:
        return []
    return [
        Flag(
            code=FlagCode.FUZZY_DUPLICATE,
            severity=FlagSeverity.WARN,
            detail=context.match_detail or "matched an existing record only by fuzzy title similarity",
        )
    ]


def _source_conflict(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    return [
        Flag(code=FlagCode.SOURCE_CONFLICT, severity=FlagSeverity.WARN, detail=conflict)
        for conflict in context.conflicts
    ]


def _missing_core(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    missing: list[str] = []
    if paper.venue is None:
        missing.append("venue")
    if not paper.authors:
        missing.append("authors")
    if len(paper.title.strip()) < MIN_TITLE_LENGTH:
        missing.append("title")
    if not paper.year:
        missing.append("year")
    if not missing:
        return []
    severity = FlagSeverity.BLOCK if {"authors", "title", "year"} & set(missing) else FlagSeverity.WARN
    return [Flag(code=FlagCode.MISSING_CORE, severity=severity, detail="missing: " + ", ".join(missing))]


def _type_ambiguous(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    if paper.work_type == WorkType.OTHER:
        return [
            Flag(
                code=FlagCode.TYPE_AMBIGUOUS,
                severity=FlagSeverity.INFO,
                detail="no source stated a work type",
            )
        ]
    if paper.work_type == WorkType.PREPRINT and paper.venue and paper.venue.type in (VenueType.JOURNAL, VenueType.CONFERENCE):
        return [
            Flag(
                code=FlagCode.TYPE_AMBIGUOUS,
                severity=FlagSeverity.INFO,
                detail=f"typed as preprint but hosted at {paper.venue.name!r} ({paper.venue.type})",
            )
        ]
    return []


def _implausible(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    from datetime import date

    flags: list[Flag] = []
    horizon = date.today().year + 1
    if paper.year > horizon:
        flags.append(
            Flag(
                code=FlagCode.IMPLAUSIBLE,
                severity=FlagSeverity.BLOCK,
                detail=f"publication year {paper.year} is beyond {horizon}",
            )
        )
    if len(paper.authors) > MAX_PLAUSIBLE_AUTHORS and not any(_CONSORTIUM.search(a.name) for a in paper.authors):
        flags.append(
            Flag(
                code=FlagCode.IMPLAUSIBLE,
                severity=FlagSeverity.WARN,
                detail=f"{len(paper.authors)} authors with no consortium author listed",
            )
        )
    if _NON_ARTICLE_TITLE.match(paper.title):
        flags.append(
            Flag(
                code=FlagCode.IMPLAUSIBLE,
                severity=FlagSeverity.WARN,
                detail="title looks like front matter, an index or an erratum rather than a paper",
            )
        )
    return flags


def _retraction_signal(paper: Paper, context: PaperContext, services: PullServices, corpus: Corpus) -> list[Flag]:
    if paper.is_retracted:
        return [Flag(code=FlagCode.RETRACTION_SIGNAL, severity=FlagSeverity.INFO, detail="source marks this retracted")]
    if _RETRACTION.search(paper.title):
        return [
            Flag(
                code=FlagCode.RETRACTION_SIGNAL,
                severity=FlagSeverity.INFO,
                detail="title contains a retraction or withdrawal marker",
            )
        ]
    return []
