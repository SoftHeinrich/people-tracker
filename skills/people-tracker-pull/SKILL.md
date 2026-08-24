---
name: people-tracker-pull
description: Fetch new publications for the people_tracker watchlist and adjudicate what the verification gate held back. Use when the user asks to pull, refresh, update the publications, check for new papers, or review the quarantine queue.
allowed-tools:
  - Bash
  - Read
---

# Pulling, and the quarantine queue

Read `people-tracker` first for the rules that hold everywhere.

## What a pull is

```
fetch → normalize → enrich → attribute → dedupe+merge → flag → verify → gate → diff → commit
```

Per researcher × per source, from that pair's stored cursor minus a 90-day overlap.
Records are merged across sources into one paper with per-field provenance, eight
deterministic rules flag what looks wrong, and **only the flagged records** go to a model.
The gate is a whitelist: anything not explicitly verified lands in quarantine rather than
in the store.

Two consequences to set expectations with:

- **It takes minutes and hits real APIs.** Prefer one researcher or one group over
  everyone. Offer `"dry_run":true` when the user is exploring — every stage runs, nothing
  is written.
- **Quarantine is normal, not failure.** It is the queue of records the rules could not
  settle. A pull that quarantines nothing on a large window is more suspicious than one
  that quarantines a handful.

## Running it

It writes and it is slow, so the user agrees first, to a specific scope:

```bash
tracker tool pull --args '{"group":"kastel"}' --yes
tracker tool pull --args '{"researcher_ids":["anne-koziolek-kit"],"since":"2025-01-01"}' --yes
tracker tool pull --args '{"group":"kastel","dry_run":true}' --yes
tracker tool pull --args '{"researcher_ids":["andre-platzer-kit"],"sources":["openalex","dblp"]}' --yes
```

`since` overrides the stored cursor — use it for a deliberate deep pass
(`"since":"2015-01-01"`), not for routine runs. Papers already stored are recognised and
updated, not duplicated.

Report what came back concretely: how many papers are new, how many were updated, how many
were held, and which sources failed. A source that failed is recorded and skipped; the
others still ran, so a partial result is a real result — say which part is missing.

## Reviewing what was held

```bash
tracker tool list_quarantine --args '{"limit":20}'
```

Each record carries the flags that fired and the reason it was held. Present them with
what a human needs to judge — title, year, venue, the tracked researcher, the reason —
and let the user decide, one at a time:

```bash
tracker tool resolve_quarantine --args '{"paper_id":"<id>","action":"accept"}' --yes
tracker tool resolve_quarantine --args '{"paper_id":"<id>","action":"discard"}' --yes
```

A paper id that is not actually in the queue is refused with the ids that are. Do not
batch-accept a queue you have not shown the user.

Common reasons, and what each means:

| reason | what it is |
|---|---|
| `verification unavailable` | no model key, or the provider was unreachable. The record was never judged — it is not suspect, just unchecked. |
| attribution | the verifier thinks this is a namesake, not the tracked researcher. |
| duplicate | it looks like a record already stored. |
| confidence below floor | judged, but not confidently enough to commit. |
| `source_conflict` | the model disputed a Crossref-authoritative field. The paper is usually fine; the field is the argument. |

## Checking a run afterwards

Commands, not tools — run them directly:

```bash
tracker runs                  # recent runs, with degraded/failed status
tracker audit --run <run_id>  # every stage and every verification verdict
tracker audit --tools         # every tool call, yours included
```

Exit codes from a direct `tracker pull`: `0` clean, `1` something degraded or landed in
quarantine, `2` a stage failed outright. Worth knowing if the user is putting it in cron:

```cron
0 7 * * * cd /path/to/people_tracker && tracker pull && tracker report --since 1d --format md > digest.md
```
