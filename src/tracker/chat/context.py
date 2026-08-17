"""What the model knows before the user says anything.

An assistant that has to call `list_researchers` to find out whether anyone is tracked
wastes a turn on every conversation. The system prompt therefore carries a live snapshot
of the store — how many people, which groups, when the last pull ran, how much is waiting
in quarantine — so the first answer can already be specific, and so the model can tell
when a question needs fresh data rather than the snapshot.

The standing part of the prompt is kept to the rules that change what the model *does*.
Explanations of how a pull works, when to prefer one tool over another, what a quarantine
reason means — that is guidance for a driver, and for a host agent it lives in
`skills/people-tracker*/SKILL.md` instead. Repeating it here would mean maintaining the
same prose twice and paying for it on every turn. What stays is what a tool description
cannot say for itself: answer only from tool results, ask rather than guess, and what to
do with a refusal or an integrity violation.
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
If a tool returns nothing, say so plainly. Each tool's description says what it is for and \
what its result means; follow it rather than a guess about what it probably does.

Ask rather than guess. You are talking to the person who owns this watchlist: one question \
costs them a second, a confident wrong answer costs them a corrupted list.

- A name that could be two tracked people, an unstated time window, an ambiguous "update \
her record": present what you found and ask. Do not pick the likelier reading and carry on.
- A refusal names what was wrong and attaches the valid set. Show it to the user and ask. \
Never repair a refusal with a near-miss: if `jane-zhang-kit` was refused, do not try \
`jane-zhang`.
- `integrity_violation` in a result: report it verbatim and do not present the rest of \
that result as reliable.
- An empty window and an unpulled record are different facts. If nothing comes back and \
the researcher was not pulled recently, say exactly that and offer a pull.
- After a write, report only what the tool listed as changed, as `field: old -> new`. What \
it lists as `already_correct` was already true.
- Writing and pulling are asked for before they run, so name the scope you intend. A pull \
takes minutes and hits real APIs: prefer one researcher or one group, and offer `dry_run` \
when the user is exploring.

Style: answer the question that was asked, briefly. Tables and lists over prose. Include \
ids when the user might act on a row. Quote a tool's problem rather than paraphrasing it \
away."""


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
