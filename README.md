# people_tracker

Tracks what a watchlist of researchers publishes, pulled from seven bibliographic
sources and merged into one structured record per paper.

Two things happen here:

1. **Adding a researcher.** You give a name or a profile link. The tool resolves it to
   canonical author ids across sources, shows you the evidence, and writes the result to
   `data/researchers.json` only once you confirm.
2. **Pulling publications.** For everyone on the watchlist, every source is queried, the
   records are normalized, deduplicated and merged into structured `Paper` records, and
   nothing reaches the store until it has been verified.

Drive it three ways, over one tool surface: as commands, as `tracker chat`, or as a
[skill family](#in-claude-code) for Claude Code and other coding agents.

## Install

```bash
git clone https://github.com/SoftHeinrich/people-tracker.git
cd people-tracker
pip install -e .

export TRACKER_CONTACT_EMAIL=you@example.org   # polite pool at OpenAlex and Crossref
export OAI_KEY=sk-...                          # optional; see "Without a model key"
```

`pip install -e '.[web]'` adds the read-only web portal (`tracker serve`); the CLI does
not need it.


The repository ships the watchlist it was built against — the eight research-group
leaders of KIT's KASTEL institute, in `data/researchers.json`, with the evidence each
identity was accepted on. Every id in it comes from a public profile. Start from it, or
`tracker remove` your way to an empty one and import your own list.

OpenAI drives the model work — `OPENAI_API_KEY` or `OAI_KEY`, whichever your shell
already exports. Claude is fully supported as an alternative:
`pip install -e '.[anthropic]'`, `export ANTHROPIC_API_KEY=sk-...`, and set
`TRACKER_LLM_PROVIDER=anthropic` if both keys are present.

## Use

The quickest way in is to talk to it:

```bash
export OAI_KEY=sk-...
tracker chat
```

```
you> who are we tracking at KIT, and what has Koziolek published this year?
  · list_researchers
  · brief
8 researchers, all in the group `kastel`. Anne Koziolek has 12 papers from 2026 ...

you> and how much of that was conference work?
  · brief
7 of the 12, ICSA ×3 ...

you> her KITopen id is p3037.105, and she is in the ESS group now
  · update_researcher
Set ids.kitopen and added her to `ess`. The next pull reaches KITopen for her.
```

The model is given the current state of the store and a set of tools over this same code.
It answers only from what those tools return, and asks before anything that writes or
spends minutes on the network. Its tools are the two jobs and nothing else — keeping the
list current, and reporting what was published. The reporting sidelines below (`coverage`,
`runs`, `audit`) are commands only: a surface the agent cannot reach is one it cannot get
wrong.

```bash
tracker ask "what is new this week for the kastel group?"   # one shot, for cron
tracker add "https://orcid.org/0000-0002-9322-3515"   # a profile link resolves directly
tracker add "Wei Zhang" --affiliation KIT --field "reinforcement learning"

# a whole curated list at once (the KiKIT bibliography's people file)
tracker import "https://github.com/wadoon/kikit-bibliography/blob/main/poeple.yml" \
  --only kikit --group kastel --affiliation "Karlsruhe Institute of Technology"

# any other group, from a plain list
tracker import people/robotics-lab.yml --format simple --group robotics-lab

tracker pull                       # everyone active
tracker pull --group robotics-lab  # or just one cohort
tracker pull -r jane-zhang-kit --since 2025-01-01 --source openalex
tracker pull --dry-run             # run every stage, write nothing
tracker pull --resume <run_id>     # continue an interrupted run

tracker list / show <id> / pause <id> / remove <id>
tracker brief <id> --year 2025     # one person, one period, or both
tracker update <id> --refresh-ids  # correct or refresh one record
tracker report --since 7d --format md
tracker coverage --group kastel                  # which sources have which paper
tracker coverage --group kastel --missing kitopen  # ... and what each one is missing
tracker classify --group kastel     # place each paper in the CORE ranking taxonomy
tracker ranks --group kastel        # the rank distribution, and the papers behind it
tracker taxonomy --search icse     # the vocabulary, and the table in force
tracker runs                       # recent workflow runs
tracker audit --run <run_id>       # every stage and every verification verdict
tracker quarantine --review        # adjudicate what the gate refused
tracker verify-identity <id>       # re-check a stored identity for drift
tracker sources                    # what is configured
tracker serve                      # the read-only web portal, for everyone else
tracker prune --dry-run            # what retention would drop from runs/ and cache/
```

## First run

```bash
export TRACKER_CONTACT_EMAIL=you@example.org
export OAI_KEY=sk-...

# 1. the watchlist
tracker import "https://github.com/wadoon/kikit-bibliography/blob/main/poeple.yml" \
  --only kikit --group kastel --affiliation "Karlsruhe Institute of Technology" --no-pull

# 2. a bounded first pull: two years is plenty for "what has been published lately",
#    and it keeps the first run to minutes rather than an afternoon
tracker pull --group kastel --since 2024-01-01

# 3. whatever the gate held back
tracker quarantine --review
```

Then the incremental pulls are cheap, because each `(researcher, source)` keeps its own
cursor: a nightly `tracker pull` asks only for what is new, minus a 90-day overlap. Go
deeper whenever you want with an explicit `--since 2015-01-01`; papers already stored are
recognised and updated rather than duplicated.

Two notes from doing this for real. `raw.githubusercontent.com` rate-limits by client
address and takes no key, so on a shared or cloud address the import falls back to
GitHub's contents API automatically. And KITopen is only queried for people whose record
carries a KITopen person id — the KiKIT list supplies those, and `tracker update <id>
--set-id kitopen=p1234.105` adds one by hand for anybody else.

## How the stored ids were verified

Author ids are the one thing in this store that cannot be checked by looking at it: an id
that belongs to a namesake produces a plausible, wrong publication list forever. So every
id in `data/researchers.json` was verified the same way, against the one id the curated
list supplies for everyone — the DBLP pid:

1. take every DOI DBLP states for that pid (50–680 per person here);
2. take every DOI the candidate profile holds at the other source;
3. keep the id only when it shares at least five of them.

That test is worth stating because the obvious alternatives fail. Name search returns
homonyms. Affiliation matching passes every colleague. And both Semantic Scholar and
OpenAlex routinely hold *several* entities for one person: André Platzer has a 255-work
OpenAlex profile and a 1-work stub, and the stub is the one carrying his ORCID, so
resolving him through ORCID alone lands on a record with none of his papers in it.

What the test refuses to fill stays empty, because an id covering a fraction of someone's
work reads as coverage while silently missing the rest:

| record | gap | why |
|---|---|---|
| Ina Schaefer | semantic_scholar | S2 has no canonical entity for her — across 12 of her own papers, its best id covers 3–6 |

`tracker show <id>` prints the gaps as `missing ids:`, and `tracker update <id> --set-id
orcid=…` fills one in when a human knows better than the evidence does.

## Two ways to drive it

The tool surface — fifteen typed functions over the store and the workflow — has two
drivers, and neither is privileged. `tracker chat` is our own agent loop, for a plain
shell and for cron. `tracker tool` is the same surface as a command, for a coding agent
that already has a loop of its own.

```bash
tracker tools                         # what exists; w = writes or spends minutes
tracker tools --schemas               # the JSON schemas, for an agent to read
tracker tool brief --args '{"researcher_id":"anne-koziolek-kit","year":2025}'
tracker tool update_researcher --args '{"researcher_id":"anne-koziolek-kit",
  "set_ids":{"kitopen":"p3037.105"}}' --yes
```

Both go through one dispatcher, so the argument checks, the identifier grounding, the
read-only fingerprint, the row bound and `data/tool_audit.jsonl` apply identically
whichever loop is asking. There is no second path, and adding a driver did not add one.

What differs is where the human sits. Our loop asks in the terminal. A host agent has its
own user, so a mutating tool is **refused outright unless `--yes` is passed**, and the
refusal says to put the call to the user and come back — an agent running unattended
cannot approve its own write.

A third surface, for a different audience, is the read-only web portal below: it drives
nothing, writes nothing, and exists so the rest of a group can read what the watchlist
found without a terminal or an account.

`skills/people-tracker*/SKILL.md` is the guidance that goes with the second driver: a
router plus one skill per job (add, pull, report, maintain), holding what our system
prompt would otherwise have to carry — which window `brief` uses, what a quarantine
reason means, why a refusal is information rather than an obstacle. Point Claude Code or
Codex at that directory and the tool is a skill family; it needs no model key of its own,
because the only model in the loop is the host's.

Stdout from `tracker tool` is the JSON result and nothing else; progress goes to stderr.
Exit codes: `0` ran, `1` refused or cancelled or errored, `2` the request was malformed.

### In Claude Code

`.claude/skills/` already points at `skills/`, so opening this repo is the whole install:

```bash
pip install -e .            # `tracker` on PATH is what the skills call
claude                      # in this directory
```

Ask in English — *what has Koziolek published this year?*, *add this ORCID*, *review the
quarantine* — and the router skill loads, picks the sub-skill, and calls `tracker tool`.
For the same skills outside this repo, `ln -s "$PWD/skills/"* ~/.claude/skills/`.

`.claude/settings.json` allowlists the read tools, so questions run without a permission
prompt each time. **The seven mutating tools are deliberately not allowlisted**: a write
needs `--yes`, and `--yes` needs a permission prompt, so approving a write stays an act by
the person at the keyboard. Two independent gates, and the audit log records what happened
either way. Adding `Bash(tracker tool:*)` to that allowlist would collapse both — don't.

## The chat front end

`tracker chat` is an agent loop over the same functions the commands call — there is no
second implementation and no privileged path into the store. What makes it useful rather
than a natural-language wrapper is what it is told and what it is denied:

**It starts informed.** The system prompt carries a live snapshot: how many people are
tracked and who, which groups exist, when each was last pulled, how much is sitting in
quarantine, whether verification is even configured. So the first answer is already
specific, and the model can tell when a question needs fresh data instead.

**It cannot answer from memory.** Every paper, person, id and count it reports has to come
from a tool result. There is no way for it to reach the store except through the tools,
and each tool returns a bounded number of rows so one question cannot eat the context.

**Disambiguation happens in the conversation.** For a name, the model calls
`search_people`, which returns distinct candidate identities with their affiliations,
recent titles and coauthors. It presents them and the user picks; `add_researcher` then
commits exactly one identity by id. It can only add a person the sources actually
returned.

**A question about one person or one period is one call.** `brief` returns the papers in
the window *and* the breakdowns a follow-up would need — per year, work type, venue,
source, collection, coauthor — so "and how many of those were conference papers?" costs
no further round trip. See below.

**Writes are asked for.** The tools that change the store or spend minutes on the network
are declared as such, and the agent asks before each one, showing the arguments. `--yes`
skips the asking for scripted use.

| tool | what it does |
|---|---|
| `list_researchers`, `show_researcher` | the watchlist, and one person in detail |
| `search_papers`, `recent_papers` | the store, by text, researcher, group, year, source |
| `brief` | one researcher, one period, or both: papers plus the breakdowns |
| `list_quarantine`, `resolve_quarantine` | the held queue, and accepting or discarding from it |
| `search_people` | candidate identities for a name, from the live sources |
| `add_researcher`, `import_list` | add one person, or a whole curated list |
| `update_researcher` | refresh or correct one record: ids, groups, affiliation, name |
| `pull` | fetch new publications (supports `dry_run`) |
| `set_status`, `remove_researcher` | pause, resume, remove |

### What the agent cannot do

The model is the one component here whose behaviour is not determined by the code, so
every tool call — from the chat, from `tracker ask`, from a test — goes through one
dispatcher, and that dispatcher checks it coming and going. There is no second path.

Before a handler runs:

- **arguments must match the declaration.** An invented argument is refused and named,
  rather than silently ignored. `"2025"` where an integer belongs is coerced; `"last
  spring"` is refused.
- **identifiers must exist.** A researcher id, group, source or quarantined paper id that
  names nothing is refused *with the valid set attached*. This is the check that stops a
  plausible-looking hallucination — `jane-zhang` for `jane-zhang-kit`, a group called
  `all` — from reaching code that would act on it.
- **an unrunnable write is refused before you are asked to approve it**, so no
  confirmation prompt ever describes a call that could not have run.

After it returns:

- **a read tool that wrote is caught.** The store is fingerprinted either side of every
  call; a tool outside the mutating set that changed anything comes back with an
  `integrity_violation`, which the model is instructed to report verbatim rather than
  present as a normal answer.
- **ids in the answer must be real.** An identifier in a result that the store held
  neither before nor after the call cannot have come from the store, and is flagged.
- **results stay bounded**, so no single call can spend the context window.

Then the call is appended to `data/tool_audit.jsonl` — read or write, refused or not:

```
$ tracker audit --tools
2026-08-17T14:12:48+00:00  ---  list_researchers   ok
2026-08-17T14:13:34+00:00  ---  show_researcher    refused   no researcher 'jane-zhang-tud'
2026-08-17T14:15:02+00:00  wc*  update_researcher  ok
flags: w=write tool, c=confirmed, *=store changed
```

That file is what the agent *did*, which is checkable against what it *said*.

The remaining half is conversational, and lives in the prompt: ask rather than guess. A
name that could be two tracked people, an unstated window, a bare "update her record" —
the model is told to present what it found and ask, and specifically not to repair a
refused id by trying a near-miss. Asked here about a researcher who is not tracked, it
answers that she is not on the watchlist and offers to search; asked to summarise three
NeurIPS papers that do not exist, it says it cannot verify them and offers a pull.

The standing part of that prompt is kept to those rules — what a tool description cannot
say for itself. Explaining how a pull works, which window `brief` uses, what a quarantine
reason means: that is guidance for a driver, it belongs to whoever is driving, and for a
host agent it lives in `skills/` instead. Keeping it in one place means not maintaining
the same prose twice, and not paying for it on every turn.

What none of this can promise is that the prose around a correct tool result is itself
correct: the guards constrain which calls happen and which data comes back, not how a
sentence is phrased. That is what the audit log and the `pull` verification gate are for.

### Cron

```cron
0 7 * * * cd /path/to/people_tracker && tracker pull && tracker report --since 1d --format md > digest.md
```

`pull` exits `0` on a clean run, `1` when something degraded or landed in quarantine, and
`2` when a stage failed outright — so breakage shows up in the cron mail rather than
looking like a quiet morning.

## Importing a curated list

`tracker import` treats the list as already disambiguated — someone has decided who is on
it — so it skips the identity conversation entirely. Each entry is seeded from the most
authoritative id it carries (ORCID, then OpenAlex, then DBLP) and the remaining source
ids are filled in around that seed. Ids the list states are kept even when nothing can be
seeded from them — a KITopen person id has no profile endpoint, but it is exactly what the
pull needs. Anything that names a system this tool does not pull from lands in
`external_ids`, so a record can still be traced back to the list it came from.

Everyone imported can be tagged with `--group`, and the list's own boolean flags become
groups too (`kikit: True` → group `kikit`). `tracker pull --group` and
`tracker coverage --group` then work per cohort, so a second group is just another
import.

Adding someone who is already tracked refreshes their ids instead of creating a second
record, so re-running the import after the source list changes is safe. An entry whose
lookup fails is reported and skipped; the rest of the list still imports.

Two formats: `simple` for any group

```yaml
- name: Jane Zhang
  orcid: 0000-0002-1825-0097
  dblp: 56/953
  affiliation: Karlsruhe Institute of Technology
  groups: [robotics-lab]
```

and `kikit`, the `poeple.yml` of
[wadoon/kikit-bibliography](https://github.com/wadoon/kikit-bibliography), which lists KIT
professors with a DBLP pid and a KIT publication-database id, tagged `kikit:` and `ess:`
for group membership. `--only kikit` selects one of those groups.

## One researcher, one period

Two questions come up constantly once a watchlist exists, and both are narrower than a
digest: *what did this person publish in that stretch of time*, and *this record is wrong
or out of date, fix it*. You ask for them:

```
you> what did Koziolek put out in 2025, and how much of it was conference work?
  · brief
12 papers in 2025, 7 of them conference papers (ICSA ×3, ...). 5 of the 12 first
showed up here during the year; her last pull was 2026-08-11.

you> her KITopen id is p3037.105, and move her to the ESS group
  · update_researcher
Set ids.kitopen: - -> p3037.105, groups: + ess, - kastel. The next pull reaches
KITopen for her, which it could not before.
```

The agent is given the contract, not you: `brief` says its window is publication date and
that it returns the breakdowns with the papers, so the follow-up question costs no second
call; `update_researcher` says it never overwrites an id and never fetches publications.
Both are also commands, for cron and for scripts:

```
$ tracker brief anne-koziolek-kit --year 2025
anne-koziolek-kit  (Anne Koziolek)
  window: 2025-01-01 to 2025-12-31
  papers: 12 of 44 tracked, 5 first seen in the window
  years: 2025 (12)
  types: conference-paper (7), journal-article (4), preprint (1)
  venues: ICSA (3), JSS (2), ...
  sources: openalex (12), crossref (11), dblp (9), kitopen (6)
  coauthors: Ralf Reussner (5), ...
```

A window is on **publication date**, which is the different question from a digest: the
digest is what *showed up here* last week, a brief is what *came out* in 2025 — including
records this tool only learned about years later. A paper with a year and no day (a DBLP
entry, an ORCID work summary) counts when its year overlaps the window rather than being
silently dropped, a cohort can be briefed instead of a person, and a paper two tracked
people share is counted once.

An empty window and a stale record look identical in a table, so a brief always carries
when each researcher was last pulled — and the agent is told to offer a pull instead of
reporting silence. Nothing published in 2025 is a fact; nothing published in 2025 *and
never pulled* is a to-do.

Updating changes the record itself and nothing else — no publications are fetched, that
is `pull`. Ids, groups, affiliation, research fields, display name, paused or active, and
the ids nothing can look up: a KITopen person id has no profile endpoint, so stating it is
the only way to have one.

A refresh fills in ids the record does not have and never overwrites one it does. When a
source now reports a *different* id for that person, that is not a stale field — it is a
question about which human this record refers to — so it comes back as a conflict, which
the agent is told to put to the user rather than resolve. Every change is reported as a
concrete `field: old -> new` line and appended to the record's own evidence trail, so the
answer to "why does she have a KITopen id now" stays in the file.

```bash
# the same two skills, for cron and scripts
tracker brief --group kastel --since 2023 --until 2025
tracker update jane-zhang-kit --refresh-ids
tracker update jane-zhang-kit --set-id kitopen=p3037.105 --add-group ess
```

## Coverage: who has which paper

A command, not a tool: this is a reporting sideline rather than one of the two jobs, so
the agent cannot reach it. `tracker coverage` pivots the provenance the store already
keeps — `sources[]` per paper, `collections[]` for curated subsets — into the view a group
needs when it has to report its output:

```
researcher                   papers  arxiv  crossref  dblp  kitopen  kitopen:kikit
anne-koziolek-kit            44      14     25        29    27       11
bernhard-beckert-kit         17      1      13        10    10       2
```

`--missing kitopen` then lists the actual papers a source does not have. A paper four
global indexes know and the institutional repository does not is a filing gap, and it is
invisible from any single source. `--format csv` exports one row per paper.

Only sources that could plausibly hold the paper are reported: a group with no KITopen
ids is not told that KITopen is "missing" everything.

## The public portal

The two drivers above are for the person who maintains the watchlist. The portal is for
everyone else in the group — the people who need to know what was published and will
never open a terminal.

```bash
pip install -e '.[web]'
npm --prefix web install && npm --prefix web run build
tracker serve                      # http://127.0.0.1:8000
```

Four views: a person (their brief for a window, the papers, and when the record was last
pulled), a search across the whole store with CSV and BibTeX export, the coverage
table per cohort with the list of papers a given source is missing, and the CORE rank
distribution per researcher, where every number opens the papers behind it. `deploy/` has the
systemd unit, the nginx configuration and the crontab; `docs/DEPLOY.md` is the runbook,
including the order that matters — build, then restart, never the other way round.

**It reads and nothing else.** There is no POST, PUT or DELETE route in `tracker/api/`.
A correction from a reader is a mail to the maintainer, who makes it in the CLI where the
confirmation prompt lives — so the invariant that a write needs a human survives the
audience growing by an order of magnitude, rather than being re-implemented in a browser
session. The test suite asserts both halves: every write verb is refused, and a read
leaves `papers.jsonl` and `researchers.json` byte-identical.

**It publishes bibliography and provenance, not verdicts.** `api/schema.py` is a
hand-written projection: title, authors, venue, ids, open access, citations, which sources
hold the record, which source won each merged field, the CORE rank of the venue with the
table entry it was read off, and — for a person — the evidence their identity was accepted
on and the ids the evidence could *not* confirm. What it never
returns is the verification block: whether a model was asked about a paper, what it
answered, how confident it was. That is operational detail for the maintainer's CLI, and
publishing it would turn a language model's judgement into a public statement about a
named person's work. Deriving the response from the stored `Paper` would have shipped it
by default, which is exactly why the projection is written out by hand and why a test
asserts the omission.

A CORE rank is published where a verdict is not, and the line is what the statement is
about. A verdict is a model's judgement about whether a named person wrote a paper; a rank
is a property of a *venue*, read out of `data/core_ranks.json`, which anyone can open. So
the tier, the entry key, the edition and the table version go out — they are what make the
rank checkable — and the two fields that would be a model speaking, `checked_by` and
`reasoning`, stay in the CLI with the verdicts. The papers CSV gains a `core_rank` column
on the same terms, empty for a paper no classify run has reached.

**It does not list dissertations.** A thesis is a qualification rather than the group's
published output, and one per person distorts every count it appears in — always single
author, always not-applicable to CORE. `api/app.py` drops them where the web surface reads
the store, so no handler can forget: they are absent from lists, briefs, coverage, the rank
distribution, the exports and the meta count, and a direct id lookup is a 404. The store
keeps them and the CLI still sees them.

**It asks not to be indexed.** `robots.txt` and `X-Robots-Tag: noindex` on every response.
Everything here comes from public sources, but a page per named researcher — including
where identity matching came up short — has no business being the top search result for
somebody's name. The About page states what is shown, where it comes from, and the address
to write to for a correction or to be removed. Removal is `tracker remove`, and it is
granted on request without a reason.

**No login, no mail, no third party.** The data is public, so there is nothing to
authenticate; the process holds no SMTP credentials, so it cannot be turned into a relay;
and no error reporter phones anywhere. It logs one line per request to the journal.

One number worth knowing before you point a crawler at it: the API re-reads the store on
every request, which is ~100 ms and ~34 MB at 1673 papers. That is a deliberate,
provisional choice for a reading group, and the nginx rate limit is what makes it safe to
expose. `docs/DEPLOY.md` records when to replace it — p95 over 500 ms, or the store past
10k papers — and with what.

## CORE ranks: classifying where the work appeared

"How much of this group's output is A* work" is a different question from "what did they
publish", and it is the one a reporting exercise actually asks. `tracker classify` is a
second workflow over the store that answers it, and it is built so that every answer can
be checked afterwards.

```bash
tracker classify --group kastel          # classify what is not classified yet
tracker ranks --group kastel             # A* 35, A 77, B 138, not-applicable 977, unknown 70
tracker ranks --explain doi:10.1145/1234.5678
tracker ranks --recheck                 # re-derive every stored rank from the table
tracker taxonomy --search architecture  # what the table holds
```

**The taxonomy is closed and total.** Eleven labels, and every paper gets exactly one.
Nine are CORE's own tiers — `A*`, `A`, `B`, `C`, `Australasian B`, `Australasian C`,
`National`, `Regional`, `Unranked`. Two are this tool's, because the alternative to naming
them is a silent gap: `not-applicable` for work CORE does not rank (a journal article, a
preprint, a thesis) and `unknown` for a conference paper whose venue the table does not
list. A table may only state the nine; `unknown` is a statement about our lookup, and code
refuses to load a table that claims it.

The national and regional tiers absorb the country the export names them with: the real
CORE2023 file writes `National: USA`, `National:China`, `National Russia`,
`National(Spain)` and `Regional - Baltic`, which are CORE's sub-labels on tiers this
vocabulary already has. What it will not do is turn a *status* into a rank — a row marked
`TBR`, `Journal Published` or `Multiconference` states what happened to a venue, not what
tier it holds, so the row is dropped and papers there come back `unknown`. A spelling
outside both sets still refuses to load, because a table that says something new is a file
to look at rather than a row to reinterpret.

**The table is local data.** It lives in the store, at `data/core_ranks.json`, next to the
papers it classifies — and it is tracked in git like the watchlist, because a rank you
disagree with should be an edit you can see and commit rather than a fork of the tool.
Nothing is fetched at classification time and nothing hides inside the installed package.

```bash
tracker taxonomy                        # which table answered, and where it is
$EDITOR data/core_ranks.json            # correct a rank, add a venue, add an alias
tracker ranks --recheck                 # which stored classifications that edit moved
tracker classify --refresh              # re-derive them
```

`data/core_ranks.json` holds the full CORE2023 round as exported from the portal — 923
venues, after the 33 rows that state a status rather than a tier are dropped. It is a
snapshot, not the authority: re-export it when CORE publishes a new round, or edit it in
place when you disagree with a row.

```bash
tracker taxonomy --taxonomy ~/Downloads/CORE.csv --localize   # writes data/core_ranks.json
TRACKER_CORE_TABLE=~/CORE.csv tracker classify                # or just point at it
```

The portal export is read as it downloads, with or without a header row. The table in
force is the first of: `TRACKER_CORE_TABLE`, this store's `data/core_ranks.json`, the copy
this repository ships — and `tracker taxonomy` says which one answered.

**Rules decide, the model only points.** The workflow is
`select → match → resolve → gate → commit`. `match` is deterministic: an acronym or a
full title the table holds needs no model at all, and neither does a paper that is not a
conference paper.

Two further rules read the rest of the record rather than the venue string, because the
venue string is often the worst-written field a source has. `Proceedings DCC'99 Data
Compression Conference (Cat. No. PR00096)` defeats every string rule, but the record's own
DBLP key, `conf/dcc/WagnerHHHS99`, names the venue outright — DBLP curates that segment per
venue, so it survives the reformatting and the ordinals. And a long proceedings title very
often quotes the table's own title word for word, which identifies the entry rather than
resembling it; the *longest* quoted title wins, because ICSE's title is the opening of
SEFM's and taking the first hit would file a B conference as an A*.

Both have a failure mode worth stating. DBLP files a co-located event under its host's
key: a decade of VANET workshops sit under `conf/mobicom/` and SEAMS papers under
`conf/icse/`, so a key alone would promote a workshop to its host's rank. A venue string
that calls itself a workshop, matched to an entry whose own title does not, is refused —
and matched against the *entry's* words, because CORE ranks workshops too and WETICE is one
in the table's own title. Where both rules fire and disagree, neither decides: that
disagreement is exactly the paper a human or a model should look at. Only what is left — a venue string that resembles several entries, or
none exactly — reaches the model, and the question it is asked is *which of these
candidates is this venue*, answered with an index. It is never shown a rank and its answer
schema has no field for one, so a rank can only ever be read off the table entry the index
points at. An index outside the list, a chosen entry the venue string does not support (an
off-by-one in a batch looks exactly like that), confidence below the floor, an unanswered
paper, no model key at all: each holds the paper rather than committing a guess.

**The gate re-derives before it writes.** As in a pull, the gate is a whitelist — only
statuses it trusts are committed, and everything else goes to
`data/classify_quarantine.jsonl`. Beyond that it looks the named entry up again and checks
that the rank on the assignment is the rank the table states. Nothing is trusted to have
stayed true between the stage that set it and the stage that writes it.

**An assignment can be checked months later.** Each one records the entry key, the string
that matched it, the method, the model that signed it if one did, and the version and
digest of the table in force at the time:

```
$ tracker ranks --explain doi:10.1145/3597503.3639099
  venue:    46th International Conference on Software Engineering  (ICSE)
  rank:     A*
  status:   rule_ok by exact_acronym
  entry:    CORE2023:ICSE  International Conference on Software Engineering
  table:    core2023-local-1 (5ca4c89a)
  recheck:  holds against core2023-local-1
```

`tracker ranks --recheck` asks that question of the whole file at once, which is what
makes replacing the table safe: a venue CORE promoted since the last run comes back as
drift with the paper named, not as a number that quietly changed. `tracker classify
--refresh` then re-runs them.

Classification never touches `papers.jsonl`. An assignment is a separate record about a
paper, in `data/classifications.jsonl`, joined back by `paper_id` — the pull gate stays
the only writer of the bibliographic store.

## How a pull works

`fetch → normalize → enrich → attribute → dedupe+merge → flag → verify → gate → diff → commit`

Each stage writes its result and a payload snapshot to `data/runs/<run_id>.*`, which is
what makes `--resume` exact rather than approximate: the resumed run carries the same
records the interrupted one had, instead of re-fetching and seeing different upstream
state.

- **fetch** — per researcher × per source, from the stored cursor minus a 90-day overlap
  (sources index late; overlapping and deduplicating is cheaper than missing a paper). A
  failing source is recorded and skipped; the others still run.
- **enrich** — every DOI seen this run is looked up in Crossref, the publisher's own
  record of venue, pages and type.
- **attribute** — is the tracked researcher really an author? An OpenAlex author id, an
  ORCID or a DBLP pid counts as an id match. arXiv is a name query, so its hits are
  name-only and treated as weaker.
- **dedupe + merge** — DOI → arXiv id → exact title+year+first author → preprint/published
  version pair → fuzzy title. The first four decide; the fuzzy tier only flags. The
  version tier ignores the year window on purpose: two to four years between an arXiv
  posting and the journal article is ordinary, and counting both double-counts the work.
  It fires only when exactly one side is a preprint, so a conference paper and its
  extended journal version — two publications by convention — stay apart. A preprint that
  folds into a published record contributes its abstract and its ids, never its year or
  venue. Merging follows a per-field source precedence and records which source won each
  field in `field_provenance`.
- **flag** — eight deterministic rules (`pull/flags.py`). No flags means no model call.
- **verify** — the flagged records go to the model in batches; see below.
- **gate** — the single choke point. A record is committed only if its verification
  status is one the gate trusts; anything else goes to `data/quarantine.jsonl`.

## Where the model is used, and where it is not

The model never produces a paper. It is asked two questions:

- *which of these people do you mean?* during `tracker add` — and it may only choose
  among candidates that were built from hard evidence, by index, which is checked.
- *is this flagged record right?* during `tracker pull` — accept, reject, correct or
  uncertain, per paper.

The verification agent may only correct `work_type`, `venue.type`, `venue.short_name`,
`year`, `is_retracted`, and drop a named author. Titles, DOIs, author names and abstracts
are immutable, and a field Crossref supplied for a DOI cannot be touched at all. Verdicts
are cached by (paper, content, flags), so re-running costs nothing.

A correction the model asks for can fail two ways, and they do not mean the same thing.
If it loses to a Crossref-authoritative field, that is the policy working: we keep the
Crossref value, flag the dispute as a `source_conflict` for a human, and keep the paper —
the model confirmed the authorship and only argued about a field it is not allowed to set.
If the correction is malformed — a work type that is not in the taxonomy, a year out of
range — we do not know what record the model was looking at, and the paper is quarantined.
Treating the first case like the second quarantined 59 confirmed publications on the first
real run, most of them the model correctly objecting that AAAI and SODA proceedings are
conference papers rather than the journal articles and book chapters Crossref calls them.

### Which model

Both askings, and the chat, go through one interface (`llm.py`): a system prompt, a
transcript, a set of tools, and back either prose or tool calls. The provider differences
— block lists against message fields, tool schemas nested or not, `max_tokens` against
`max_completion_tokens` — live in two adapters and nowhere else, which is why the
verifier, the ranker and the chat loop share a single code path and a single test stub.

OpenAI drives (`OPENAI_API_KEY`, or `OAI_KEY`), on `gpt-5.6-terra` at the `flex`
processing tier — cheaper and slower, which is the right trade for batched verification
and for a chat already waiting on six bibliographic APIs. Anthropic answers just as well
behind `TRACKER_LLM_PROVIDER=anthropic`. Each verdict records which model signed it
(`openai/gpt-5.6-terra`), so a store built across a provider or model switch stays
auditable.

The OpenAI adapter talks to `/v1/responses`, not `/v1/chat/completions`. That is not a
preference: the reasoning models reject function tools on the older endpoint unless
reasoning is disabled outright — and every model call this tool makes is a tool call, in
a job (is this record right? which of these people is meant?) where reasoning is the
point.

### Without a model key

Everything works except the verification of flagged records: those go to quarantine
instead of the store, `pull` exits non-zero, and `tracker quarantine --review` lets you
adjudicate them by hand. Unflagged records — the large majority — commit as usual.

## Data

```
data/
  researchers.json     the watchlist, with the evidence each identity was accepted on
  papers.jsonl         one merged, structured record per paper
  quarantine.jsonl     records the gate refused, kept in full for review
  core_ranks.json      the CORE table this store classifies against — tracked, editable
  classifications.jsonl  one CORE rank per paper, with the table entry it came from
  classify_quarantine.jsonl  classifications the classify gate refused
  tool_audit.jsonl     every tool call the agent made, append-only
  state.json           per (researcher, source) fetch cursor and last outcome
  runs/<id>.json       what each stage did; <id>.payload.json is the resume snapshot
  cache/               HTTP response cache and the verdict cache
```

Every stored paper has a title, a year, at least one author, at least one `sources[]`
entry saying where it came from, and a non-null `verification.status`.

Writes are atomic (temp file plus rename) and guarded by a lock file, so an interrupted
or concurrent run cannot leave a half-written store.

Two of those directories grow without bound on a machine that pulls nightly — `runs/`
reached 610 MB and `cache/` 181 MB here from a handful of pulls — so a committed pull
prunes as its last act: run records and their snapshots after
`TRACKER_RUN_RETENTION_DAYS`, cached HTTP responses after `TRACKER_CACHE_TTL_DAYS`, with
the newest few runs kept whatever their age so `--resume` still works. `tracker prune`
does the same by hand, `--dry-run` first. The verdict cache is exempt: refetching an HTTP
response costs a request, re-deciding a verdict costs a model call on a paper already
judged.

`scripts/backup.sh` archives the part of the store that a pull cannot rebuild —
`researchers.json` above all, because hand-verified identities and the evidence behind them
have no upstream to fetch them from again — and deliberately excludes `cache/` and `runs/`.
It is ~2.5 MB compressed for this store, against ~800 MB for the whole directory.

## Sources

| source | used for | notes |
|---|---|---|
| OpenAlex | primary discovery, topics, open access | real author entities, no key needed |
| Crossref | venue, volume, pages, publisher, retractions | queried by DOI, not by author |
| Semantic Scholar | abstracts, citation counts, cross-links | ~1 request/second without `S2_API_KEY` |
| arXiv | preprints | name query only, so its matches are treated as weaker |
| DBLP | computer science venues and acronyms | pids already separate homonyms |
| ORCID | authoritative identity, self-claimed works | work summaries carry no coauthors |
| KITopen | institutional repository: theses, reports, DOI-less work, topic tagging | only used for researchers that have a KITopen person id |

Google Scholar is deliberately absent: no API, and scraping it gets blocked.

KITopen answers `format=csl_json`, and `sources/kitopen.py` keeps its CSL-JSON parsing
separate from its query building — another institutional repository that can export
CSL-JSON needs a subclass with its own query and collection definitions, not a second
parser. The endpoint and its parameters were learned from the
[KiKIT bibliography generator](https://github.com/wadoon/kikit-bibliography) (GPL-3.0);
the implementation here is our own.

## Layout

```
src/tracker/
  sources/    one adapter per bibliographic source, over a shared HTTP client and cache
  pull/       the workflow: fetch, dedupe+merge, flag, verify, gate
  classify/   the CORE taxonomy, the venue matcher, and its own gate
  resolve/    identity resolution, curated-list import, record updates
  chat/       the agent loop, its tool surface, and the guards around every call
  workflow/   the stage runner: snapshots, retries, resume
  api/        the public read-only web surface: routes, and the projection they return
  cli.py      the commands, and `tracker tool` for a host agent
  llm.py      one provider-neutral model interface, two adapters
  maintenance.py  retention: what a nightly pull is allowed to forget
web/          the browser app the portal serves (React + Vite); builds to web/dist
deploy/       systemd, nginx and crontab templates
docs/         DEPLOY.md, the runbook for running the portal
skills/       the Claude Code skill family; .claude/skills/ symlinks here
tests/        371 tests, no network and no model calls
```

## Tests

```bash
pytest
```

No network and no model calls: sources are faked and the model is stubbed at the
provider-neutral interface — one stub for the chat loop, the verifier and the ranker —
including the cases where it answers wrongly or not at all. Both provider adapters are
tested against faked SDK objects, so the request each one builds is pinned.

The web surface is tested the same way: `TestClient` runs the ASGI app in-process, so no
socket is opened. The tests that carry the most weight there are the negative ones — that
no verification verdict, flag or internal field reaches a response, that every write verb
is refused, and that a read leaves both store files byte-identical.

The browser app has `npm --prefix web run typecheck` and `npm --prefix web test`, the
latter covering the pure formatting logic. There is no browser in the suite.

## Configuration

| variable | default | meaning |
|---|---|---|
| `TRACKER_DATA_DIR` | `./data` | where the store lives |
| `TRACKER_CONTACT_EMAIL` | unset | contact address for the OpenAlex/Crossref polite pool |

The contact address is sent to every source in the `User-Agent` header on every
request — that is what the polite pool is — so use a role or list address rather than
a personal one, or leave it unset and accept the slower pool.

| `OPENAI_API_KEY` / `OAI_KEY` | unset | enables identity ranking and paper verification |
| `ANTHROPIC_API_KEY` | unset | the same, via Claude (`pip install -e '.[anthropic]'`) |
| `TRACKER_LLM_PROVIDER` | `auto` | `auto` prefers OpenAI; force with `openai` / `anthropic` |
| `TRACKER_MODEL` | per provider | `gpt-5.6-terra`, or `claude-sonnet-5` for Anthropic |
| `TRACKER_OPENAI_SERVICE_TIER` | `flex` | OpenAI processing tier; empty sends none |
| `S2_API_KEY` | unset | lifts the Semantic Scholar rate limit |
| `TRACKER_VERIFY_BATCH` | `20` | papers per verification call |
| `TRACKER_CORE_TABLE` | `data/core_ranks.json` | a CORE portal CSV (or our JSON) to classify against instead |
| `TRACKER_CLASSIFY_BATCH` | `20` | papers per venue-matching call |
| `TRACKER_CLASSIFY_FLOOR` | `0.7` | confidence below which a venue match is held |
| `TRACKER_VERIFY_FLOOR` | `0.7` | confidence below which a verdict quarantines |
| `TRACKER_CURSOR_OVERLAP_DAYS` | `90` | how far behind the watermark to re-fetch |
| `TRACKER_RUN_RETENTION_DAYS` | `30` | age at which run records and snapshots are pruned |
| `TRACKER_CACHE_TTL_DAYS` | `90` | age at which cached HTTP responses are pruned |
| `TRACKER_WEB_DIST` | `web/dist` | built frontend that `tracker serve` mounts at `/` |
