"""Forgetting, on purpose.

A pull writes a stage record and a payload snapshot per run, and caches every HTTP
response it saw. Both are worth keeping for a while — the snapshot is what makes
`--resume` exact, the cache is what makes a re-run cheap — and neither is worth keeping
forever: on the store this was built against, `runs/` reached 610 MB and `cache/` 181 MB
from a handful of pulls. A box that pulls nightly fills its disk, and a full disk breaks
the atomic write the whole store depends on.

So the pull forgets as its last act, and `tracker prune` does the same on demand. This
is not a stage: stages are deterministic functions of (payload, context) that a resume
replays, and deleting the snapshots a resume reads from inside one would be a fine way
to make a resumed run differ from an uninterrupted one.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .config import Settings

#: Kept whatever their age, so `--resume` still works after a long gap between pulls.
KEEP_RECENT_RUNS = 5


@dataclass(slots=True)
class PruneResult:
    run_files: int = 0
    run_bytes: int = 0
    cache_files: int = 0
    cache_bytes: int = 0
    dry_run: bool = False

    @property
    def total_bytes(self) -> int:
        return self.run_bytes + self.cache_bytes

    def describe(self) -> str:
        verb = "would free" if self.dry_run else "freed"
        return (
            f"{verb} {self.total_bytes / 1_048_576:.1f} MB: "
            f"{self.run_files} run file(s), {self.cache_files} cache file(s)"
        )


def _age_days(path: Path, now: float) -> float:
    return (now - path.stat().st_mtime) / 86_400


def prune(settings: Settings, *, dry_run: bool = False) -> PruneResult:
    """Drop run records and cache entries that have aged out."""
    result = PruneResult(dry_run=dry_run)
    now = time.time()

    runs_dir = settings.runs_dir
    if runs_dir.is_dir() and settings.run_retention_days > 0:
        # A run is a `<id>.json` plus its `<id>.payload.json`; group by run id so a
        # snapshot never outlives the record that names it, or the other way round.
        by_run: dict[str, list[Path]] = {}
        for path in runs_dir.iterdir():
            if path.is_file():
                by_run.setdefault(path.name.split(".", 1)[0], []).append(path)
        newest_first = sorted(
            by_run.items(),
            key=lambda item: max(path.stat().st_mtime for path in item[1]),
            reverse=True,
        )
        for _run_id, paths in newest_first[KEEP_RECENT_RUNS:]:
            if min(_age_days(path, now) for path in paths) < settings.run_retention_days:
                continue
            for path in paths:
                result.run_files += 1
                result.run_bytes += path.stat().st_size
                if not dry_run:
                    path.unlink(missing_ok=True)

    cache_dir = settings.cache_dir
    if cache_dir.is_dir() and settings.cache_ttl_days > 0:
        for path in cache_dir.iterdir():
            # The verdict cache is not an HTTP response: dropping it means paying a
            # model call again for papers already judged, so it ages out with the store
            # rather than with the fetches.
            if not path.is_file() or path == settings.verdict_cache_path:
                continue
            if _age_days(path, now) < settings.cache_ttl_days:
                continue
            result.cache_files += 1
            result.cache_bytes += path.stat().st_size
            if not dry_run:
                path.unlink(missing_ok=True)

    return result
