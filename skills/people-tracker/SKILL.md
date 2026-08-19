---
name: people-tracker
description: Router for the people_tracker skill family. Use when the user asks about a tracked researcher's publications, wants someone added to or removed from the watchlist, wants a pull/digest/brief run, or wants to review what the verification gate held back. Points at the sub-skill for the job and states the rules that hold across all of them.
allowed-tools:
  - Bash
  - Read
---

# people_tracker

A watchlist of researchers, and one merged record per paper they publish, pulled from
seven bibliographic sources (OpenAlex, Crossref, Semantic Scholar, arXiv, DBLP, ORCID,
KITopen).

**Two jobs, and only these two:** keeping the watchlist and its publication list current,
and reporting what the tracked people have published. Anything else, say it is not what
this tool does.

## You are the loop

There is no model inside this tool when you drive it. You call its tools over the shell;
it checks, runs and logs each call. Everything you report must come from a tool result —
never state a paper, a person, an id or a count you have not read from one.

```bash
tracker tools                      # what exists; w = writes or spends minutes
tracker tools --schemas            # full JSON schemas — read before a first call
tracker tool <name> --args '{...}' # run one; stdout is JSON, stderr is progress
```

Exit codes: `0` ran, `1` refused/cancelled/errored, `2` your request was malformed.

## Which sub-skill

| the user wants | skill |
|---|---|
| someone added, or a curated list imported | `people-tracker-add` |
| new publications fetched, or quarantine reviewed | `people-tracker-pull` |
| what X published, a digest, a coverage table | `people-tracker-report` |
| an id, group, affiliation or status corrected | `people-tracker-maintain` |

## Rules that hold everywhere

**Writes need the user, not you.** A tool marked `w` is refused unless you pass `--yes`,
and `--yes` means *the user has agreed to this specific call*. Show them the tool name and
the arguments, get an answer, then re-run. Never pass `--yes` on your own judgement.

**A refusal is information, not an obstacle.** It names what was wrong and attaches the
valid set:

```json
{"refused": true, "error": "no researcher 'koziolek'",
 "known_researchers": ["anne-koziolek-kit", "..."]}
```

Use that list — show it to the user and ask. Never repair a refusal by guessing a
near-miss: if `jane-zhang-kit` was refused, do not try `jane-zhang`.

**`integrity_violation` in a result is not a normal answer.** It means a read tool changed
the store, or a result carried an id the store does not hold. Report it verbatim, and do
not present the rest of the result as reliable.

**Ask rather than guess.** A name that could be two tracked people, an unstated time
window, a bare "update her record" — present what you found and ask. One question costs a
second; a confident wrong answer costs a corrupted watchlist.

**Empty and stale are different facts.** Nothing published in 2025 is a fact. Nothing
published in 2025 *and never pulled* is a to-do. Every reporting tool tells you when that
researcher was last pulled — read it before you report silence.

**Results are bounded** at 50 rows per list. A `truncated` key means there is more; narrow
the query rather than paging blindly.

## What is not a tool

`tracker coverage`, `tracker runs`, `tracker audit`, `tracker verify-identity`,
`tracker sources`, `tracker classify`, `tracker ranks`, `tracker taxonomy` are commands
only, deliberately outside the tool surface. Run them
directly when a sub-skill says to. `tracker audit --tools` prints what was actually
called — yours included.

`tracker serve` is a third thing again: a read-only web portal over the same store, for
the people in a group who do not use a terminal. It answers the same questions
`people-tracker-report` does, in a browser, and it cannot write. If someone asks where
their colleagues can see this, that is the answer; if someone asks you to change
something *through* it, it has no write path — make the change with the tools here.
