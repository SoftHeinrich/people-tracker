"""The pull workflow: ten stages from "ask the sources" to "commit the store".

The payload carried between stages is `PullPayload`, and it is fully serializable —
that is what lets `tracker pull --resume` pick up an interrupted run exactly where it
stopped instead of re-fetching and possibly seeing different upstream data.

Two collections do the work:

* `candidates` — one per (researcher, source, record) fetched. Keeps its own normalized
  view of the paper, which the verification agent reads as the per-source variant.
* `working`    — paper_id -> the merged record as it currently stands. Several candidates
  fold into one working paper; only working papers are verified, gated and committed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

from pydantic import Field

from ..config import Settings
from ..models import (
    Flag,
    Paper,
    PaperAuthor,
    QuarantineRecord,
    Researcher,
    SourceName,
    Strict,
    Verification,
    VerificationStatus,
)
from ..sources.base import Hints, NormalizationError, RawWork, SourceAdapter
from ..sources.http import HttpClient, HttpError
from ..sources.registry import ADAPTERS, adapter_for
from ..store import PaperStore, ResearcherStore, StateStore, append_jsonl, file_lock
from ..textutil import initial as name_initial, normalize_title, surname
from ..workflow.engine import RunContext, Stage, TransientError, WorkflowEngine
from . import dedupe as dedupe_module
from .merge import merge_paper

WORKFLOW_NAME = "pull"


class Attribution(StrEnum):
    """How confident we are that the tracked researcher wrote this."""

    BY_ID = "by_id"  # matched on ORCID / OpenAlex / S2 author id
    BY_NAME = "by_name"  # matched on a name string only
    NONE = "none"


class Decision(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    QUARANTINED = "quarantined"
    DROPPED = "dropped"  # rejected as a duplicate of a record we already hold


# --------------------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------------------


class Candidate(Strict):
    researcher_id: str
    source: SourceName
    source_id: str
    fetched_at: datetime
    raw: dict[str, Any]
    normalized: Paper | None = None
    # Enrichment candidates are looked up *because* another source already found the
    # paper (Crossref by DOI). They carry no authorship claim of their own.
    enrichment: bool = False
    attribution: Attribution = Attribution.NONE
    paper_id: str | None = None  # the working paper this folded into
    decision: Decision = Decision.PENDING
    reason: str | None = None

    def as_raw_work(self) -> RawWork:
        return RawWork(source=self.source, source_id=self.source_id, payload=self.raw, fetched_at=self.fetched_at)


class PaperContext(Strict):
    """Everything the flag and verify stages need to know about a working paper."""

    paper_id: str
    researcher_ids: list[str] = Field(default_factory=list)
    attribution: dict[str, Attribution] = Field(default_factory=dict)
    match_tier: str = dedupe_module.MatchTier.NONE
    match_ambiguous: bool = False
    match_detail: str = ""
    conflicts: list[str] = Field(default_factory=list)
    is_new: bool = True
    changed_fields: list[str] = Field(default_factory=list)


class DiffSummary(Strict):
    new: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)
    quarantined: list[str] = Field(default_factory=list)
    dropped: list[str] = Field(default_factory=list)


class PullPayload(Strict):
    researcher_ids: list[str]
    sources: list[SourceName]
    since: date | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    working: dict[str, Paper] = Field(default_factory=dict)
    context: dict[str, PaperContext] = Field(default_factory=dict)
    quarantined: list[QuarantineRecord] = Field(default_factory=list)
    watermarks: dict[str, dict[str, date]] = Field(default_factory=dict)
    diff: DiffSummary = Field(default_factory=DiffSummary)

    def flagged_papers(self) -> list[Paper]:
        return [paper for paper in self.working.values() if paper.flags]


# --------------------------------------------------------------------------------------
# Services
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class PullServices:
    """Everything the stages need that is not part of the payload."""

    settings: Settings
    http: HttpClient
    papers: PaperStore
    researchers: ResearcherStore
    state: StateStore
    adapters: dict[SourceName, SourceAdapter]
    verifier: Any = None  # pull.verify.Verifier; injected so tests can stub the LLM

    @classmethod
    def build(cls, settings: Settings, *, http: HttpClient | None = None, verifier: Any = None) -> PullServices:
        settings.ensure_dirs()
        client = http or HttpClient(settings)
        return cls(
            settings=settings,
            http=client,
            papers=PaperStore.load(settings.papers_path),
            researchers=ResearcherStore.load(settings.researchers_path),
            state=StateStore.load(settings.state_path),
            adapters={name: cls_(client) for name, cls_ in ADAPTERS.items()},
            verifier=verifier,
        )

    def researcher(self, researcher_id: str) -> Researcher | None:
        return self.researchers.get(researcher_id)


# --------------------------------------------------------------------------------------
# Stage 1: fetch
# --------------------------------------------------------------------------------------


def stage_fetch(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    # Counted up front so the progress line can say how far along the run is: this stage
    # is one network round trip per pair and takes most of a pull's wall clock.
    pairs = [
        (researcher_id, source, author_id)
        for researcher_id in payload.researcher_ids
        for researcher in [services.researcher(researcher_id)]
        if researcher is not None
        for source, author_id in researcher.ids.as_mapping().items()
        if source in payload.sources
        and services.adapters.get(source) is not None
        and services.adapters[source].supports_works
    ]
    total = len(pairs)
    done = 0

    for researcher_id in payload.researcher_ids:
        researcher = services.researcher(researcher_id)
        if researcher is None:
            ctx.degrade(f"unknown researcher {researcher_id!r}")
            continue

        for source, author_id in researcher.ids.as_mapping().items():
            if source not in payload.sources:
                continue
            adapter = services.adapters.get(source)
            if adapter is None or not adapter.supports_works:
                continue
            done += 1
            ctx.progress(done, total, f"{source} {researcher_id}")

            since = payload.since or _watermark(services, researcher_id, source)
            try:
                fetched = _fetch_source(payload, researcher_id, adapter, author_id, since)
            except (HttpError, TransientError) as exc:
                # One source failing must not cost us the other five.
                ctx.degrade(f"{researcher_id}/{source}: {exc}")
                services.state.record_source_outcome(researcher_id, source, run_id=ctx.run.run_id, fetched=0, error=str(exc))
                continue

            ctx.count(f"fetched:{source}", fetched)
            services.state.record_source_outcome(researcher_id, source, run_id=ctx.run.run_id, fetched=fetched)

    ctx.count("candidates", len(payload.candidates))
    return payload


def _watermark(services: PullServices, researcher_id: str, source: SourceName) -> date | None:
    mark = services.state.watermark(researcher_id, source)
    if mark is None:
        return None
    return mark - timedelta(days=services.settings.cursor_overlap_days)


def _fetch_source(
    payload: PullPayload,
    researcher_id: str,
    adapter: SourceAdapter,
    author_id: str,
    since: date | None,
) -> int:
    count = 0
    for raw in adapter.fetch_works(author_id, since):
        payload.candidates.append(
            Candidate(
                researcher_id=researcher_id,
                source=raw.source,
                source_id=raw.source_id,
                fetched_at=raw.fetched_at,
                raw=raw.payload,
            )
        )
        count += 1
    return count


# --------------------------------------------------------------------------------------
# Stage 2: normalize
# --------------------------------------------------------------------------------------


def stage_normalize(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    for candidate in payload.candidates:
        if candidate.normalized is not None or candidate.decision != Decision.PENDING:
            continue
        adapter = services.adapters.get(candidate.source)
        if adapter is None:
            candidate.decision = Decision.QUARANTINED
            candidate.reason = f"no adapter for source {candidate.source}"
            continue
        try:
            paper = adapter.normalize(candidate.as_raw_work())
        except NormalizationError as exc:
            # Malformed records are kept, not lost: quarantine holds them for review.
            candidate.decision = Decision.QUARANTINED
            candidate.reason = str(exc)
            ctx.count("normalize_failed")
            ctx.degrade(str(exc))
            continue
        if paper is None:
            candidate.decision = Decision.DROPPED
            candidate.reason = "not a publication record"
            ctx.count("not_a_publication")
            continue
        paper.tracked_for = [candidate.researcher_id]
        candidate.normalized = paper
        ctx.count("normalized")
    return payload


# --------------------------------------------------------------------------------------
# Stage 3: enrich (Crossref by DOI)
# --------------------------------------------------------------------------------------


def stage_enrich(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    """Look every DOI seen in this run up in Crossref.

    Crossref cannot be queried by author, but for a registered DOI it is the publisher's
    own record — the best venue, pages and type data available. Each lookup becomes an
    extra candidate that merges into the paper the DOI came from.
    """
    if SourceName.CROSSREF not in payload.sources:
        return payload
    adapter = services.adapters.get(SourceName.CROSSREF)
    if adapter is None:
        return payload

    already_covered = {
        candidate.normalized.ids.doi
        for candidate in payload.candidates
        if candidate.source == SourceName.CROSSREF and candidate.normalized and candidate.normalized.ids.doi
    }

    # One Crossref lookup per DOI, so the count is known before the requests start.
    pending_dois = [
        candidate.normalized.ids.doi
        for candidate in payload.candidates
        if candidate.normalized is not None
        and candidate.decision == Decision.PENDING
        and candidate.normalized.ids.doi
        and candidate.normalized.ids.doi not in already_covered
    ]
    total = len(dict.fromkeys(pending_dois))
    done = 0

    for candidate in list(payload.candidates):
        if candidate.normalized is None or candidate.decision != Decision.PENDING:
            continue
        doi = candidate.normalized.ids.doi
        if not doi or doi in already_covered:
            continue
        already_covered.add(doi)
        done += 1
        ctx.progress(done, total, doi)

        try:
            raw = adapter.fetch_by_doi(doi)  # type: ignore[attr-defined]
        except (HttpError, TransientError) as exc:
            ctx.degrade(f"crossref lookup failed for {doi}: {exc}")
            continue
        if raw is None:
            ctx.count("crossref:unknown_doi")
            continue

        try:
            enriched = adapter.normalize(raw)
        except NormalizationError as exc:
            ctx.degrade(str(exc))
            continue
        if enriched is None:
            continue

        enriched.tracked_for = [candidate.researcher_id]
        payload.candidates.append(
            Candidate(
                researcher_id=candidate.researcher_id,
                source=SourceName.CROSSREF,
                source_id=raw.source_id,
                fetched_at=raw.fetched_at,
                raw=raw.payload,
                normalized=enriched,
                enrichment=True,
            )
        )
        ctx.count("crossref:enriched")
    return payload


# --------------------------------------------------------------------------------------
# Stage 4: attribute
# --------------------------------------------------------------------------------------


def stage_attribute(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    for candidate in payload.candidates:
        if candidate.normalized is None or candidate.decision != Decision.PENDING:
            continue
        if candidate.enrichment:
            # Enrichment records inherit the authorship of the record that found them.
            continue
        researcher = services.researcher(candidate.researcher_id)
        if researcher is None:
            candidate.decision = Decision.QUARANTINED
            candidate.reason = f"unknown researcher {candidate.researcher_id!r}"
            continue

        adapter = services.adapters.get(candidate.source)
        disambiguated = adapter.disambiguated_author_ids if adapter else False
        strength = _attribute(candidate.normalized, researcher, disambiguated=disambiguated)
        if strength is Attribution.NONE and candidate.source == SourceName.ORCID:
            # An ORCID work summary is the researcher's own claim and lists no coauthors;
            # Crossref fills the real author list during enrichment.
            strength = _claim_orcid_authorship(candidate.normalized, researcher)
        candidate.attribution = strength
        if strength is Attribution.NONE:
            # The source returned a paper for this author id but the researcher is not in
            # the author list: never guess, park it.
            candidate.decision = Decision.QUARANTINED
            candidate.reason = f"{researcher.display_name} is not among the authors"
            ctx.count("attribution_failed")
            continue
        ctx.count(f"attribution:{strength}")
    return payload


def _attribute(paper: Paper, researcher: Researcher, *, disambiguated: bool = False) -> Attribution:
    """Mark the researcher's authorship on the paper and report how strong the match is.

    `disambiguated` says the record was fetched through an author identifier the source
    maintains itself (an OpenAlex author, a DBLP pid). Those sources have already done
    the homonym work, so a name match inside such a record counts as an id match even
    when the record's own author list carries no identifiers — which is the normal case
    for DBLP.
    """
    ids = researcher.ids
    known_names = {researcher.display_name, *researcher.name_variants}
    known_surnames = {surname(name) for name in known_names if name}
    known_initials = {name_initial(name) for name in known_names if name}

    fallback: int | None = None
    for index, author in enumerate(paper.authors):
        if (
            (ids.orcid and author.orcid == ids.orcid)
            or (ids.openalex and author.openalex_id == ids.openalex)
            or (ids.semantic_scholar and author.s2_author_id == ids.semantic_scholar)
        ):
            paper.authors[index].tracked_researcher_id = researcher.researcher_id
            return Attribution.BY_ID
        if author.surname in known_surnames and (name_initial(author.name) in known_initials or not known_initials):
            fallback = index if fallback is None else fallback

    if fallback is not None:
        paper.authors[fallback].tracked_researcher_id = researcher.researcher_id
        return Attribution.BY_ID if disambiguated else Attribution.BY_NAME
    return Attribution.NONE


def _claim_orcid_authorship(paper: Paper, researcher: Researcher) -> Attribution:
    if paper.authors:
        return Attribution.NONE
    paper.authors = [
        PaperAuthor(
            name=researcher.display_name,
            position=0,
            orcid=researcher.ids.orcid,
            tracked_researcher_id=researcher.researcher_id,
        )
    ]
    return Attribution.BY_ID





# --------------------------------------------------------------------------------------
# Stages 4 + 5: dedupe and merge
# --------------------------------------------------------------------------------------


def stage_dedupe_merge(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    """Fold candidates into working papers.

    Matching runs against a scratch store holding both the committed papers and the
    working papers built earlier in this same run, so an arXiv record and its OpenAlex
    twin fetched minutes apart still land on one record.
    """
    scratch = _scratch_store(services, payload)
    payload.working = {}
    payload.context = {}

    for candidate in payload.candidates:
        if candidate.normalized is None or candidate.decision != Decision.PENDING:
            continue

        incoming = candidate.normalized.model_copy(deep=True)
        match = dedupe_module.find_match(incoming, scratch)
        existing = scratch.get(match.paper_id) if match.paper_id else None

        if existing is None:
            working = incoming
            context = PaperContext(
                paper_id=working.paper_id,
                match_tier=str(match.tier),
                match_ambiguous=match.ambiguous,
                match_detail=match.detail,
                is_new=working.paper_id not in services.papers,
            )
            ctx.count("new_records")
        else:
            outcome = merge_paper(existing, incoming, now=ctx.now)
            working = outcome.paper
            context = payload.context.get(existing.paper_id) or PaperContext(
                paper_id=existing.paper_id,
                is_new=existing.paper_id not in services.papers,
            )
            context.match_tier = str(match.tier)
            context.match_ambiguous = context.match_ambiguous or match.ambiguous
            if match.ambiguous:
                # Keep the detail of the match that was actually uncertain; a later clean
                # DOI match on the same record must not overwrite the explanation.
                context.match_detail = match.detail
            context.conflicts.extend(outcome.conflicts)
            context.changed_fields = sorted(set(context.changed_fields) | set(outcome.changed_fields))
            ctx.count(f"merged:{match.tier}")

        if candidate.researcher_id not in working.tracked_for:
            working.tracked_for.append(candidate.researcher_id)
        if candidate.researcher_id not in context.researcher_ids:
            context.researcher_ids.append(candidate.researcher_id)
        if not candidate.enrichment:
            context.attribution[candidate.researcher_id] = _strongest(
                context.attribution.get(candidate.researcher_id), candidate.attribution
            )

        scratch.upsert(working)
        payload.working[working.paper_id] = working
        payload.context[working.paper_id] = context
        candidate.paper_id = working.paper_id
        _track_watermark(payload, candidate)

    ctx.count("working_papers", len(payload.working))
    return payload


def _scratch_store(services: PullServices, payload: PullPayload) -> PaperStore:
    scratch = PaperStore(services.settings.papers_path)
    for paper in services.papers.all():
        scratch.upsert(paper.model_copy(deep=True))
    return scratch


def _strongest(current: Attribution | None, incoming: Attribution) -> Attribution:
    order = {Attribution.NONE: 0, Attribution.BY_NAME: 1, Attribution.BY_ID: 2}
    if current is None:
        return incoming
    return current if order[current] >= order[incoming] else incoming


def _track_watermark(payload: PullPayload, candidate: Candidate) -> None:
    if candidate.enrichment:
        return  # Crossref is not fetched by author, so it has no cursor to advance
    published = candidate.normalized.publication_date if candidate.normalized else None
    if published is None:
        return
    per_researcher = payload.watermarks.setdefault(candidate.researcher_id, {})
    current = per_researcher.get(str(candidate.source))
    if current is None or published > current:
        per_researcher[str(candidate.source)] = published


# --------------------------------------------------------------------------------------
# Stage 6: flag  (rules live in flags.py)
# --------------------------------------------------------------------------------------


def stage_flag(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    from .flags import evaluate_flags

    now = ctx.now
    corpus = build_corpus(payload, services)
    for paper_id, paper in payload.working.items():
        context = payload.context[paper_id]
        flags: list[Flag] = evaluate_flags(paper, context, services, corpus)
        paper.flags = flags
        if flags:
            ctx.count("flagged")
            for flag in flags:
                ctx.count(f"flag:{flag.code}")
        else:
            paper.verification = Verification(
                status=VerificationStatus.AUTO_OK,
                checked_by="rules",
                confidence=1.0,
                checked_at=now,
                run_id=ctx.run.run_id,
            )
            ctx.count("auto_ok")
    return payload


def build_corpus(payload: PullPayload, services: PullServices) -> dict[str, tuple[set[str], set[str]]]:
    """Per researcher: known coauthor surnames and affiliation strings.

    Built from the committed store *plus* the id-confirmed papers of this run. Without
    the second half, a first pull has nothing to compare against and every name-only
    match from arXiv looks suspicious — the strong sources in the same run are exactly
    the evidence that settles them.
    """
    corpus: dict[str, tuple[set[str], set[str]]] = {}
    for researcher_id in payload.researcher_ids:
        corpus[researcher_id] = services.papers.corpus_signature(researcher_id)

    for paper_id, paper in payload.working.items():
        context = payload.context.get(paper_id)
        if context is None:
            continue
        for researcher_id, strength in context.attribution.items():
            if strength is not Attribution.BY_ID:
                continue
            coauthors, affiliations = corpus.setdefault(researcher_id, (set(), set()))
            for author in paper.authors:
                if author.tracked_researcher_id == researcher_id:
                    affiliations.update(normalize_title(raw) for raw in author.raw_affiliations)
                elif author.surname:
                    coauthors.add(author.surname)
    for coauthors, affiliations in corpus.values():
        coauthors.discard("")
        affiliations.discard("")
    return corpus


# --------------------------------------------------------------------------------------
# Stage 7: verify  (the LLM agent, verify.py)
# --------------------------------------------------------------------------------------


def stage_verify(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    from .verify import Verifier

    flagged = payload.flagged_papers()
    if not flagged:
        return payload

    verifier: Verifier = services.verifier or Verifier(services.settings)
    verifier.verify(flagged, payload, ctx, services)
    return payload


# --------------------------------------------------------------------------------------
# Stage 8: gate  (gate.py)
# --------------------------------------------------------------------------------------


def stage_gate(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    from .gate import apply_gate

    apply_gate(payload, ctx, services)
    return payload


# --------------------------------------------------------------------------------------
# Stage 9: diff
# --------------------------------------------------------------------------------------


def stage_diff(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    # Quarantined records were removed from `working` by the gate, so everything left
    # here is committable.
    for paper_id, paper in payload.working.items():
        context = payload.context.get(paper_id) or PaperContext(paper_id=paper_id)
        existing = services.papers.get(paper_id)
        if existing is None:
            payload.diff.new.append(paper_id)
        elif context.changed_fields or _content_hash(existing) != _content_hash(paper):
            payload.diff.updated.append(paper_id)
        else:
            payload.diff.unchanged.append(paper_id)

    ctx.count("new", len(payload.diff.new))
    ctx.count("updated", len(payload.diff.updated))
    ctx.count("unchanged", len(payload.diff.unchanged))
    return payload


def _content_hash(paper: Paper) -> str:
    """Hash of the bibliographic content, ignoring bookkeeping fields."""
    from ..textutil import stable_hash

    snapshot = paper.model_dump(
        mode="json",
        exclude={"first_seen", "last_updated", "sources", "verification", "flags", "citations"},
    )
    import json

    return stable_hash(json.dumps(snapshot, sort_keys=True))


# --------------------------------------------------------------------------------------
# Stage 10: commit
# --------------------------------------------------------------------------------------


def stage_commit(payload: PullPayload, ctx: RunContext, services: PullServices) -> PullPayload:
    if ctx.dry_run:
        ctx.note(
            f"dry run: would commit {len(payload.working)} papers "
            f"and quarantine {len(payload.quarantined)}; nothing written"
        )
        return payload

    accepted = 0
    with file_lock(services.settings.papers_path):
        for paper_id in payload.diff.new + payload.diff.updated + payload.diff.unchanged:
            paper = payload.working.get(paper_id)
            if paper is None:
                continue
            services.papers.upsert(paper)
            accepted += 1

        services.papers.save()

        if payload.quarantined:
            append_jsonl(services.settings.quarantine_path, payload.quarantined)

        for researcher_id, per_source in payload.watermarks.items():
            for source, watermark in per_source.items():
                services.state.set_watermark(researcher_id, SourceName(source), watermark)

        for researcher_id in payload.researcher_ids:
            researcher = services.researcher(researcher_id)
            if researcher is None:
                continue
            researcher.last_pull_at = ctx.now
            researcher.paper_count = len(services.papers.for_researcher(researcher_id))
            services.researchers.upsert(researcher)

        services.researchers.save()
        services.state.set_last_run_id(ctx.run.run_id)
        services.state.save()

    ctx.count("committed", accepted)
    ctx.count("quarantined", len(payload.quarantined))
    ctx.run.summary.update(
        {
            "new": len(payload.diff.new),
            "updated": len(payload.diff.updated),
            "unchanged": len(payload.diff.unchanged),
            "quarantined": len(payload.diff.quarantined),
            "dropped": len(payload.diff.dropped),
        }
    )
    return payload


# --------------------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------------------


def build_stages(services: PullServices) -> list[Stage[PullPayload]]:
    def bind(func: Any) -> Any:
        def runner(payload: PullPayload, ctx: RunContext) -> PullPayload:
            return func(payload, ctx, services)

        return runner

    return [
        Stage(name="fetch", run=bind(stage_fetch)),
        Stage(name="normalize", run=bind(stage_normalize)),
        Stage(name="enrich", run=bind(stage_enrich)),
        Stage(name="attribute", run=bind(stage_attribute)),
        Stage(name="dedupe_merge", run=bind(stage_dedupe_merge)),
        Stage(name="flag", run=bind(stage_flag)),
        Stage(name="verify", run=bind(stage_verify)),
        Stage(name="gate", run=bind(stage_gate)),
        Stage(name="diff", run=bind(stage_diff)),
        Stage(name="commit", run=bind(stage_commit)),
    ]


def build_engine(services: PullServices, on_progress=None) -> WorkflowEngine[PullPayload]:
    """`on_progress(stage, done, total, detail)` is called as the slow stages advance."""
    return WorkflowEngine(
        name=WORKFLOW_NAME,
        stages=build_stages(services),
        settings=services.settings,
        on_progress=on_progress,
    )


def new_payload(
    *,
    researchers: Iterable[Researcher],
    sources: Iterable[SourceName] | None = None,
    since: date | None = None,
) -> PullPayload:
    return PullPayload(
        researcher_ids=[r.researcher_id for r in researchers],
        sources=list(sources) if sources is not None else list(ADAPTERS),
        since=since,
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
