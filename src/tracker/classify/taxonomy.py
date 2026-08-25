"""The CORE taxonomy: the vocabulary a paper is classified into, and the table behind it.

Two things are kept apart on purpose:

* `CoreRank` — the closed vocabulary. Eight tiers are CORE's own; `not-applicable` and
  `unknown` are ours, because a taxonomy that cannot label a journal article or a venue
  the table has never heard of would push those papers into a silent gap instead of a
  stated one. Every classified paper carries exactly one of these ten labels.
* `Taxonomy` — the table mapping a venue to a tier. It is data, not code, and it belongs
  to the store rather than to the installed package: `data/core_ranks.json` is the table
  in force, this repository's copy of it is the fallback for a store that has none, and
  `TRACKER_CORE_TABLE` overrides both. `tracker taxonomy --localize` writes the current
  table into a store so it can be corrected in place — a rank you disagree with is an
  edit to a local file, not a fork of the tool.

Nothing outside this module decides what rank a venue holds — a lookup returns a table
entry and the rank is read off it. That is what makes an assignment checkable after the
fact: it records the entry key it came from, and `classify.gate.verify_assignment`
re-derives the rank from the table rather than trusting the stored value.
"""

from __future__ import annotations

import csv
import io
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz, process

from ..config import DEFAULT_DATA_DIR
from ..models import Strict
from ..store import read_json
from ..textutil import normalize_title, slugify, stable_hash

#: The table lives in the store, next to the papers it classifies — `data/core_ranks.json`,
#: versioned like the watchlist. Not in the installed package: a rank you disagree with
#: should be an edit to a local file you can see and commit, not a fork of the tool.
LOCAL_TABLE_NAME = "core_ranks.json"

#: The table this repository ships, used by a store that has not localized one of its own.
DEFAULT_TABLE_PATH = DEFAULT_DATA_DIR / LOCAL_TABLE_NAME

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

#: Words that carry no venue identity — every second conference has them in its title.
TITLE_STOPWORDS = frozenset(
    {
        "the", "of", "on", "in", "and", "for", "a", "an", "acm", "ieee", "ifip", "usenix",
        "international", "national", "european", "annual", "conference", "symposium",
        "workshop", "proceedings", "joint", "meeting", "congress", "st", "nd", "rd", "th",
    }
)


class CoreRank(StrEnum):
    """The vocabulary. The first nine tiers are CORE's; the last two are this tool's."""

    A_STAR = "A*"
    A = "A"
    B = "B"
    C = "C"
    AUSTRALASIAN_B = "Australasian B"
    AUSTRALASIAN_C = "Australasian C"
    NATIONAL = "National"
    REGIONAL = "Regional"
    UNRANKED = "Unranked"

    #: The paper is not the kind of work CORE ranks (a journal article, a preprint, a
    #: thesis). Distinct from `unknown`, which is a conference paper we could not place.
    NOT_APPLICABLE = "not-applicable"
    UNKNOWN = "unknown"


#: Labels the portal export carries that state no tier at all: a venue awaiting a round
#: (`TBR`), one that became a journal, or a multiconference umbrella. The row is dropped
#: rather than mapped — a paper at a venue we have no rank for belongs in `unknown`, and
#: guessing `Unranked` for it would state something CORE did not.
NOT_A_TIER = frozenset({"tbr", "to be ranked", "journal published", "multiconference", "multi-conference"})

#: The tiers a table may state. A table row claiming `unknown` is a malformed row: that
#: label is a statement about our lookup, never about the venue.
CORE_TIERS = frozenset(
    {
        CoreRank.A_STAR,
        CoreRank.A,
        CoreRank.B,
        CoreRank.C,
        CoreRank.AUSTRALASIAN_B,
        CoreRank.AUSTRALASIAN_C,
        CoreRank.NATIONAL,
        CoreRank.REGIONAL,
        CoreRank.UNRANKED,
    }
)

#: Report order, best first. Ties are broken by the caller.
RANK_ORDER: dict[CoreRank, int] = {rank: index for index, rank in enumerate(CoreRank)}


class TaxonomyError(RuntimeError):
    """The table could not be read, or states something outside the vocabulary."""


def local_table_path(settings) -> Path:
    """Where a store keeps its own table, whether or not one is there yet."""
    return settings.data_dir / LOCAL_TABLE_NAME


def resolve_table_path(settings) -> Path:
    """The table in force, most specific first.

    `TRACKER_CORE_TABLE` names one explicitly; failing that the store's own
    `core_ranks.json`; failing that the table this repository ships. The order matters
    more than it looks:
    a classification records which table produced it, so "which file answered" has to be
    a stated rule rather than whatever happened to be importable.
    """
    if settings.core_taxonomy_path:
        return Path(settings.core_taxonomy_path)
    local = local_table_path(settings)
    return local if local.exists() else DEFAULT_TABLE_PATH


def write_table(taxonomy: Taxonomy, path: Path, *, note: str | None = None) -> None:
    """Write a loaded table out in our JSON shape.

    Also how a CORE portal CSV becomes a local table: read once, written back in the
    form that is meant to be edited by hand.
    """
    from ..store import write_json

    document: dict[str, Any] = {"version": taxonomy.version}
    if note:
        document["note"] = note
    document["entries"] = [
        {
            "acronym": entry.acronym,
            "title": entry.title,
            "rank": str(entry.rank),
            "edition": entry.edition,
            **({"aliases": entry.aliases} if entry.aliases else {}),
        }
        for entry in taxonomy.entries
    ]
    write_json(path, document)


def normalize_acronym(text: str) -> str:
    """'ESEC/FSE' -> 'ESECFSE', 'ICSE 2024' -> 'ICSE2024'. Case and punctuation go."""
    return _NON_ALNUM.sub("", text.lower())


def significant_tokens(title: str) -> set[str]:
    return {token for token in normalize_title(title).split() if token not in TITLE_STOPWORDS}


class CoreEntry(Strict):
    """One row of the table: a venue and the tier CORE gave it in one edition."""

    key: str
    acronym: str
    title: str
    rank: CoreRank
    edition: str
    aliases: list[str] = []

    @property
    def acronym_norm(self) -> str:
        return normalize_acronym(self.acronym)

    @property
    def title_norm(self) -> str:
        return normalize_title(self.title)

    @property
    def alias_norms(self) -> set[str]:
        return {normalize_acronym(alias) for alias in self.aliases if alias}

    def label(self) -> str:
        return f"{self.acronym} — {self.title} ({self.rank}, {self.edition})"


class Taxonomy:
    """A loaded table, indexed for lookup.

    `digest` is a hash of the file's contents. Every assignment records it, so a stored
    classification says which table produced it and drifts loudly rather than silently
    when the table is replaced.
    """

    def __init__(self, *, version: str, digest: str, entries: list[CoreEntry], path: Path | None = None) -> None:
        self.version = version
        self.digest = digest
        self.path = path
        self.entries = entries
        self._by_key: dict[str, CoreEntry] = {entry.key: entry for entry in entries}
        self._by_acronym: dict[str, list[CoreEntry]] = {}
        self._by_title: dict[str, list[CoreEntry]] = {}
        for entry in entries:
            self._by_acronym.setdefault(entry.acronym_norm, []).append(entry)
            for alias in entry.alias_norms:
                self._by_acronym.setdefault(alias, []).append(entry)
            self._by_title.setdefault(entry.title_norm, []).append(entry)
        self._title_choices = list(self._by_title)

    # -- loading ----------------------------------------------------------------

    @classmethod
    def load(cls, path: Path | None = None) -> Taxonomy:
        """Load the table. `.csv` is read as a CORE portal export, `.json` as ours."""
        source = Path(path) if path is not None else DEFAULT_TABLE_PATH
        if not source.exists():
            raise TaxonomyError(f"no CORE table at {source}")
        digest = stable_hash(source.read_text(encoding="utf-8"))
        if source.suffix.lower() == ".csv":
            version, rows = _read_core_csv(source)
        else:
            version, rows = _read_json(source)
        entries = _build_entries(rows, source)
        if not entries:
            raise TaxonomyError(f"{source} holds no usable rows")
        return cls(version=version, digest=digest, entries=entries, path=source)

    # -- lookup -----------------------------------------------------------------

    def __len__(self) -> int:
        return len(self.entries)

    def get(self, key: str) -> CoreEntry | None:
        return self._by_key.get(key)

    def by_acronym(self, text: str) -> list[CoreEntry]:
        """Entries whose acronym or alias is exactly this string, ignoring punctuation."""
        return list(self._by_acronym.get(normalize_acronym(text), []))

    def by_title(self, text: str) -> list[CoreEntry]:
        return list(self._by_title.get(normalize_title(text), []))

    def nearest(self, text: str, limit: int = 6, floor: int = 70) -> list[tuple[CoreEntry, float]]:
        """Fuzzy title matches, best first — candidates for a decision, never a decision.

        Deterministic: same text, same table, same list, which is what lets a resumed
        run see the candidates the interrupted one saw.
        """
        query = normalize_title(text)
        if not query:
            return []
        hits = process.extract(query, self._title_choices, scorer=fuzz.token_set_ratio, limit=limit * 2)
        found: list[tuple[CoreEntry, float]] = []
        seen: set[str] = set()
        for title_norm, score, _ in hits:
            if score < floor:
                continue
            for entry in self._by_title[title_norm]:
                if entry.key in seen:
                    continue
                seen.add(entry.key)
                found.append((entry, float(score)))
        return found[:limit]

    def longest_title_within(self, text: str) -> CoreEntry | None:
        """The entry whose full title is quoted verbatim inside `text`, longest first.

        A source rarely writes a venue the way the table does — it writes
        'Proceedings. 26th International Conference on Software Engineering' — but the
        table's own title is often in there word for word, and an entry found that way is
        identified, not guessed. Longest wins because the short title is frequently a
        prefix of the long one: ICSE's title is the opening of SEFM's, and taking the
        first hit would file a B conference as an A*. A genuine tie answers None, since
        two entries with the same title text are not a lookup this can settle.
        """
        haystack = f" {normalize_title(text)} "
        if not haystack.strip():
            return None
        found: list[CoreEntry] = []
        for entry in self.entries:
            title = entry.title_norm
            if title and f" {title} " in haystack:
                found.append(entry)
        if not found:
            return None
        longest = max(len(entry.title_norm) for entry in found)
        top = [entry for entry in found if len(entry.title_norm) == longest]
        return top[0] if len({entry.key for entry in top}) == 1 else None

    def search(self, text: str) -> list[CoreEntry]:
        """Substring search over acronym and title, for `tracker taxonomy --search`."""
        needle = text.strip().lower()
        return [
            entry
            for entry in self.entries
            if needle in entry.acronym.lower() or needle in entry.title.lower()
        ]

    def counts_by_rank(self) -> dict[CoreRank, int]:
        counts: dict[CoreRank, int] = {}
        for entry in self.entries:
            counts[entry.rank] = counts.get(entry.rank, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: RANK_ORDER[item[0]]))


# --------------------------------------------------------------------------------------
# Readers
# --------------------------------------------------------------------------------------


def _read_json(path: Path) -> tuple[str, list[dict[str, Any]]]:
    document = read_json(path)
    if not isinstance(document, dict) or not isinstance(document.get("entries"), list):
        raise TaxonomyError(f"{path}: expected an object with an 'entries' list")
    version = str(document.get("version") or path.stem)
    edition = str(document.get("edition") or "")
    rows: list[dict[str, Any]] = []
    for row in document["entries"]:
        if not isinstance(row, dict):
            raise TaxonomyError(f"{path}: every entry must be an object, got {type(row).__name__}")
        rows.append({**row, "edition": row.get("edition") or edition})
    return version, rows


def _read_core_csv(path: Path) -> tuple[str, list[dict[str, Any]]]:
    """Read a CORE portal export.

    The portal exports without a header and in a fixed column order (id, title, acronym,
    source, rank, ...). Some tooling adds a header instead, so both are accepted rather
    than making the user reshape the file the tool asked them to download.
    """
    text = path.read_text(encoding="utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise TaxonomyError(f"{path} is empty")

    header = [cell.strip().lower() for cell in rows[0]]
    if "rank" in header:
        index = {name: position for position, name in enumerate(header)}
        needed = ("title", "acronym", "rank")
        missing = [name for name in needed if name not in index]
        if missing:
            raise TaxonomyError(f"{path}: header is missing {missing}")
        body = rows[1:]

        def pick(row: list[str], name: str) -> str:
            position = index.get(name, -1)
            return row[position].strip() if 0 <= position < len(row) else ""

    else:
        body = rows
        positions = {"title": 1, "acronym": 2, "source": 3, "rank": 4}

        def pick(row: list[str], name: str) -> str:
            position = positions.get(name, -1)
            return row[position].strip() if 0 <= position < len(row) else ""

    parsed = [
        {
            "title": pick(row, "title"),
            "acronym": pick(row, "acronym"),
            "rank": pick(row, "rank"),
            "edition": pick(row, "source") or "CORE",
        }
        for row in body
        if any(cell.strip() for cell in row)
    ]
    editions = {row["edition"] for row in parsed if row["edition"]}
    version = f"{path.stem}:{sorted(editions)[0]}" if len(editions) == 1 else path.stem
    return version, parsed


def _build_entries(rows: list[dict[str, Any]], source: Path) -> list[CoreEntry]:
    entries: list[CoreEntry] = []
    used: set[str] = set()
    for position, row in enumerate(rows, start=1):
        acronym = str(row.get("acronym") or "").strip()
        title = str(row.get("title") or "").strip()
        raw_rank = str(row.get("rank") or "").strip()
        edition = str(row.get("edition") or "CORE").strip()
        if not raw_rank or not (acronym or title):
            continue  # the portal export carries rows for venues it no longer ranks
        canonical = _canonical_rank(raw_rank)
        if canonical is None:
            continue  # states a status, not a tier: see NOT_A_TIER
        try:
            rank = CoreRank(canonical)
        except ValueError as exc:
            raise TaxonomyError(f"{source} row {position}: {raw_rank!r} is not a CORE rank") from exc
        if rank not in CORE_TIERS:
            raise TaxonomyError(
                f"{source} row {position}: {rank!r} describes our lookup, not a venue; "
                f"a table may only state {sorted(str(tier) for tier in CORE_TIERS)}"
            )
        acronym = acronym or title
        key = f"{edition}:{acronym}"
        if key in used:
            # Acronyms collide across communities (ICC, CC, SP). Keep both rows and give
            # the second a key of its own rather than dropping a venue on the floor.
            key = f"{key}:{slugify(title, 40) or position}"
        used.add(key)
        entries.append(
            CoreEntry(
                key=key,
                acronym=acronym,
                title=title or acronym,
                rank=rank,
                edition=edition,
                aliases=[str(alias) for alias in row.get("aliases", []) if str(alias).strip()],
            )
        )
    return entries


def _canonical_rank(raw: str) -> str | None:
    """Map one export spelling onto the vocabulary, or None if it states no tier.

    The real CORE2023 export is messier than the portal's own documentation: the national
    and regional tiers carry the country (`National: USA`, `National:China`,
    `Regional - Baltic`, and a dozen spellings and capitalizations of each), and a handful
    of rows state a status rather than a rank. The country is CORE's sub-label on a tier
    this vocabulary already has, so it is folded into that tier; a status is not a rank at
    all, so the row is dropped. Anything else still raises — a spelling nobody anticipated
    is a table to look at, not a row to silently reinterpret.
    """
    text = " ".join(raw.split())
    lowered = text.lower()
    if lowered in NOT_A_TIER:
        return None
    # `National: USA`, `National(Spain)`, `National/Regional`, `National Russia`,
    # `Regional - Baltic`, `Regional:Scandinavia`.
    stem = re.split(r"[:/(\-\s]", lowered, maxsplit=1)[0].strip()
    if stem in {"national", "regional"} and lowered not in {"national", "regional"}:
        return "National" if stem == "national" else "Regional"
    if lowered.startswith("unranked"):
        return "Unranked"
    aliases = {
        "a*": "A*",
        "astar": "A*",
        "a star": "A*",
        "a": "A",
        "b": "B",
        "c": "C",
        "australasian b": "Australasian B",
        "australasian c": "Australasian C",
        "australasian": "Australasian B",
        "national": "National",
        "regional": "Regional",
        "unranked": "Unranked",
        "not ranked": "Unranked",
    }
    return aliases.get(lowered, text)
