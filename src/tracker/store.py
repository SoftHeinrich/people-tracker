"""Persistence: atomic JSON / JSONL files with a cross-process lock.

The store is deliberately dumb — load into memory, mutate, rewrite atomically. It is
the single place that touches the data files, so swapping the backing format later
(SQLite, once the store outgrows a rewrite-per-pull) only touches this module.

Every write goes through `atomic_write_text`, so a process killed mid-write leaves the
previous file intact rather than a truncated one.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .models import SCHEMA_VERSION, Paper, Researcher, ResearcherBase, SourceName
from .textutil import normalize_title


class StoreError(RuntimeError):
    """Raised when a data file cannot be read or is structurally wrong."""


# --------------------------------------------------------------------------------------
# Low-level IO
# --------------------------------------------------------------------------------------


def atomic_write_text(path: Path, text: str) -> None:
    """Write `text` to `path` such that readers only ever see the old or new file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def dump_model(model: BaseModel) -> str:
    return model.model_dump_json(exclude_none=False)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StoreError(f"{path} is not valid JSON: {exc}") from exc


def read_jsonl(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield (line_number, object). Reports the offending line on bad JSON."""
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                yield line_number, json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise StoreError(f"{path}:{line_number} is not valid JSON: {exc}") from exc


def append_jsonl(path: Path, models: Iterable[BaseModel]) -> int:
    """Append records. Used only for quarantine, where ordering is append-only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("a", encoding="utf-8") as handle:
        for model in models:
            handle.write(dump_model(model) + "\n")
            count += 1
        handle.flush()
        os.fsync(handle.fileno())
    return count


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Advisory exclusive lock, so a cron pull and an interactive one cannot interleave."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("w", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# --------------------------------------------------------------------------------------
# Paper store
# --------------------------------------------------------------------------------------


class PaperStore:
    """In-memory view of `papers.jsonl` with the lookup indexes the dedupe stage needs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._papers: dict[str, Paper] = {}
        self._by_doi: dict[str, str] = {}
        self._by_arxiv: dict[str, str] = {}
        self._by_title_norm: dict[str, list[str]] = {}

    # -- loading -----------------------------------------------------------------

    @classmethod
    def load(cls, path: Path) -> PaperStore:
        store = cls(path)
        for line_number, payload in read_jsonl(path):
            try:
                paper = Paper.model_validate(payload)
            except Exception as exc:  # noqa: BLE001 - re-raised with location
                raise StoreError(f"{path}:{line_number} is not a valid Paper: {exc}") from exc
            store._index(paper)
        return store

    def _index(self, paper: Paper) -> None:
        self._papers[paper.paper_id] = paper
        if paper.ids.doi:
            self._by_doi[paper.ids.doi] = paper.paper_id
        if paper.ids.arxiv_id:
            self._by_arxiv[paper.ids.arxiv_id] = paper.paper_id
        bucket = self._by_title_norm.setdefault(paper.title_norm, [])
        if paper.paper_id not in bucket:
            bucket.append(paper.paper_id)

    def _deindex(self, paper: Paper) -> None:
        if paper.ids.doi:
            self._by_doi.pop(paper.ids.doi, None)
        if paper.ids.arxiv_id:
            self._by_arxiv.pop(paper.ids.arxiv_id, None)
        bucket = self._by_title_norm.get(paper.title_norm)
        if bucket and paper.paper_id in bucket:
            bucket.remove(paper.paper_id)
            if not bucket:
                del self._by_title_norm[paper.title_norm]

    # -- reads -------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._papers)

    def __contains__(self, paper_id: str) -> bool:
        return paper_id in self._papers

    def all(self) -> list[Paper]:
        return list(self._papers.values())

    def get(self, paper_id: str) -> Paper | None:
        return self._papers.get(paper_id)

    def by_doi(self, doi: str | None) -> Paper | None:
        if not doi:
            return None
        paper_id = self._by_doi.get(doi)
        return self._papers.get(paper_id) if paper_id else None

    def by_arxiv(self, arxiv_id: str | None) -> Paper | None:
        if not arxiv_id:
            return None
        paper_id = self._by_arxiv.get(arxiv_id)
        return self._papers.get(paper_id) if paper_id else None

    def by_title_norm(self, title_norm: str) -> list[Paper]:
        return [self._papers[pid] for pid in self._by_title_norm.get(title_norm, [])]

    def titles_norm(self) -> list[str]:
        """All normalized titles, the search space for the fuzzy dedupe tier."""
        return list(self._by_title_norm)

    def for_researcher(self, researcher_id: str) -> list[Paper]:
        return [paper for paper in self._papers.values() if researcher_id in paper.tracked_for]

    def corpus_signature(self, researcher_id: str) -> tuple[set[str], set[str]]:
        """(coauthor surnames, affiliation strings) for a researcher's accepted papers.

        The attribution and flag stages compare a candidate paper against this to decide
        whether a name-only match is plausible.
        """
        coauthors: set[str] = set()
        affiliations: set[str] = set()
        for paper in self.for_researcher(researcher_id):
            for author in paper.authors:
                if author.tracked_researcher_id == researcher_id:
                    affiliations.update(normalize_title(a) for a in author.raw_affiliations)
                else:
                    coauthors.add(author.surname)
        coauthors.discard("")
        affiliations.discard("")
        return coauthors, affiliations

    # -- writes ------------------------------------------------------------------

    def upsert(self, paper: Paper) -> None:
        existing = self._papers.get(paper.paper_id)
        if existing is not None:
            self._deindex(existing)
        self._index(paper)

    def remove(self, paper_id: str) -> Paper | None:
        paper = self._papers.pop(paper_id, None)
        if paper is not None:
            self._deindex(paper)
        return paper

    def save(self) -> None:
        """Atomic full rewrite, sorted by id so diffs between runs stay readable."""
        lines = [dump_model(self._papers[pid]) for pid in sorted(self._papers)]
        atomic_write_text(self.path, "\n".join(lines) + ("\n" if lines else ""))


# --------------------------------------------------------------------------------------
# Researcher store
# --------------------------------------------------------------------------------------


class ResearcherStore:
    """In-memory view of `researchers.json`."""

    def __init__(self, path: Path, base: ResearcherBase | None = None) -> None:
        self.path = path
        self._base = base or ResearcherBase()
        self._by_id = {r.researcher_id: r for r in self._base.researchers}

    @classmethod
    def load(cls, path: Path) -> ResearcherStore:
        payload = read_json(path)
        if payload is None:
            return cls(path)
        try:
            base = ResearcherBase.model_validate(payload)
        except Exception as exc:  # noqa: BLE001 - re-raised with location
            raise StoreError(f"{path} is not a valid researcher base: {exc}") from exc
        if base.version > SCHEMA_VERSION:
            raise StoreError(f"{path} was written by a newer version (schema {base.version}); upgrade the tool")
        return cls(path, base)

    def __len__(self) -> int:
        return len(self._by_id)

    def all(self) -> list[Researcher]:
        return list(self._by_id.values())

    def active(self) -> list[Researcher]:
        return [r for r in self._by_id.values() if r.status == "active"]

    def get(self, researcher_id: str) -> Researcher | None:
        return self._by_id.get(researcher_id)

    def find_by_shared_id(self, candidate: Researcher) -> Researcher | None:
        """Existing entry for the same human, matched on any shared source id."""
        for existing in self._by_id.values():
            if existing.shares_id_with(candidate):
                return existing
        return None

    def upsert(self, researcher: Researcher) -> None:
        self._by_id[researcher.researcher_id] = researcher

    def remove(self, researcher_id: str) -> Researcher | None:
        return self._by_id.pop(researcher_id, None)

    def save(self) -> None:
        base = ResearcherBase(
            version=SCHEMA_VERSION,
            researchers=[self._by_id[key] for key in sorted(self._by_id)],
        )
        atomic_write_text(self.path, base.model_dump_json(indent=2) + "\n")


# --------------------------------------------------------------------------------------
# Cursor / run state
# --------------------------------------------------------------------------------------


class StateStore:
    """`state.json`: per (researcher, source) fetch watermark and last-run outcome."""

    def __init__(self, path: Path, payload: dict[str, Any] | None = None) -> None:
        self.path = path
        self._data: dict[str, Any] = payload or {"version": SCHEMA_VERSION, "cursors": {}, "last_run_id": None}
        self._data.setdefault("cursors", {})

    @classmethod
    def load(cls, path: Path) -> StateStore:
        payload = read_json(path)
        if payload is not None and not isinstance(payload, dict):
            raise StoreError(f"{path} must contain a JSON object")
        return cls(path, payload)

    def watermark(self, researcher_id: str, source: SourceName) -> date | None:
        entry = self._data["cursors"].get(researcher_id, {}).get(str(source), {})
        raw = entry.get("watermark")
        return date.fromisoformat(raw) if raw else None

    def set_watermark(self, researcher_id: str, source: SourceName, value: date) -> None:
        per_researcher = self._data["cursors"].setdefault(researcher_id, {})
        entry = per_researcher.setdefault(str(source), {})
        entry["watermark"] = value.isoformat()

    def record_source_outcome(
        self,
        researcher_id: str,
        source: SourceName,
        *,
        run_id: str,
        fetched: int,
        error: str | None = None,
    ) -> None:
        per_researcher = self._data["cursors"].setdefault(researcher_id, {})
        entry = per_researcher.setdefault(str(source), {})
        entry.update({"last_run_id": run_id, "last_fetched": fetched, "last_error": error})

    def last_error(self, researcher_id: str, source: SourceName) -> str | None:
        return self._data["cursors"].get(researcher_id, {}).get(str(source), {}).get("last_error")

    def set_last_run_id(self, run_id: str) -> None:
        self._data["last_run_id"] = run_id

    def save(self) -> None:
        write_json(self.path, self._data)
