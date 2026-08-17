"""The `tracker add` conversation.

The flow is deliberately conservative. A linked profile is confirmed with its evidence
and committed. A searched name is clustered, ranked, and then *shown* — the user sees
recent titles, affiliations and coauthors, and picks. Nothing is written until they do,
and whatever they pick is recorded together with the evidence and the alternatives that
were rejected, so a later audit can ask why this identity was accepted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from ..config import Settings
from ..models import Researcher, Resolution, ResolutionMethod, SourceName
from ..sources.base import Hints, SourceAdapter
from ..store import ResearcherStore
from .candidates import Cluster, backfill_ids, build_researcher, cluster_candidates, gather_candidates, researcher_id_for, seed_from_id
from .llm import Ranking, RankingUnavailable, rank_clusters
from .parse_input import parse_input


class Prompter(Protocol):
    """The console side of the conversation, injected so the flow stays testable."""

    def say(self, message: str) -> None: ...

    def choose(self, question: str, options: list[str], allow_abort: bool = True) -> int | None:
        """Return the chosen index, or None if the user aborted."""

    def ask(self, question: str) -> str: ...

    def confirm(self, question: str) -> bool: ...


@dataclass(slots=True)
class AddOutcome:
    researcher: Researcher | None = None
    existing: Researcher | None = None
    aborted: bool = False
    notes: list[str] = field(default_factory=list)


def add_researcher(
    raw_input: str,
    *,
    adapters: dict[SourceName, SourceAdapter],
    researchers: ResearcherStore,
    settings: Settings,
    prompter: Prompter,
    hints: Hints | None = None,
    client: Any | None = None,
) -> AddOutcome:
    outcome = AddOutcome()
    parsed = parse_input(raw_input, adapters=adapters, hints=hints)
    if parsed.note:
        prompter.say(parsed.note)
        outcome.notes.append(parsed.note)

    if parsed.is_direct:
        cluster, method = _cluster_from_profile(parsed.source, parsed.author_id, adapters, prompter), ResolutionMethod.URL
        if cluster is None:
            return outcome
        ranking = None
    else:
        name = parsed.name or raw_input
        cluster, ranking = _cluster_from_search(name, parsed.hints, adapters, settings, prompter, client)
        if cluster is None:
            outcome.aborted = True
            return outcome
        method = ResolutionMethod.LLM_RANKED if ranking and ranking.ranked else ResolutionMethod.MANUAL

    prompter.say("Filling in ids at the remaining sources...")
    outcome.notes.extend(backfill_ids(cluster, adapters, parsed.hints))

    existing = _existing_match(cluster, researchers)
    now = datetime.now(timezone.utc)
    confidence = _confidence(ranking, cluster, method)
    resolution = Resolution(
        method=method,
        confidence=confidence,
        evidence=cluster.evidence_lines(),
        alternatives_rejected=outcome.notes,
        resolved_at=now,
    )

    if existing is not None:
        prompter.say(f"Already tracking this person as {existing.researcher_id!r}; updating their source ids.")
        merged = _merge_into_existing(existing, cluster, resolution)
        researchers.upsert(merged)
        researchers.save()
        outcome.existing = merged
        return outcome

    researcher = build_researcher(
        cluster,
        researcher_id=researcher_id_for(cluster, {r.researcher_id for r in researchers.all()}),
        raw_input=raw_input,
        resolution=resolution,
        added_at=now,
        hints=parsed.hints,
    )

    prompter.say("\n".join(["Adding:", *(f"  {line}" for line in cluster.evidence_lines())]))
    prompter.say(f"  ids: {researcher.ids.model_dump(exclude_none=True)}")
    if not prompter.confirm(f"Add {researcher.display_name} as {researcher.researcher_id!r}?"):
        outcome.aborted = True
        return outcome

    researchers.upsert(researcher)
    researchers.save()
    outcome.researcher = researcher
    return outcome


# --------------------------------------------------------------------------------------
# The two paths in
# --------------------------------------------------------------------------------------


def _cluster_from_profile(
    source: SourceName,
    author_id: str,
    adapters: dict[SourceName, SourceAdapter],
    prompter: Prompter,
) -> Cluster | None:
    prompter.say(f"Looking up {source} author {author_id}...")
    try:
        return seed_from_id(source, author_id, adapters)
    except Exception as exc:  # noqa: BLE001 - reported to the user, not raised
        prompter.say(f"Could not fetch that profile: {exc}")
        return None


def _cluster_from_search(
    name: str,
    hints: Hints,
    adapters: dict[SourceName, SourceAdapter],
    settings: Settings,
    prompter: Prompter,
    client: Any | None,
) -> tuple[Cluster | None, Ranking | None]:
    prompter.say(f"Searching for {name!r}...")
    candidates, errors = gather_candidates(name, hints, adapters)
    for error in errors:
        prompter.say(f"  (source unavailable) {error}")
    if not candidates:
        prompter.say("No candidates found. Try a profile link, or add an affiliation hint.")
        return None, None

    clusters = cluster_candidates(candidates)
    prompter.say(f"Found {len(clusters)} distinct candidate(s) across {len(candidates)} source records.")

    ranking: Ranking | None = None
    try:
        ranking = rank_clusters(clusters, name, hints, settings, client=client)
    except RankingUnavailable as exc:
        prompter.say(f"(ranking model unavailable: {exc}; showing candidates unranked)")

    for entry in (ranking.ranked if ranking else []):
        clusters[entry.cluster_index].rank_confidence = entry.confidence
        clusters[entry.cluster_index].rank_reasoning = entry.reasoning

    ordered = _order(clusters, ranking)
    if ranking and ranking.ranked:
        top = ranking.ranked[0]
        prompter.say(f"Best match ({top.confidence:.0%} confident): {clusters[top.cluster_index].display_name}")
        prompter.say(f"  reasoning: {top.reasoning}")
        if ranking.disambiguating_question and top.confidence < 0.8:
            answer = prompter.ask(ranking.disambiguating_question)
            if answer.strip():
                hints.affiliation = hints.affiliation or answer.strip()

    options = ["\n".join(cluster.evidence_lines()) for cluster in ordered]
    choice = prompter.choose("Which of these is the person you mean?", options)
    if choice is None:
        return None, ranking
    return ordered[choice], ranking


def _order(clusters: list[Cluster], ranking: Ranking | None) -> list[Cluster]:
    if not ranking or not ranking.ranked:
        return clusters
    ordered = [clusters[entry.cluster_index] for entry in ranking.ranked]
    ordered.extend(cluster for cluster in clusters if cluster not in ordered)
    return ordered


# --------------------------------------------------------------------------------------
# Committing
# --------------------------------------------------------------------------------------


def _existing_match(cluster: Cluster, researchers: ResearcherStore) -> Researcher | None:
    ids = cluster.ids().model_dump(exclude_none=True)
    for existing in researchers.all():
        current = existing.ids.model_dump(exclude_none=True)
        if any(current.get(key) == value for key, value in ids.items()):
            return existing
    return None


def _merge_into_existing(existing: Researcher, cluster: Cluster, resolution: Resolution) -> Researcher:
    """Adding someone twice fills in missing ids rather than creating a second record."""
    updated = existing.model_copy(deep=True)
    for field_name, value in cluster.ids().model_dump(exclude_none=True).items():
        if getattr(updated.ids, field_name) is None:
            setattr(updated.ids, field_name, value)
    known = set(updated.name_variants) | {updated.display_name}
    updated.name_variants = sorted((known | set(cluster.name_variants)) - {updated.display_name})
    updated.resolution = resolution
    return updated


def _confidence(ranking: Ranking | None, cluster: Cluster, method: ResolutionMethod) -> float:
    """The confidence of the candidate the user chose, not of the model's favourite."""
    if method is ResolutionMethod.URL:
        return 1.0
    if cluster.rank_confidence is not None:
        return cluster.rank_confidence
    return 0.5
