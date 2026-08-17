---
name: people-tracker-add
description: Add a researcher to the people_tracker watchlist, or import a curated list. Use when the user names someone to start tracking, gives an ORCID/OpenAlex/DBLP profile link, or points at a YAML list of people. Covers the disambiguation conversation — two researchers with the same name is the normal case.
allowed-tools:
  - Bash
  - Read
---

# Adding people

Read `people-tracker` first for the rules that hold everywhere.

## One person, from a name

Never add from a name alone. Search, present, let the user choose.

```bash
tracker tool search_people --args '{"name":"Wei Zhang","affiliation":"KIT","fields":["reinforcement learning"]}'
```

Returns **candidate identities**, each assembled from one or more sources, with the
evidence that separates them: affiliations, recent titles, frequent coauthors. Show the
user what actually distinguishes them — not just names and ids — and let them pick:

> Two people publish as Wei Zhang here:
> 1. **Wei Zhang** — KIT, Institute for Anthropomatics · RL for manipulation, 3 papers with R. Lioutikov · openalex `A5012345678`
> 2. **Wei Zhang** — Tsinghua · photonics, no shared coauthors · openalex `A5087654321`
>
> Which one?

Then commit exactly that identity:

```bash
tracker tool add_researcher --args '{"source":"openalex","author_id":"A5012345678",
  "groups":["robotics-lab"],"affiliation":"Karlsruhe Institute of Technology"}' --yes
```

The remaining source ids are filled in around that seed automatically. `--yes` only after
the user picked.

**Only pass a source and id that came from a tool result or from the user.** You cannot
add a person the sources did not return.

## One person, from a link

A profile link resolves directly — no search, no ambiguity to settle:

```bash
tracker tool add_researcher --args '{"source":"orcid","author_id":"0000-0002-9322-3515"}' --yes
```

Still confirm with the user first: it writes.

## A curated list

A list someone maintains is already disambiguated, so the identity conversation is skipped
entirely:

```bash
tracker tool import_list --args '{"location":"people/robotics-lab.yml",
  "format":"simple","group":"robotics-lab"}' --yes
```

For the KiKIT bibliography's `poeple.yml`, use `"format":"kikit"` and
`"only_flag":"kikit"` to select one of the list's own boolean groups. An import can take minutes — it hits every
source per person. Say so before you start it, and prefer `--only`/`--group` over the
whole file when the user only wants one cohort.

Re-running an import is safe: someone already tracked has their ids refreshed rather than
a second record created. An entry whose lookup fails is reported and skipped; the rest
still imports.

## After adding

The new record has no publications until a pull runs — `add_researcher` fetches
identities, not papers. Offer `people-tracker-pull`, and suggest a bounded window
(`"since":"2024-01-01"`) for the first one, which keeps it to minutes rather than an
afternoon.

## What goes wrong

- **Nothing distinguishes the candidates.** Say so and ask for a discriminator — an
  affiliation, a recent paper, a coauthor. Do not pick the first one because it ranked
  first.
- **The user names someone already tracked.** `list_researchers` first when in doubt;
  adding again is not an error but it is not what they meant either.
- **A KITopen person id.** It has no profile endpoint, so nothing can look it up and
  `add_researcher` will not find it. State it afterwards with `people-tracker-maintain`.
