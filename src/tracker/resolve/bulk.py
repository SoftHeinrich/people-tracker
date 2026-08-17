"""Bulk import of a curated researcher list.

A hand-maintained list is a much better starting point than a name search: someone has
already decided who is on it and, usually, pinned at least one authoritative id. The
importer therefore skips the disambiguation conversation entirely and goes straight to
filling in the ids the list does not carry.

The `kikit` format is the `poeple.yml` of https://github.com/wadoon/kikit-bibliography —
a KIT bibliography site that lists each professor with a DBLP pid and a KIT
publication-database person id:

    Beckert:
      kit: "p3037.105"
      dblp: "b/BBeckert"
      kikit: True
      ess: False
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

from ..models import Affiliation, Researcher, Resolution, ResolutionMethod, SourceName
from ..sources.arxiv import author_query
from ..sources.base import Hints, SourceAdapter
from ..store import ResearcherStore
from .candidates import Cluster, backfill_ids, researcher_id_for, seed_from_id

# Keys in a source file that name an id at a system we pull from. Anything else is kept
# in `external_ids` so the record can still be traced back to the list.
_PULLABLE = {
    "dblp": SourceName.DBLP,
    "orcid": SourceName.ORCID,
    "openalex": SourceName.OPENALEX,
    "semantic_scholar": SourceName.SEMANTIC_SCHOLAR,
    "kitopen": SourceName.KITOPEN,
    # The KiKIT list calls the KITopen person id 'kit'.
    "kit": SourceName.KITOPEN,
}

_ID_FIELD = {
    SourceName.DBLP: "dblp",
    SourceName.ORCID: "orcid",
    SourceName.OPENALEX: "openalex",
    SourceName.SEMANTIC_SCHOLAR: "semantic_scholar",
    SourceName.KITOPEN: "kitopen",
}


@dataclass(slots=True)
class ImportEntry:
    """One line of the source list, before anything has been looked up."""

    key: str
    ids: dict[str, str] = field(default_factory=dict)
    external_ids: dict[str, str] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    display_name: str | None = None
    affiliation: str | None = None
    groups: list[str] = field(default_factory=list)

    @property
    def group_labels(self) -> list[str]:
        """Explicit groups, plus any boolean flag the list sets to true."""
        return sorted({*self.groups, *(name for name, value in self.flags.items() if value)})


@dataclass(slots=True)
class ImportResult:
    added: list[Researcher] = field(default_factory=list)
    updated: list[Researcher] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (key, reason)
    notes: list[str] = field(default_factory=list)

    @property
    def researcher_ids(self) -> list[str]:
        return [r.researcher_id for r in self.added + self.updated]


def load_source(location: str) -> str:
    """Read the list from a path or a URL (raw GitHub links work as they are)."""
    if location.startswith(("http://", "https://")):
        return _fetch(location)
    return Path(location).read_text(encoding="utf-8")


def _fetch(url: str) -> str:
    response = httpx.get(_raw_github(url), follow_redirects=True, timeout=30.0)
    if response.status_code == 429:
        # raw.githubusercontent.com rate-limits per client address and takes no key, so a
        # shared or cloud address can be refused all day. The contents API is a different
        # budget and serves the identical bytes.
        api_url = _github_contents_api(url)
        if api_url:
            response = httpx.get(
                api_url,
                headers={"Accept": "application/vnd.github.raw"},
                follow_redirects=True,
                timeout=30.0,
            )
    response.raise_for_status()
    return response.text


def _raw_github(url: str) -> str:
    """Turn a GitHub blob link into its raw equivalent so the fetch returns YAML."""
    if "github.com" in url and "/blob/" in url:
        return url.replace("github.com", "raw.githubusercontent.com").replace("/blob/", "/")
    return url


def _github_contents_api(url: str) -> str | None:
    """`.../owner/repo/blob/ref/path` -> the contents API for the same file."""
    for host, marker in (("github.com", "/blob/"), ("raw.githubusercontent.com", "/")):
        if host not in url:
            continue
        try:
            _, tail = url.split(f"{host}/", 1)
        except ValueError:  # pragma: no cover - guarded by the `in` test above
            return None
        parts = tail.split("/")
        if host == "github.com":
            if marker not in url or len(parts) < 5:
                continue
            owner, repo, _blob, ref, *path = parts
        else:
            if len(parts) < 4:
                continue
            owner, repo, ref, *path = parts
        if not path:
            continue
        return f"https://api.github.com/repos/{owner}/{repo}/contents/{'/'.join(path)}?ref={ref}"
    return None


def parse_kikit(text: str) -> list[ImportEntry]:
    payload = yaml.safe_load(text) or {}
    if not isinstance(payload, dict):
        raise ValueError("expected a mapping of person -> ids at the top level")

    entries: list[ImportEntry] = []
    for key, value in payload.items():
        if not isinstance(value, dict):
            continue
        entry = ImportEntry(key=str(key))
        for field_name, raw in value.items():
            if isinstance(raw, bool):
                entry.flags[str(field_name)] = raw
            elif raw is None:
                continue
            elif str(field_name).lower() in _PULLABLE:
                entry.ids[str(field_name).lower()] = str(raw).strip()
            else:
                entry.external_ids[str(field_name).lower()] = str(raw).strip()
        entries.append(entry)
    return entries


def parse_simple(text: str) -> list[ImportEntry]:
    """A plain list for any group.

    Either a list of records or a mapping of key -> record; every id key that names a
    source we pull from is used, the rest is kept as an external id:

        - name: Jane Zhang
          orcid: 0000-0002-1825-0097
          dblp: 56/953
          affiliation: KIT
          groups: [robotics-lab]
    """
    payload = yaml.safe_load(text) or []
    if isinstance(payload, dict):
        items = [{"key": key, **(value or {})} for key, value in payload.items()]
    elif isinstance(payload, list):
        items = [dict(item) for item in payload if isinstance(item, dict)]
    else:
        raise ValueError("expected a list of people or a mapping of person -> ids")

    entries: list[ImportEntry] = []
    for item in items:
        name = item.pop("name", None) or item.pop("key", None)
        if not name:
            continue
        entry = ImportEntry(key=str(name), display_name=str(name))
        entry.affiliation = _pop_text(item, "affiliation")
        groups = item.pop("groups", None) or item.pop("group", None)
        entry.groups = [str(g) for g in (groups if isinstance(groups, list) else [groups]) if g]
        for field_name, raw in item.items():
            if isinstance(raw, bool):
                entry.flags[str(field_name)] = raw
            elif raw is None:
                continue
            elif str(field_name).lower() in _PULLABLE:
                entry.ids[str(field_name).lower()] = str(raw).strip()
            else:
                entry.external_ids[str(field_name).lower()] = str(raw).strip()
        entries.append(entry)
    return entries


def _pop_text(item: dict, key: str) -> str | None:
    value = item.pop(key, None)
    return str(value) if value else None


PARSERS = {"kikit": parse_kikit, "simple": parse_simple}


def import_researchers(
    text: str,
    *,
    adapters: dict[SourceName, SourceAdapter],
    researchers: ResearcherStore,
    source_format: str = "kikit",
    affiliation: str | None = None,
    only_flag: str | None = None,
    group: str | None = None,
    source_label: str = "curated list",
    on_progress=None,
) -> ImportResult:
    """Resolve every entry in the list and write the ones that resolved.

    `only_flag` keeps just the entries whose boolean flag of that name is true — the
    KiKIT list marks membership with `kikit: True` and `ess: True`, and usually you want
    one group, not the union.
    """
    parser = PARSERS.get(source_format)
    if parser is None:
        raise ValueError(f"unknown format {source_format!r}; known: {sorted(PARSERS)}")

    result = ImportResult()
    entries = parser(text)
    if only_flag:
        entries = [entry for entry in entries if entry.flags.get(only_flag)]

    hints = Hints(affiliation=affiliation)
    taken = {r.researcher_id for r in researchers.all()}

    for entry in entries:
        if on_progress:
            on_progress(entry.key)
        try:
            researcher, was_update = _import_one(
                entry, adapters, researchers, hints, affiliation, source_label, taken, group
            )
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the import
            result.skipped.append((entry.key, str(exc)))
            continue
        if researcher is None:
            result.skipped.append((entry.key, "no usable identifier in the list"))
            continue
        taken.add(researcher.researcher_id)
        (result.updated if was_update else result.added).append(researcher)

    researchers.save()
    return result


def _import_one(
    entry: ImportEntry,
    adapters: dict[SourceName, SourceAdapter],
    researchers: ResearcherStore,
    hints: Hints,
    affiliation: str | None,
    source_label: str,
    taken: set[str],
    group: str | None = None,
) -> tuple[Researcher | None, bool]:
    seed_source, seed_id = _seed(entry)
    if seed_source is None:
        return None, False

    cluster = seed_from_id(seed_source, seed_id, adapters)
    if not cluster.display_name:
        cluster.members[0].display_name = entry.display_name or entry.key
    groups = sorted({*entry.group_labels, *([group] if group else [])})
    # Ids the list stated but the seed lookup did not produce (a KITopen person id has no
    # profile endpoint to seed from, but it is still what the pull needs).
    listed_ids = {_ID_FIELD[_PULLABLE[key]]: value for key, value in entry.ids.items()}
    notes = backfill_ids(cluster, adapters, hints)

    existing = _existing(cluster, researchers)
    now = datetime.now(timezone.utc)
    resolution = Resolution(
        method=ResolutionMethod.MANUAL,
        confidence=1.0,
        evidence=[f"imported from {source_label} as {entry.key!r}", *cluster.evidence_lines()],
        alternatives_rejected=notes,
        resolved_at=now,
    )

    if existing is not None:
        for name, value in {**cluster.ids().model_dump(exclude_none=True), **listed_ids}.items():
            if getattr(existing.ids, name) is None:
                setattr(existing.ids, name, value)
        existing.external_ids.update(entry.external_ids)
        existing.groups = sorted(set(existing.groups) | set(groups))
        existing.resolution = resolution
        researchers.upsert(existing)
        return existing, True

    ids = cluster.ids()
    for name, value in listed_ids.items():
        if getattr(ids, name) is None:
            setattr(ids, name, value)
    ids.arxiv_author_query = author_query(cluster.display_name)
    researcher = Researcher(
        researcher_id=researcher_id_for(cluster, taken),
        display_name=cluster.display_name,
        name_variants=cluster.name_variants,
        ids=ids,
        affiliations=[
            Affiliation(name=name)
            for name in (cluster.affiliations or [n for n in (entry.affiliation, affiliation) if n])[:5]
        ],
        groups=groups,
        external_ids=entry.external_ids,
        added_at=now,
        added_by_input=f"{source_label}:{entry.key}",
        resolution=resolution,
    )
    researchers.upsert(researcher)
    return researcher, False


def _seed(entry: ImportEntry) -> tuple[SourceName | None, str]:
    """Prefer the most authoritative id the list carries that we can look a person up by."""
    for key in ("orcid", "openalex", "dblp", "semantic_scholar"):
        if entry.ids.get(key):
            return _PULLABLE[key], entry.ids[key]
    return None, ""


def _existing(cluster: Cluster, researchers: ResearcherStore) -> Researcher | None:
    ids = cluster.ids().model_dump(exclude_none=True)
    for candidate in researchers.all():
        current = candidate.ids.model_dump(exclude_none=True)
        if any(current.get(key) == value for key, value in ids.items()):
            return candidate
    return None
