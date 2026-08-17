# people_tracker — working notes for Claude Code

Tracks what a watchlist of researchers publishes across seven bibliographic sources and
merges it into one structured record per paper. `README.md` is the user-facing account and
is kept accurate — read it before changing behaviour it describes, and update it when you
change that behaviour.

**Using the tool** (answering a question about the store, pulling, adding someone) is not
this file's subject: load the `people-tracker` skill for that. This file is for changing
the code.

## Commands

```bash
pip install -e '.[dev]'
pytest                          # 292 tests, no network, no model calls, ~4s
pytest tests/test_verify_gate.py -q
tracker tools --schemas         # the agent-facing surface, as declared
tracker audit --tools           # what was actually called, append-only
```

There is no linter or formatter configured. Match the file you are editing.

## The shape

```
src/tracker/
  sources/    one adapter per source; base.py defines the contract, http.py the client
  pull/       pipeline.py wires the stages; dedupe, merge, flags, verify, gate
  resolve/    candidates.py builds identities from evidence, flow.py is `tracker add`
  chat/       tools.py declares and dispatches, guards.py checks, agent.py loops
  workflow/   engine.py runs stages over one payload with snapshots and resume
  llm.py      one interface, two provider adapters, nothing above knows which answered
skills/       the Claude Code skill family (.claude/skills/ symlinks into it)
```

## Invariants

These are the properties the design is built on. Breaking one is not a refactor; if a task
seems to require it, say so rather than working around it.

**One dispatcher.** Every tool call — from `tracker chat`, from `tracker tool`, from a
test — goes through `chat.tools.execute`. It validates arguments, grounds identifiers,
fingerprints the store either side, bounds the result and appends to
`data/tool_audit.jsonl`. Do not add a second path that reaches a handler directly, and do
not let a new driver skip it.

**A write needs a human.** `chat.tools.MUTATING` names the tools that write or spend
minutes on the network; `execute` refuses them unless the `confirm` callback says yes. In
`tracker tool` that means `--yes`, and a pipe cannot answer the prompt — an agent running
unattended must not be able to approve its own write. `.claude/settings.json` allowlists
only the read tools for the same reason; do not add `Bash(tracker tool:*)`.

**The gate is a whitelist.** `pull/gate.py` commits a record only if its verification
status is in `COMMITTABLE`. Anything unverified — skipped stage, errored batch, no model
key — falls through to quarantine. Nothing else in the codebase writes `papers.jsonl`.

**The model cannot invent bibliography.** The verifier may correct only
`CORRECTABLE_FIELDS` (`pull/verify.py`), never title, DOI, author names or abstract, and
never a field Crossref supplied for a DOI. The ranker may only point at candidate clusters
by index. Both are enforced in code; do not move an enforcement into a prompt.

**Failure means quarantine, never commit.** A malformed verdict, an unanswered paper, an
unreachable provider: all hold the record. Note the deliberate exception in
`Verifier._apply` — a correction refused *by policy* (it lost to Crossref) keeps the paper
and flags a `source_conflict`, because the model confirmed authorship and only argued
about a field it may not set. A *malformed* correction still quarantines. Conflating the
two quarantined 59 good papers on the first real run.

**Stages are deterministic functions of (payload, context).** `--resume` replays a run
from its snapshot; a stage that reads the clock or the network outside its own fetch step
makes a resumed run differ from an uninterrupted one.

## Conventions

Comments and docstrings here explain **why**, and are load-bearing — several encode a
decision that cost a real debugging session (the preprint/published merge tier ignoring
the year window, the `/v1/responses` endpoint choice, the two kinds of refused
correction). Match that register: state the reason, not the mechanics. Do not strip them,
and do not pad new code with restatements of what it does.

Prose in this repo — README, skills, docstrings — avoids marketing register. Say what
something does and what it refuses to do.

New behaviour needs a test that fails without it. The suite touches no network and no
provider: sources are faked in `tests/conftest.py`, the model is stubbed at the
provider-neutral `llm.LLMClient` protocol, and the same stub serves the chat loop, the
verifier and the ranker. Tests that hit either are not acceptable.

Adding a tool means: declare it in `chat/tools.py` `TOOLS`, add its handler, add it to
`MUTATING` if it writes or is slow, cover it in `tests/test_chat.py`, and mention it in
the relevant `skills/people-tracker-*/SKILL.md`. A tool the skills do not describe will
not be used well.

## Not tools, on purpose

`tracker coverage`, `runs`, `audit`, `verify-identity`, `sources` are commands only.
Reporting sidelines stay outside the agent surface — a surface the agent cannot reach is
one it cannot get wrong. Resist requests to "just add it as a tool" without a reason that
overrides this.

## Data

`data/` is the store. Only `data/researchers.json` is tracked; `papers.jsonl`, the runs,
the caches and the quarantine are ignored and rebuildable by a pull. Writes are atomic
(temp file plus rename) under a lock file — use `store.write_json` / `append_jsonl` rather
than opening a path yourself. Never run a real `tracker pull` to check a change; it takes
minutes and hits seven live APIs. Use the fakes.
