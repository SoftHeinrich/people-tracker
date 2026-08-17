"""Finding the people a name could refer to, and collapsing them into distinct humans.

Searching four sources for "Wei Zhang" returns dozens of author records, and several of
them are the *same* person seen from different databases. Clustering happens before any
model is involved, on hard evidence only:

* a shared ORCID — decisive;
* two or more shared DOIs — decisive in practice;
* the same name plus a shared affiliation or three shared coauthors.

What comes out is a handful of candidate people, each carrying the ids it maps to at
every source, which is exactly what a `Researcher` record needs.
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from ..models import Researcher, ResearcherIds, SourceName
from ..sources.base import AuthorCandidate, Hints, SourceAdapter
from ..sources.registry import IDENTITY_SOURCES
from rapidfuzz import fuzz

from ..textutil import normalize_title, slugify, surname

MIN_SHARED_DOIS = 2
MIN_SHARED_COAUTHORS = 3


@dataclass(slots=True)
class Cluster:
    """One distinct person, as seen across several sources."""

    members: list[AuthorCandidate] = field(default_factory=list)
    # Filled in by the ranking step, so the confidence recorded on the researcher record
    # belongs to the candidate the user actually picked.
    rank_confidence: float | None = None
    rank_reasoning: str | None = None

    @property
    def display_name(self) -> str:
        # Prefer the longest name: 'Yoshua Bengio' over 'Y. Bengio'.
        return max((member.display_name for member in self.members), key=len, default="")

    @property
    def orcid(self) -> str | None:
        return next((member.orcid for member in self.members if member.orcid), None)

    @property
    def name_variants(self) -> list[str]:
        names = {member.display_name for member in self.members}
        for member in self.members:
            names.update(member.alternate_names)
        names.discard(self.display_name)
        return sorted(name for name in names if name)

    @property
    def affiliations(self) -> list[str]:
        seen: list[str] = []
        for member in self.members:
            for affiliation in member.affiliations:
                if affiliation not in seen:
                    seen.append(affiliation)
        return seen

    @property
    def top_titles(self) -> list[str]:
        titles: list[str] = []
        for member in self.members:
            for title in member.top_titles:
                if title not in titles:
                    titles.append(title)
        return titles[:8]

    @property
    def coauthors(self) -> list[str]:
        names: list[str] = []
        for member in self.members:
            for name in member.top_coauthors:
                if name not in names:
                    names.append(name)
        return names[:12]

    @property
    def works_count(self) -> int | None:
        counts = [member.works_count for member in self.members if member.works_count is not None]
        return max(counts) if counts else None

    def ids(self) -> ResearcherIds:
        ids = ResearcherIds(orcid=self.orcid)
        for member in self.members:
            if member.source == SourceName.OPENALEX and not ids.openalex:
                ids.openalex = member.author_id
            elif member.source == SourceName.SEMANTIC_SCHOLAR and not ids.semantic_scholar:
                ids.semantic_scholar = member.author_id
            elif member.source == SourceName.DBLP and not ids.dblp:
                ids.dblp = member.author_id
            elif member.source == SourceName.ORCID and not ids.orcid:
                ids.orcid = member.author_id
        return ids

    def dois(self) -> set[str]:
        return {doi for member in self.members for doi in member.sample_dois}

    def evidence_lines(self) -> list[str]:
        lines = [f"{self.display_name}"]
        if self.orcid:
            lines.append(f"  orcid: {self.orcid}")
        if self.affiliations:
            lines.append("  affiliations: " + "; ".join(self.affiliations[:3]))
        if self.works_count:
            lines.append(f"  works: {self.works_count}")
        lines.append("  sources: " + ", ".join(f"{m.source}={m.author_id}" for m in self.members))
        for title in self.top_titles[:5]:
            lines.append(f"  - {title}")
        if self.coauthors:
            lines.append("  coauthors: " + ", ".join(self.coauthors[:8]))
        return lines

    def as_dict(self) -> dict[str, object]:
        """Compact view handed to the ranking model."""
        return {
            "display_name": self.display_name,
            "name_variants": self.name_variants[:5],
            "orcid": self.orcid,
            "affiliations": self.affiliations[:5],
            "works_count": self.works_count,
            "source_ids": {str(member.source): member.author_id for member in self.members},
            "recent_titles": self.top_titles[:6],
            "frequent_coauthors": self.coauthors[:10],
        }


# --------------------------------------------------------------------------------------
# Gathering
# --------------------------------------------------------------------------------------


def gather_candidates(
    name: str,
    hints: Hints,
    adapters: dict[SourceName, SourceAdapter],
    *,
    sources: Iterable[SourceName] = IDENTITY_SOURCES,
    limit: int = 10,
) -> tuple[list[AuthorCandidate], list[str]]:
    """Search every identity source in parallel. Returns (candidates, per-source errors)."""
    targets = [
        (source, adapters[source])
        for source in sources
        if source in adapters and adapters[source].supports_author_search
    ]

    def search(pair: tuple[SourceName, SourceAdapter]) -> tuple[SourceName, list[AuthorCandidate] | Exception]:
        source, adapter = pair
        try:
            return source, adapter.search_authors(name, hints, limit=limit)
        except Exception as exc:  # noqa: BLE001 - one dead source must not stop the search
            return source, exc

    candidates: list[AuthorCandidate] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        for source, result in pool.map(search, targets):
            if isinstance(result, Exception):
                errors.append(f"{source}: {result}")
            else:
                candidates.extend(result)
    return candidates, errors


def seed_from_id(source: SourceName, author_id: str, adapters: dict[SourceName, SourceAdapter]) -> Cluster:
    """Build a cluster from a profile the user linked directly."""
    profile = adapters[source].fetch_author(author_id)
    return Cluster(
        members=[
            AuthorCandidate(
                source=profile.source,
                author_id=profile.author_id,
                display_name=profile.display_name,
                alternate_names=profile.alternate_names,
                affiliations=profile.affiliations,
                orcid=profile.orcid,
                works_count=profile.works_count,
                url=profile.url,
            )
        ]
    )


# --------------------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------------------


def cluster_candidates(candidates: list[AuthorCandidate]) -> list[Cluster]:
    """Group candidates that are demonstrably the same person."""
    parent = list(range(len(candidates)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            if same_person(candidates[i], candidates[j]):
                union(i, j)

    grouped: dict[int, Cluster] = {}
    for index, candidate in enumerate(candidates):
        grouped.setdefault(find(index), Cluster()).members.append(candidate)

    clusters = list(grouped.values())
    clusters.sort(key=lambda cluster: (-(cluster.works_count or 0), cluster.display_name))
    return clusters


def same_person(left: AuthorCandidate, right: AuthorCandidate) -> bool:
    if left.source == right.source and left.author_id == right.author_id:
        return True
    if left.orcid and right.orcid:
        return left.orcid == right.orcid
    if len(set(left.sample_dois) & set(right.sample_dois)) >= MIN_SHARED_DOIS:
        return True
    if not _names_compatible(left, right):
        return False
    if _affiliation_overlap(left.affiliations, right.affiliations):
        return True
    return len(set(left.top_coauthors) & set(right.top_coauthors)) >= MIN_SHARED_COAUTHORS


def _names_compatible(left: AuthorCandidate, right: AuthorCandidate) -> bool:
    left_names = {left.display_name, *left.alternate_names}
    right_names = {right.display_name, *right.alternate_names}
    if {name.lower() for name in left_names} & {name.lower() for name in right_names}:
        return True
    # 'Y. Bengio' and 'Yoshua Bengio': same surname, compatible initial.
    if surname(left.display_name) != surname(right.display_name):
        return False
    return left.display_name[:1].lower() == right.display_name[:1].lower()


AFFILIATION_SIMILARITY = 0.85

# Words that appear in half the institutions on earth and so distinguish nothing.
_GENERIC_AFFILIATION_TOKENS = frozenset(
    {
        "university", "universite", "universitat", "universidad", "universita", "univ",
        "institute", "institut", "inst", "technology", "technical", "college", "school",
        "department", "dept", "laboratory", "laboratoire", "lab", "center", "centre",
        "national", "international", "research", "science", "sciences", "faculty",
        "academy", "academic", "group", "division", "unit", "of", "for", "and", "the",
        "de", "der", "des", "di", "du", "la", "le", "et", "fur", "gmbh", "inc", "ltd",
    }
)


def _distinctive_tokens(name: str) -> set[str]:
    """The parts of an institution name that actually identify it ('karlsruhe')."""
    return {token for token in normalize_title(name).split() if len(token) >= 4 and token not in _GENERIC_AFFILIATION_TOKENS}


def _affiliation_overlap(left: list[str], right: list[str]) -> bool:
    """Institution names vary by source ('Karlsruhe Institute of Technology' against
    'Karlsruhe Inst. of Technology, Germany'), so compare them on their distinctive
    words rather than character by character."""
    normalized_left = {normalize_title(item) for item in left if item}
    normalized_right = {normalize_title(item) for item in right if item}
    if normalized_left & normalized_right:
        return True
    for a in normalized_left:
        for b in normalized_right:
            if not a or not b:
                continue
            if a in b or b in a:
                return True
            if _distinctive_tokens(a) & _distinctive_tokens(b):
                return True
            if fuzz.token_set_ratio(a, b) / 100.0 >= AFFILIATION_SIMILARITY:
                return True
    return False


def backfill_ids(cluster: Cluster, adapters: dict[SourceName, SourceAdapter], hints: Hints) -> list[str]:
    """Extend a confirmed cluster to the sources it is still missing.

    Returns a list of notes describing what was found, for the audit trail. Failures are
    non-fatal: a researcher with four of six ids still pulls from four sources.
    """
    notes: list[str] = []

    # ORCID first, and only then OpenAlex: an ORCID found here is the strongest way into
    # OpenAlex, so asking OpenAlex before the ORCID search has run throws that away. A
    # list keyed on DBLP pids — which is the common case — has no ORCID until this step.
    if not cluster.ids().orcid and SourceName.ORCID in adapters:
        found = _orcid_by_name(cluster, adapters, hints)
        if found:
            cluster.members.append(found)
            notes.append(f"orcid matched by name and affiliation: {found.author_id}")

    orcid = cluster.ids().orcid
    if orcid and not cluster.ids().openalex and SourceName.OPENALEX in adapters:
        try:
            profile = adapters[SourceName.OPENALEX].fetch_author(orcid)
            cluster.members.append(_candidate_from_profile(profile))
            notes.append(f"openalex resolved from orcid: {profile.author_id}")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"openalex lookup by orcid failed: {exc}")

    _attach_samples(cluster, adapters)

    # OpenAlex belongs here too: it is the primary discovery source, so a person without
    # an ORCID must still be findable there by corroborated search rather than left with
    # no OpenAlex id at all.
    for source in (SourceName.OPENALEX, SourceName.SEMANTIC_SCHOLAR, SourceName.DBLP):
        if source not in adapters or source in {member.source for member in cluster.members}:
            continue
        match = _match_by_search(cluster, adapters[source], hints)
        if match:
            cluster.members.append(match)
            notes.append(f"{source} matched: {match.author_id}")
        else:
            # Recorded, because "we looked and could not corroborate a match" and "we
            # never asked" are different facts when someone later wonders why a source
            # contributes nothing for this person.
            notes.append(f"{source}: no candidate corroborated by orcid, shared DOIs or affiliation")

    return notes


def _attach_samples(cluster: Cluster, adapters: dict[SourceName, SourceAdapter]) -> None:
    """Give the cluster some sample DOIs and coauthors to match other sources against.

    A cluster seeded from a bare profile link knows nothing about the person's papers,
    which is exactly the evidence needed to recognise them at another source.
    """
    if cluster.dois():
        return
    for member in cluster.members:
        adapter = adapters.get(member.source)
        if adapter is None:
            continue
        try:
            adapter.attach_samples(member)
        except Exception:  # noqa: BLE001 - best effort, never fatal
            continue
        if member.sample_dois:
            return


def _candidate_from_profile(profile: object) -> AuthorCandidate:
    return AuthorCandidate(
        source=profile.source,  # type: ignore[attr-defined]
        author_id=profile.author_id,  # type: ignore[attr-defined]
        display_name=profile.display_name,  # type: ignore[attr-defined]
        alternate_names=profile.alternate_names,  # type: ignore[attr-defined]
        affiliations=profile.affiliations,  # type: ignore[attr-defined]
        orcid=profile.orcid,  # type: ignore[attr-defined]
        works_count=profile.works_count,  # type: ignore[attr-defined]
        url=profile.url,  # type: ignore[attr-defined]
    )


def _orcid_by_name(cluster: Cluster, adapters: dict[SourceName, SourceAdapter], hints: Hints) -> AuthorCandidate | None:
    search_hints = Hints(affiliation=hints.affiliation or (cluster.affiliations[0] if cluster.affiliations else None))
    try:
        found = adapters[SourceName.ORCID].search_authors(cluster.display_name, search_hints, limit=5)
    except Exception:  # noqa: BLE001
        return None
    # Corroboration is on evidence the cluster actually carries: a shared ORCID, shared
    # DOIs, or an affiliation both sides state. A stated hint is not evidence about which
    # human this is — every KIT researcher matches "KIT" — so it narrows the search and
    # nothing else.
    for candidate in found:
        if candidate.orcid and cluster.orcid and candidate.orcid == cluster.orcid:
            return candidate
        if len(set(candidate.sample_dois) & cluster.dois()) >= MIN_SHARED_DOIS:
            return candidate
        if _names_compatible(candidate, cluster.members[0]) and _affiliation_overlap(
            candidate.affiliations, cluster.affiliations
        ):
            return candidate
    return None


def _match_by_search(cluster: Cluster, adapter: SourceAdapter, hints: Hints) -> AuthorCandidate | None:
    """Only accept a match another source's evidence corroborates."""
    try:
        found = adapter.search_authors(cluster.display_name, hints, limit=5)
    except Exception:  # noqa: BLE001
        return None
    known_dois = cluster.dois()
    for candidate in found:
        if candidate.orcid and cluster.orcid and candidate.orcid == cluster.orcid:
            return candidate
        if len(set(candidate.sample_dois) & known_dois) >= MIN_SHARED_DOIS:
            return candidate
        if _names_compatible(candidate, cluster.members[0]) and _affiliation_overlap(
            candidate.affiliations, cluster.affiliations
        ):
            return candidate
    return None


# --------------------------------------------------------------------------------------
# Building the record
# --------------------------------------------------------------------------------------


def researcher_id_for(cluster: Cluster, taken: set[str]) -> str:
    """A readable, stable id: 'jane-zhang-kit', disambiguated if it collides."""
    base = slugify(cluster.display_name) or "researcher"
    affiliation = cluster.affiliations[0] if cluster.affiliations else ""
    if affiliation:
        suffix = slugify(_affiliation_token(affiliation), max_length=12)
        if suffix:
            base = f"{base}-{suffix}"
    if base not in taken:
        return base
    for counter in range(2, 100):
        candidate = f"{base}-{counter}"
        if candidate not in taken:
            return candidate
    return f"{base}-{len(taken)}"


def _affiliation_token(affiliation: str) -> str:
    """'Karlsruhe Institute of Technology, Germany' -> 'kit'.

    Only the part before the first comma is used: sources append the city and country,
    and folding those into the initials produces noise like 'kitg' instead of 'kit'.
    """
    head = affiliation.split(",", 1)[0]
    words = [word for word in head.split() if word[:1].isalpha()]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    initials = "".join(word[0] for word in words if word[0].isupper())
    return initials if len(initials) >= 2 else words[0]


def build_researcher(
    cluster: Cluster,
    *,
    researcher_id: str,
    raw_input: str,
    resolution,  # models.Resolution
    added_at,
    hints: Hints,
) -> Researcher:
    from ..models import Affiliation
    from ..sources.arxiv import author_query

    ids = cluster.ids()
    ids.arxiv_author_query = author_query(cluster.display_name)
    return Researcher(
        researcher_id=researcher_id,
        display_name=cluster.display_name,
        name_variants=cluster.name_variants,
        ids=ids,
        affiliations=[Affiliation(name=name) for name in cluster.affiliations[:5]],
        fields=list(hints.fields),
        homepage=hints.homepage,
        added_at=added_at,
        added_by_input=raw_input,
        resolution=resolution,
    )
