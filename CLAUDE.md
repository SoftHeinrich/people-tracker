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
pytest                          # 396 tests, no network, no model calls, ~6s
pytest tests/test_verify_gate.py -q
tracker tools --schemas         # the agent-facing surface, as declared
tracker audit --tools           # what was actually called, append-only
tracker taxonomy                # the CORE vocabulary and the table in force
tracker serve                   # the public read-only portal; needs '.[web]'
npm --prefix web run build      # the SPA it serves, into web/dist
```

There is no linter or formatter configured. Match the file you are editing.

## The shape

```
src/tracker/
  sources/    one adapter per source; base.py defines the contract, http.py the client
  pull/       pipeline.py wires the stages; dedupe, merge, flags, verify, gate
  classify/   the CORE ranking workflow: taxonomy.py is the table, gate.py the whitelist
  resolve/    candidates.py builds identities from evidence, flow.py is `tracker add`
  chat/       tools.py declares and dispatches, guards.py checks, agent.py loops
  workflow/   engine.py runs stages over one payload with snapshots and resume
  api/        the public read-only HTTP surface; schema.py is what may leave the machine
  llm.py      one interface, two provider adapters, nothing above knows which answered
  maintenance.py  retention: what a nightly pull is allowed to forget
web/          the SPA the portal serves; `npm run build` writes web/dist
deploy/       systemd, nginx and crontab templates; docs/DEPLOY.md is the runbook
skills/       the Claude Code skill family (.claude/skills/ symlinks into it)
```

## Invariants

These are the properties the design is built on. Breaking one is not a refactor; if a task
seems to require it, say so rather than working around it.

**One dispatcher, for every model-driven call.** Every tool call — from `tracker chat`,
from `tracker tool`, from a test — goes through `chat.tools.execute`. It validates
arguments, grounds identifiers, fingerprints the store either side, bounds the result and
appends to `data/tool_audit.jsonl`. Do not add a second path that reaches a handler
directly, and do not let a new model-driven driver skip it.

`api/` is the deliberate exception, and the wording above is what narrows to allow it.
The dispatcher exists to constrain a *model*: invented arguments, hallucinated ids,
unbounded results, an audit trail of what a model did. A typed HTTP handler has none of
those failure modes — FastAPI rejects a malformed query before a handler runs — it needs
`coverage`, which is not a tool on purpose, and routing page views through the audit log
would drown the record of what the agent did. So it reads `report`, `coverage` and the
stores directly. What holds instead: it has no write path at all, and no handler may
return a field `api/schema.py` does not name.

**What the portal hides, it hides at the store read.** `api/app.py` `HIDDEN_WORK_TYPES`
(theses) is applied in `_Stores.papers()`, not per handler: eight handlers return papers
and one that forgot would publish what the others hide. Widen that set rather than adding
a filter to a route.

**The public surface cannot write.** `api/` answers GET and nothing else: no POST, PUT
or DELETE route exists, and `tests/test_api.py` asserts both that and that a read leaves
the store byte-identical. A correction from a reader arrives as mail and is made in the
CLI, where the confirmation lives. Do not add a write endpoint "just for quarantine
review" — the point of the portal is that the audience cannot damage the store.

**The projection is the contract.** `api/schema.py` is written by hand rather than
derived from `models.Paper`, because the stored record carries the verification verdict,
the flags that provoked it and the model that signed it — statements a language model
made about a named person's paper. Deriving the response would publish every future
internal field by default. Adding a field to the public surface is an edit to that file
and to the test that asserts the omission. `RankOut` is the same rule applied to a
classification: the tier, the entry key, the edition and the table version are published
because they are what make a rank checkable; `checked_by` and `reasoning` are not, because
those are a model speaking.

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

**A rank comes from the table, never from a model.** `classify/taxonomy.py` is the only
thing that says what rank a venue holds, and the table it reads is local data —
`data/core_ranks.json`, tracked, edited in place. Do not move it back into the package or
fetch it at run time; a classification names the table version and digest that produced it,
which is only worth anything if that file is one a human can open. The venue matcher may answer with an index into
the candidate list the rules built, or -1; it is not shown a rank and its answer schema
has no field for one. `classify/gate.py` then re-derives: it looks the named entry up
again and refuses an assignment whose rank is not the rank the table states, which is the
same function `tracker ranks --recheck` runs over the stored file. A classification is
worth having only because it can be checked afterwards — do not add a path that writes one
without an entry key, a table version and a digest.

**Classifying a paper does not rewrite it.** Assignments live in
`data/classifications.jsonl`, joined by `paper_id`. `pull/gate.py` remains the only writer
of `papers.jsonl`; a CORE rank is a record *about* a paper, not a field of one.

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

`tracker coverage`, `runs`, `audit`, `verify-identity`, `sources`, `classify`, `ranks`,
`taxonomy` are commands only. Note what "only" means now: `coverage` and the rank
distribution `ranks` prints are also on the public web surface, which is not a
contradiction — the rule keeps sidelines out of the *agent's* reach, and a reader looking
at a table is not an agent that can act on it. `classify` writes and spends model calls, which is what
`MUTATING` exists for — it stays a command anyway, because ranking venues is a reporting
sideline rather than one of the two jobs the agent is for.
Reporting sidelines stay outside the agent surface — a surface the agent cannot reach is
one it cannot get wrong. Resist requests to "just add it as a tool" without a reason that
overrides this.

## Data

`data/` is the store. Only `data/researchers.json` and `data/core_ranks.json` are tracked; `papers.jsonl`, the runs,
the caches and the quarantine are ignored and rebuildable by a pull, as
`classifications.jsonl` is by a `tracker classify`. Writes are atomic
(temp file plus rename) under a lock file — use `store.write_json` / `append_jsonl` rather
than opening a path yourself. Never run a real `tracker pull` to check a change; it takes
minutes and hits seven live APIs. Use the fakes.

`maintenance.prune` is what keeps a server's disk from filling: run records age out after
`TRACKER_RUN_RETENTION_DAYS`, cache entries after `TRACKER_CACHE_TTL_DAYS`, and the newest
few runs survive their own age so `--resume` keeps working. It runs at the end of a
committed pull and it is deliberately *not* a stage — a stage that deleted the snapshots
a resume reads from would make a resumed run differ from an uninterrupted one. The verdict
cache is exempt: re-fetching an HTTP response costs a request, re-deciding a verdict costs
a model call on a paper already judged.
