---
name: people-tracker-report
description: Answer questions about what tracked researchers published — one person, one period, one cohort, what is new this week, which source is missing a paper. Use for any "what did X publish", "what is new", digest, or coverage question in people_tracker.
allowed-tools:
  - Bash
  - Read
  - Write
---

# Reporting

Read `people-tracker` first for the rules that hold everywhere.

## The two different windows

This is the distinction most questions turn on:

- **`brief`** — window on **publication date**. *What came out in 2025*, including records
  this tool only learned about later.
- **`recent_papers`** — window on **when we first saw the record**. *What showed up here
  last week*. This is the digest question.

Pick wrong and the answer is confidently about a different thing.

## One person, one period

`brief` answers the whole question in one call — the papers *plus* the breakdowns, so a
follow-up ("how many of those were conference papers?", "which venues?", "who with?")
costs no second call. Read the breakdowns you already have before calling anything again.

```bash
tracker tool brief --args '{"researcher_id":"anne-koziolek-kit","year":2025}'
tracker tool brief --args '{"group":"kastel","since":"2023","until":"2025"}'
tracker tool brief --args '{"researcher_id":"ralf-reussner-kit","since":"6m"}'
```

Comes back with: the papers in the window, counts per year / work type / venue / source /
collection / coauthor, how many were first seen during the window, and **when each
researcher was last pulled**.

A paper with a year but no day counts when its year overlaps the window rather than being
dropped. A paper two tracked people share is counted once.

## What is new

```bash
tracker tool recent_papers --args '{"since":"7d"}'
tracker tool recent_papers --args '{"since":"2w","group":"kastel"}'
```

Grouped by researcher. `since` takes `7d`, `2w`, `3m` or an ISO date.

## Searching the store

```bash
tracker tool search_papers --args '{"text":"reinforcement learning","year_from":2024}'
tracker tool search_papers --args '{"researcher_id":"jan-niehues-kit","work_type":"conference-paper"}'
tracker tool search_papers --args '{"group":"kastel","source":"kitopen","limit":50}'
```

Filters combine and all are optional. Results cap at 50 rows; a `truncated` key means
narrow the query.

## Before you report silence

An empty window and a stale record look identical in a table. `brief` tells you when each
researcher was last pulled — check it:

> Nothing in 2025 for her, but her last pull was 2024-11-03, so that window was never
> actually fetched. Want me to pull it?

Nothing published in 2025 is a fact. Nothing published in 2025 *and never pulled* is a
to-do. Do not report the second as if it were the first.

## Digests and coverage — commands, not tools

Deliberately outside the tool surface. Run them directly when the user wants them:

```bash
tracker report --since 7d --format md      # a digest, ready to send; --format json too
tracker brief anne-koziolek-kit --year 2025
tracker coverage --group kastel             # which source has which paper, per researcher
tracker coverage --group kastel --missing kitopen   # ... and the actual papers each lacks
tracker coverage --group kastel --format csv        # one row per paper
```

`coverage` is what a group needs when it has to report its own output: a paper four global
indexes know and the institutional repository does not is a filing gap, and it is
invisible from any single source. Only sources that could plausibly hold a paper are
reported — a group with no KITopen ids is not told KITopen is "missing" everything.

## CORE ranks — also commands, not tools

`tracker classify` places each stored paper in the CORE conference ranking taxonomy;
`tracker ranks` reports what it found. Classification is a separate workflow over the
store, so a rank question is answered from `data/classifications.jsonl`, never by asking
a model where a paper was published.

```bash
tracker ranks --group kastel                  # the distribution, then the papers
tracker ranks --group kastel --format csv     # one row per paper, with the table entry
tracker ranks --explain <paper_id>           # which entry the rank came from, and whether it still holds
tracker ranks --recheck                      # re-derive every stored rank from the table
tracker classify --group kastel               # classify what is not classified yet (writes; ask first)
tracker taxonomy --search architecture       # the vocabulary and the table in force
```

The table is `data/core_ranks.json` in the store — local, tracked, editable. A user who
says a rank is wrong is asking for an edit to that file, not for a different answer from
you; after the edit, `tracker ranks --recheck` names the papers it moved.

Four answers are possible and they mean different things. A CORE tier (`A*`, `A`, `B`,
`C`, ...) came from a table entry, named in the record. `not-applicable` means CORE does
not rank this kind of work — a journal article, a preprint, a thesis. `unknown` means the
venue was looked up and the table does not list it. `unclassified` means nobody has run
`tracker classify` over that paper yet. Do not report the last three as if they were a
low rank.

## Style

Tables and lists over prose. Include researcher ids when the user might want to act on a
row. Quote counts exactly as the tool returned them; do not re-add them yourself.
