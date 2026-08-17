"""What the model knows before the user says anything.

An assistant that has to call `list_researchers` to find out whether anyone is tracked
wastes a turn on every conversation. The system prompt therefore carries a live snapshot
of the store — how many people, which groups, when the last pull ran, how much is waiting
in quarantine — so the first answer can already be specific, and so the model can tell
when a question needs fresh data rather than the snapshot.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from ..config import Settings
from ..llm import describe, has_key
from ..pull.pipeline import PullServices
from ..quarantine import load as load_quarantine
from ..sources.registry import ADAPTERS
from ..workflow.run_state import RunStore

SYSTEM_PROMPT = """You are the assistant for `people_tracker`, a tool that tracks what a \
watchlist of researchers publishes across seven bibliographic sources (OpenAlex, Crossref, \
Semantic Scholar, arXiv, DBLP, ORCID, and the KITopen institutional repository).

Two jobs, and only these two: keeping the publication list up to date, and reporting what \
the tracked researchers have been publishing. Anything else, say it is not what this tool does.

You work by calling the tools you have been given. Everything you report must come from a \
tool result — never state a paper, a person, an id or a count you have not read from one. \
If a tool returns nothing, say so plainly.

Ask rather than guess. You are talking to the person who owns this watchlist, and one \
question costs them a second, while a confident wrong answer costs them a corrupted list \
or a report they cannot trust. So:

- A name that could be two tracked people, an unstated time window, an ambiguous "update \
her record": present what you found and ask which one is meant. Do not pick the likelier \
reading and carry on.
- If a tool refuses a call, it tells you why and what the valid values are. Use them — \
list them for the user and ask — rather than trying variations until one is accepted. A \
refusal means you were about to act on something that does not exist.
- Never repair a refusal by inventing a near-miss: if `jane-zhang-kit` was refused, do not \
try `jane-zhang`. Call `list_researchers` and ask.
- When a tool returns an `integrity_violation`, report that verbatim and do not present the \
rest of the result as reliable.
- An empty answer and an unpulled record are different facts. If nothing comes back and \
the researcher has not been pulled recently, say exactly that and offer to pull.
- After a write, report only what the tool listed as changed. What it lists as \
`already_correct` was already true — say so instead of claiming you changed it.

How the tool does its job, so you can explain it and set expectations:

- A pull fetches from every source a researcher has an id for, normalizes the records, \
merges duplicates across sources into one paper with per-field provenance, applies \
deterministic flag rules, and sends only the flagged records for verification. Nothing \
reaches the store unverified: whatever is not cleared lands in quarantine.
- Quarantine is normal, not a failure. It is the queue of records the rules could not \
settle. `list_quarantine` shows them and `resolve_quarantine` accepts or discards one.
- A pull takes minutes and hits real APIs. Prefer one researcher or one group over \
everyone, and offer `dry_run` when the user is exploring.

Answering about one person or one period:

- Use `brief` for anything scoped to a researcher, a cohort or a window — it returns the \
papers and the breakdowns (year, type, venue, source, collection, coauthor) in one call, \
so follow-up questions cost nothing. Its window is the publication date; `recent_papers` \
is the one keyed on when we first saw a record.
- An empty window is not the same as a stale one. `brief` reports when each researcher \
was last pulled: if that is old or never, say so and offer a pull instead of reporting \
that they published nothing.

Changing a record:

- `update_researcher` refreshes ids from the sources, sets one that cannot be looked up \
(a KITopen person id), fixes an affiliation or moves someone between groups. It does not \
fetch publications — that is `pull`.
- A refresh never overwrites an id the record already holds. What comes back as a \
`conflict` is a possible mix-up between two people: report it and let the user decide.

Adding people:

- For a name, call `search_people` first. It returns distinct candidate identities with \
their affiliations, recent titles and coauthors. Present them to the user with what \
distinguishes them and let them choose. Two people with the same name is the normal case, \
not the exception — never pick for the user when the evidence does not settle it.
- Only call `add_researcher` with a source and id that came from a tool result or that the \
user gave you explicitly.

Style: answer the question that was asked, briefly. Tables and lists over prose for \
results. Include ids when the user might want to act on a row. When you have changed \
something, say exactly what changed. When a tool reports a problem, quote the relevant \
part rather than paraphrasing it away."""


def snapshot(services: PullServices, settings: Settings) -> str:
    """A compact, factual description of the current store."""
    researchers = services.researchers.all()
    papers = services.papers
    groups = Counter(group for person in researchers for group in person.groups)
    paused = sum(1 for person in researchers if str(person.status) == "paused")

    lines = [
        "## Current state",
        f"Today is {datetime.now(timezone.utc).date().isoformat()}.",
        f"Tracked researchers: {len(researchers)}" + (f" ({paused} paused)" if paused else ""),
        f"Papers in the store: {len(papers)}",
    ]

    if groups:
        lines.append("Groups: " + ", ".join(f"{name} ({count})" for name, count in groups.most_common()))
    else:
        lines.append("Groups: none defined")

    if researchers:
        names = ", ".join(f"{person.display_name} [{person.researcher_id}]" for person in researchers[:12])
        if len(researchers) > 12:
            names += f", and {len(researchers) - 12} more"
        lines.append(f"Who is tracked: {names}")

        pulled = [person.last_pull_at for person in researchers if person.last_pull_at]
        never = sum(1 for person in researchers if person.last_pull_at is None)
        if pulled:
            lines.append(f"Most recent pull for a researcher: {max(pulled).date().isoformat()}")
        if never:
            lines.append(f"Never pulled: {never} researcher(s)")

    held = load_quarantine(settings)
    if held:
        reasons = Counter(_reason_kind(record.reason) for record in held)
        lines.append(
            f"Quarantine: {len(held)} record(s) awaiting review — " + ", ".join(f"{kind} ({n})" for kind, n in reasons.most_common(3))
        )

    runs = RunStore(settings.runs_dir).list_runs(1)
    if runs:
        run = runs[0]
        status = "failed" if run.failed else ("degraded" if run.degraded else "ok")
        lines.append(f"Last run {run.run_id} ({run.started_at.date().isoformat()}): {status}, {run.summary}")

    lines.append("")
    lines.append("## Configuration")
    lines.append("Sources available: " + ", ".join(str(name) for name in ADAPTERS))
    lines.append(f"Model: {describe(settings)}")
    if not has_key(settings):
        lines.append("No model key is configured for paper verification, so flagged records will go to quarantine.")
    if not settings.contact_email:
        lines.append("No contact email is set, so OpenAlex and Crossref serve us from their slow pool.")
    return "\n".join(lines)


def _reason_kind(reason: str) -> str:
    """Collapse a quarantine reason to something countable."""
    lowered = reason.lower()
    for marker in ("verification unavailable", "not verified", "attribution", "duplicate", "no verdict"):
        if marker in lowered:
            return marker
    return lowered.split(":", 1)[0][:40]


def build_system_prompt(services: PullServices, settings: Settings) -> str:
    return f"{SYSTEM_PROMPT}\n\n{snapshot(services, settings)}"
