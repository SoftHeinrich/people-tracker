"""Retention: what a nightly pull is allowed to forget.

The failure this guards against is not data loss, it is a full disk — and a full disk
breaks the atomic write (temp file plus rename) the whole store depends on, so it
corrupts rather than merely stops.
"""

from __future__ import annotations

import os
import time

from tracker.maintenance import KEEP_RECENT_RUNS, prune


def _aged(path, days: float) -> None:
    stamp = time.time() - days * 86_400
    os.utime(path, (stamp, stamp))


def _write_run(settings, run_id: str, *, days_old: float) -> list:
    paths = []
    for suffix in (".json", ".payload.json"):
        path = settings.runs_dir / f"{run_id}{suffix}"
        path.write_text("{}" * 100, encoding="utf-8")
        _aged(path, days_old)
        paths.append(path)
    return paths


def test_old_runs_go_and_recent_ones_stay(settings):
    for index in range(KEEP_RECENT_RUNS + 3):
        _write_run(settings, f"run{index:02d}", days_old=200 - index)

    result = prune(settings)

    remaining = sorted({path.name.split(".", 1)[0] for path in settings.runs_dir.iterdir()})
    assert len(remaining) == KEEP_RECENT_RUNS
    assert result.run_files == 3 * 2  # a record and a snapshot each


def test_the_newest_runs_survive_their_own_age(settings):
    """`--resume` has to keep working after a long gap between pulls, so age alone is
    never enough to delete the most recent runs."""
    for index in range(KEEP_RECENT_RUNS):
        _write_run(settings, f"run{index:02d}", days_old=900)

    prune(settings)

    assert len({path.name.split(".", 1)[0] for path in settings.runs_dir.iterdir()}) == KEEP_RECENT_RUNS


def test_a_run_record_never_outlives_its_snapshot(settings):
    """They are deleted as a pair: a record naming a snapshot that is gone would make
    `--resume <id>` fail in a way that looks like corruption rather than expiry."""
    for index in range(KEEP_RECENT_RUNS + 1):
        _write_run(settings, f"run{index:02d}", days_old=400 - index)

    prune(settings)

    ids = [path.name.split(".", 1)[0] for path in settings.runs_dir.iterdir()]
    assert all(ids.count(run_id) == 2 for run_id in set(ids))


def test_stale_cache_entries_go_but_the_verdict_cache_stays(settings):
    """Re-fetching an HTTP response costs a request; re-deciding a verdict costs a model
    call on a paper that was already judged."""
    stale = settings.cache_dir / "openalex-abc.json"
    stale.write_text("{}", encoding="utf-8")
    _aged(stale, 200)

    fresh = settings.cache_dir / "crossref-def.json"
    fresh.write_text("{}", encoding="utf-8")

    verdicts = settings.verdict_cache_path
    verdicts.write_text("{}", encoding="utf-8")
    _aged(verdicts, 900)

    result = prune(settings)

    assert not stale.exists()
    assert fresh.exists()
    assert verdicts.exists()
    assert result.cache_files == 1


def test_dry_run_deletes_nothing_but_reports_the_size(settings):
    paths = _write_run(settings, "old-run", days_old=500)
    for index in range(KEEP_RECENT_RUNS):
        _write_run(settings, f"keep{index}", days_old=1)

    result = prune(settings, dry_run=True)

    assert all(path.exists() for path in paths)
    assert result.run_files == 2
    assert result.run_bytes > 0
    assert "would free" in result.describe()


def test_retention_can_be_switched_off(settings, monkeypatch):
    monkeypatch.setenv("TRACKER_RUN_RETENTION_DAYS", "0")
    monkeypatch.setenv("TRACKER_CACHE_TTL_DAYS", "0")
    from tracker.config import load_settings

    reloaded = load_settings()
    _write_run(reloaded, "ancient", days_old=5000)
    for index in range(KEEP_RECENT_RUNS + 2):
        _write_run(reloaded, f"run{index}", days_old=1000)

    assert prune(reloaded).run_files == 0
