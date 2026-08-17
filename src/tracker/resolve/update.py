"""Changing one researcher record after it was added.

`add` and `import` decide *who* someone is. This module handles what comes after: the
ORCID that was empty last month and is filled in now, the KITopen person id nobody had
when the list was written, a cohort that gained a member, someone who left the group.

Two kinds of change, deliberately kept apart:

* **refresh** — ask the sources again and fill in the ids the record is missing. It never
  overwrites an id the record already holds. A source that now reports a *different* id
  for this person is a possible mix-up, not an update, so it is returned as a conflict
  for a human to adjudicate (`tracker verify-identity` shows the full evidence).
* **edit** — apply exactly what the caller stated: an id, a group, an affiliation, a
  status. These do overwrite, because someone typed them.

Everything is reported back as a list of concrete `field: old -> new` lines, so the chat
front end and the CLI can both say precisely what changed instead of "updated".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..models import Affiliation, Researcher, ResearcherStatus, SourceName
from ..sources.arxiv import author_query
from ..sources.base import Hints, SourceAdapter
from ..store import ResearcherStore
from .candidates import backfill_ids, seed_from_id

#: Id fields on `ResearcherIds` that may be set by hand, and the source each belongs to.
#: `kitopen` is here and nowhere else in the resolve path: the repository has no profile
#: endpoint to look a person up by, so stating the id is the only way to get one.
EDITABLE_IDS = {
    "orcid": SourceName.ORCID,
    "openalex": SourceName.OPENALEX,
    "semantic_scholar": SourceName.SEMANTIC_SCHOLAR,
    "dblp": SourceName.DBLP,
    "kitopen": SourceName.KITOPEN,
    "arxiv_author_query": SourceName.ARXIV,
}

#: Sources a person can be looked up by, most authoritative first.
_SEED_ORDER = (
    ("orcid", SourceName.ORCID),
    ("openalex", SourceName.OPENALEX),
    ("dblp", SourceName.DBLP),
    ("semantic_scholar", SourceName.SEMANTIC_SCHOLAR),
)


class UpdateError(ValueError):
    """The requested change is not one this tool will make."""


@dataclass(slots=True)
class UpdateResult:
    researcher: Researcher
    #: What actually changed, as "field: old -> new". Empty means the call was a no-op.
    changes: list[str] = field(default_factory=list)
    #: A source reporting a different id than the record holds — never applied silently.
    conflicts: list[str] = field(default_factory=list)
    #: Asked for, and already true. Reported so that "set her KITopen id" is answered with
    #: "she already had it" rather than with a claim that something was written.
    already_correct: list[str] = field(default_factory=list)
    #: The backfill trail, and any source that could not be reached.
    notes: list[str] = field(default_factory=list)
    refreshed: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.changes)


def update_researcher(
    researcher: Researcher,
    *,
    researchers: ResearcherStore,
    adapters: dict[SourceName, SourceAdapter] | None = None,
    refresh_ids: bool = False,
    set_ids: dict[str, str] | None = None,
    external_ids: dict[str, str] | None = None,
    add_groups: list[str] | None = None,
    remove_groups: list[str] | None = None,
    fields: list[str] | None = None,
    affiliation: str | None = None,
    display_name: str | None = None,
    status: str | None = None,
    now: datetime | None = None,
    on_progress=None,
) -> UpdateResult:
    """Apply the stated edits, optionally refreshing the ids from the sources first.

    Writes through `researchers` and saves, so a caller that gets an `UpdateResult` back
    knows the change is on disk. Raises `UpdateError` before touching anything if an
    argument is not one this tool accepts.
    """
    result = UpdateResult(researcher=researcher)
    set_ids = {key.lower(): value for key, value in (set_ids or {}).items()}

    unknown = sorted(set(set_ids) - set(EDITABLE_IDS))
    if unknown:
        raise UpdateError(f"unknown id field(s) {unknown}; known: {sorted(EDITABLE_IDS)}")
    if status is not None and status not in tuple(ResearcherStatus):
        raise UpdateError(f"unknown status {status!r}; use 'active' or 'paused'")

    if refresh_ids:
        _refresh(researcher, adapters or {}, result, on_progress=on_progress)

    for name, value in set_ids.items():
        _apply_id(researcher, name, value, result)

    for name, value in (external_ids or {}).items():
        old = researcher.external_ids.get(name)
        if old != value:
            researcher.external_ids[name] = value
            result.changes.append(f"external_ids.{name}: {old or '-'} -> {value}")

    _apply_groups(researcher, add_groups, remove_groups, result)

    if fields is not None and sorted(fields) != sorted(researcher.fields):
        result.changes.append(f"fields: {researcher.fields or '-'} -> {sorted(set(fields))}")
        researcher.fields = sorted(set(fields))

    if affiliation and affiliation not in [a.name for a in researcher.affiliations]:
        # Newest first: a move is far more common than a second post, and the pull's
        # hints read the first entry.
        researcher.affiliations = [Affiliation(name=affiliation), *researcher.affiliations][:6]
        result.changes.append(f"affiliations: + {affiliation}")

    if display_name and display_name != researcher.display_name:
        old = researcher.display_name
        if old not in researcher.name_variants:
            researcher.name_variants = sorted({*researcher.name_variants, old})
        researcher.display_name = display_name
        result.changes.append(f"display_name: {old} -> {display_name}")

    if status is not None and str(researcher.status) != status:
        old = str(researcher.status)
        researcher.status = ResearcherStatus(status)
        result.changes.append(f"status: {old} -> {status}")

    if result.changed:
        researcher.resolution.evidence = [
            *researcher.resolution.evidence,
            f"updated {(now or datetime.now(timezone.utc)).date().isoformat()}: " + "; ".join(result.changes),
        ][-20:]
        researchers.upsert(researcher)
        researchers.save()
    return result


# --------------------------------------------------------------------------------------
# Refresh
# --------------------------------------------------------------------------------------


def _refresh(
    researcher: Researcher,
    adapters: dict[SourceName, SourceAdapter],
    result: UpdateResult,
    *,
    on_progress=None,
) -> None:
    """Ask the sources for the ids this record does not have yet."""
    seed = _seed(researcher, adapters)
    if seed is None:
        result.notes.append(
            "no id to look this person up by (need an ORCID, OpenAlex, DBLP or Semantic Scholar id); "
            "nothing refreshed"
        )
        return

    source, author_id = seed
    if on_progress:
        on_progress(f"re-reading {source} profile {author_id}...")
    try:
        cluster = seed_from_id(source, author_id, adapters)
    except Exception as exc:  # noqa: BLE001 - a dead source is a note, not a failure
        result.notes.append(f"{source} lookup failed: {exc}")
        return

    hints = Hints(
        affiliation=researcher.affiliations[0].name if researcher.affiliations else None,
        fields=researcher.fields,
        orcid=researcher.ids.orcid,
    )
    result.notes.extend(backfill_ids(cluster, adapters, hints))
    result.refreshed = True

    found = cluster.ids().model_dump(exclude_none=True)
    for name, value in found.items():
        current = getattr(researcher.ids, name, None)
        if current is None:
            setattr(researcher.ids, name, value)
            result.changes.append(f"ids.{name}: - -> {value}")
        elif current != value:
            # Two ids for one person at one source means the search found a namesake, or
            # the record is wrong. Either way a human decides, not this function.
            result.conflicts.append(f"{name}: record holds {current}, sources now report {value}")

    if researcher.ids.arxiv_author_query is None and researcher.display_name:
        researcher.ids.arxiv_author_query = author_query(researcher.display_name)
        result.changes.append(f"ids.arxiv_author_query: - -> {researcher.ids.arxiv_author_query}")

    for name in cluster.affiliations[:2]:
        if name not in [a.name for a in researcher.affiliations]:
            researcher.affiliations = [*researcher.affiliations, Affiliation(name=name)][:6]
            result.changes.append(f"affiliations: + {name}")

    fresh_variants = sorted(set(cluster.name_variants) - {*researcher.name_variants, researcher.display_name})
    if fresh_variants:
        researcher.name_variants = sorted({*researcher.name_variants, *fresh_variants})
        result.changes.append(f"name_variants: + {', '.join(fresh_variants)}")


def _seed(
    researcher: Researcher, adapters: dict[SourceName, SourceAdapter]
) -> tuple[SourceName, str] | None:
    for name, source in _SEED_ORDER:
        value = getattr(researcher.ids, name, None)
        if value and source in adapters:
            return source, value
    return None


# --------------------------------------------------------------------------------------
# Edits
# --------------------------------------------------------------------------------------


def _apply_id(researcher: Researcher, name: str, value: str, result: UpdateResult) -> None:
    old = getattr(researcher.ids, name, None)
    new = value.strip() or None
    if old == new:
        result.already_correct.append(f"ids.{name} is already {new}")
        return
    # Assignment is validated (ORCIDs are normalized, malformed ones rejected), so a bad
    # value fails here rather than at the next pull.
    try:
        setattr(researcher.ids, name, new)
    except Exception as exc:  # noqa: BLE001 - pydantic's message is the useful one
        raise UpdateError(f"{name}: {exc}") from exc
    result.changes.append(f"ids.{name}: {old or '-'} -> {new or '-'}")


def _apply_groups(
    researcher: Researcher,
    add_groups: list[str] | None,
    remove_groups: list[str] | None,
    result: UpdateResult,
) -> None:
    before = set(researcher.groups)
    after = (before | set(add_groups or [])) - set(remove_groups or [])
    if after == before:
        if add_groups or remove_groups:
            result.already_correct.append(f"groups are already {sorted(before) or 'empty'}")
        return
    researcher.groups = sorted(after)
    added = sorted(after - before)
    dropped = sorted(before - after)
    if added:
        result.changes.append(f"groups: + {', '.join(added)}")
    if dropped:
        result.changes.append(f"groups: - {', '.join(dropped)}")
