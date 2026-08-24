---
name: people-tracker-maintain
description: Correct a people_tracker record — refresh or state a source id, fix an affiliation, move someone between groups, pause or remove them. Use when a stored record is wrong, out of date, missing an id, or when a researcher should stop being pulled.
allowed-tools:
  - Bash
  - Read
---

# Maintaining a record

Read `people-tracker` first for the rules that hold everywhere.

`update_researcher` changes the record and nothing else. **It does not fetch
publications** — that is `people-tracker-pull`. Say so if the user expects new papers to
appear.

## Refreshing ids

```bash
tracker tool update_researcher --args '{"researcher_id":"jane-zhang-kit","refresh_ids":true}' --yes
```

Takes seconds, not minutes. It fills in ids the record is **missing** and never overwrites
one it holds.

When a source now reports a *different* id for that person, that comes back as a
**`conflict`**, not a change. That is not a stale field — it is a question about which
human this record refers to. Put it to the user; do not resolve it yourself:

> DBLP now reports pid `51/9999` for her, but the record holds `51/1757`. That usually
> means two people, or a merged profile. Which is right?

## Stating an id nothing can look up

A KITopen person id has no profile endpoint, so stating it is the only way to have one —
and until it is there, KITopen is never queried for that person:

```bash
tracker tool update_researcher --args '{"researcher_id":"anne-koziolek-kit",
  "set_ids":{"kitopen":"p3037.105"}}' --yes
```

Keys: `arxiv_author_query`, `dblp`, `kitopen`, `openalex`, `orcid`, `semantic_scholar`.
Only use a value the user gave you or a tool returned — never one you inferred from a URL
pattern. `external_ids` is for systems this tool does not pull from, kept so a record can
be traced back to the list it came from.

## Groups, affiliation, name

```bash
tracker tool update_researcher --args '{"researcher_id":"anne-koziolek-kit",
  "add_groups":["ess"],"remove_groups":["kastel"]}' --yes
tracker tool update_researcher --args '{"researcher_id":"simon-reiss",
  "affiliation":"Karlsruhe Institute of Technology","fields":["computer vision"]}' --yes
```

Groups are created by using them — `pull --group` and `coverage --group` then work per
cohort. `fields` **replaces** the list; `affiliation` is added as the current one;
`display_name` keeps the old name as a variant.

## Reporting a change

The result separates `changes` from `already_correct`. Report only what `changes` lists,
as concrete `field: old -> new` lines. What came back as `already_correct` was already
true — say that instead of claiming you changed it.

> Set `ids.kitopen`: `-` → `p3037.105`, groups: `+ess`, `-kastel`. The next pull reaches
> KITopen for her, which it could not before. Her ORCID was already what you gave me.

Every change is appended to the record's own evidence trail, so "why does she have a
KITopen id now" stays answerable in the file.

## Pausing and removing

```bash
tracker tool set_status --args '{"researcher_id":"jane-zhang-kit","paused":true}' --yes
tracker tool set_status --args '{"researcher_id":"jane-zhang-kit","paused":false}' --yes
tracker tool remove_researcher --args '{"researcher_id":"jane-zhang-kit","drop_papers":false}' --yes
```

Paused means pulls skip them; the record and the papers stay. Removal is the destructive
one — ask explicitly whether their papers should go too, and default to keeping them
(`"drop_papers":false`). A paper shared with another tracked researcher is kept regardless.

## Checking an identity

A command, not a tool — re-checks a stored identity against the sources for drift:

```bash
tracker verify-identity anne-koziolek-kit
tracker show anne-koziolek-kit          # prints `missing ids:` for the gaps
```

An empty id is often deliberate. Ids in this store were accepted only when the candidate
profile shared at least five DOIs with the researcher's DBLP record; where nothing
corroborated, the field was left empty rather than filled with a plausible guess. Before
you offer to "fix" a gap, check whether it is one of those — `tracker show` states it.
