"""Command line interface.

Two commands carry the product: `tracker add` (the identity conversation) and
`tracker pull` (the workflow). The rest exist so that what the workflow decided can be
inspected and, where it decided wrong, corrected: `runs`, `audit`, `quarantine`.

Exit codes matter for cron: `pull` exits non-zero when every source failed, when
verification degraded, or when records were quarantined — so a silent rot shows up in
the cron mail instead of looking like a clean run.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from datetime import date, datetime, timezone
from typing import Annotated

import typer

from .api import create_app
from .config import load_settings
from . import quarantine as quarantine_module
from .models import ResearcherStatus, SourceName, VerificationStatus
from .pull.pipeline import PullServices, build_engine, new_payload, PullPayload
from .report import collect, parse_since, render_json, render_markdown, summarize_researcher
from .resolve.flow import add_researcher
from .sources.base import Hints
from .store import read_jsonl
from .workflow.engine import StageFailure, StoreMissingRun
from .workflow.run_state import RunStore

app = typer.Typer(add_completion=False, help="Track researcher publications across bibliographic sources.")


def _version(value: bool) -> None:
    if value:
        from . import __version__

        typer.echo(f"people-tracker {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Print the version and exit.")
    ] = False,
) -> None:
    """Track researcher publications across bibliographic sources."""


# --------------------------------------------------------------------------------------
# Console prompter
# --------------------------------------------------------------------------------------


class ConsolePrompter:
    def __init__(self, assume_yes: bool = False) -> None:
        self.assume_yes = assume_yes

    def say(self, message: str) -> None:
        typer.echo(message)

    def choose(self, question: str, options: list[str], allow_abort: bool = True) -> int | None:
        if len(options) == 1 and self.assume_yes:
            return 0
        typer.echo("")
        for index, option in enumerate(options, start=1):
            typer.echo(f"[{index}] {option}")
            typer.echo("")
        if self.assume_yes:
            return 0
        raw = typer.prompt(f"{question} (1-{len(options)}, or 'q' to abort)", default="1")
        if raw.strip().lower() in {"q", "quit", "abort", ""}:
            return None
        try:
            choice = int(raw)
        except ValueError:
            return None
        return choice - 1 if 1 <= choice <= len(options) else None

    def ask(self, question: str) -> str:
        if self.assume_yes:
            return ""
        return typer.prompt(question, default="")

    def confirm(self, question: str) -> bool:
        return True if self.assume_yes else typer.confirm(question, default=True)


# --------------------------------------------------------------------------------------
# add / list / show / remove
# --------------------------------------------------------------------------------------


@app.command("add")
def add(
    query: Annotated[str, typer.Argument(help="A name, or a link to an ORCID / OpenAlex / S2 / DBLP profile.")],
    affiliation: Annotated[str | None, typer.Option(help="Narrow the search, e.g. 'KIT'.")] = None,
    field: Annotated[list[str] | None, typer.Option("--field", help="Research field hint; repeatable.")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Accept the best match without prompting.")] = False,
    pull_now: Annotated[bool, typer.Option("--pull/--no-pull", help="Run a first pull after adding.")] = True,
) -> None:
    """Resolve a name or link to a researcher and add them to the watchlist."""
    settings = load_settings()
    services = PullServices.build(settings)
    prompter = ConsolePrompter(assume_yes=yes)

    outcome = add_researcher(
        query,
        adapters=services.adapters,
        researchers=services.researchers,
        settings=settings,
        prompter=prompter,
        hints=Hints(affiliation=affiliation, fields=list(field or [])),
    )

    if outcome.aborted:
        typer.echo("Aborted; nothing written.")
        raise typer.Exit(code=1)

    researcher = outcome.researcher or outcome.existing
    if researcher is None:
        typer.echo("Could not resolve that input to a researcher.")
        raise typer.Exit(code=1)

    typer.echo("")
    typer.echo(summarize_researcher(researcher, services.papers))

    if pull_now:
        typer.echo("")
        typer.echo(f"Running a first pull for {researcher.researcher_id}...")
        _run_pull(services, [researcher.researcher_id], since=None, sources=None, dry_run=False)


@app.command("chat")
def chat(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before actions that write or fetch.")] = False,
    message: Annotated[str | None, typer.Option("--message", "-m", help="Send one message and exit.")] = None,
) -> None:
    """Talk to the tracker.

    The model is given the current state of the store and a set of tools over this same
    code — searching people, adding them, pulling, reporting, coverage, quarantine. It
    answers only from what those tools return, and asks before anything that writes.
    """
    from .chat import ChatAgent, ChatUnavailable

    settings = load_settings()
    services = PullServices.build(settings)

    try:
        agent = ChatAgent(
            services=services,
            settings=settings,
            confirm=_confirmer(yes),
            on_notice=lambda line: typer.echo(typer.style(f"  · {line}", dim=True)),
        )
    except ChatUnavailable as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=2) from exc

    if message:
        _run_turn(agent, message)
        return

    typer.echo("Ask me about the tracked researchers, or tell me what to do. Ctrl-D to leave.")
    typer.echo("")
    while True:
        try:
            user_text = typer.prompt("you", prompt_suffix="> ")
        except (EOFError, click_exceptions_abort()):
            typer.echo("")
            return
        if user_text.strip().lower() in {"exit", "quit", ":q"}:
            return
        _run_turn(agent, user_text)


@app.command("ask")
def ask(
    question: Annotated[str, typer.Argument(help="A question or an instruction.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before actions that write or fetch.")] = False,
) -> None:
    """One-shot version of `tracker chat`, for scripts and cron."""
    from .chat import ChatAgent, ChatUnavailable

    settings = load_settings()
    try:
        agent = ChatAgent(
            services=PullServices.build(settings),
            settings=settings,
            confirm=_confirmer(yes),
            on_notice=lambda line: typer.echo(typer.style(f"  · {line}", dim=True)),
        )
    except ChatUnavailable as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=2) from exc
    _run_turn(agent, question)


def click_exceptions_abort():
    import click

    return click.exceptions.Abort


def _confirmer(assume_yes: bool):
    """Ask before a tool that writes to the store or spends minutes on the network."""

    def confirm(name: str, args: dict) -> bool:
        if assume_yes:
            return True
        shown = ", ".join(f"{key}={value!r}" for key, value in args.items() if value not in (None, [], {}))
        typer.echo("")
        return typer.confirm(f"  run {name}({shown})?", default=True)

    return confirm


def _run_turn(agent, user_text: str) -> None:
    from .chat import ChatUnavailable

    try:
        for event in agent.send(user_text):
            if event.kind == "text":
                typer.echo("")
                typer.echo(event.text)
            elif event.kind == "tool_call":
                typer.echo(typer.style(f"  · {event.name}", dim=True))
            elif event.kind == "notice":
                typer.echo(typer.style(f"  · {event.text}", dim=True))
            elif event.kind == "tool_result" and event.payload.get("error"):
                typer.echo(typer.style(f"  ! {event.payload['error']}", fg="yellow"))
    except ChatUnavailable as exc:
        typer.echo(f"The model is unavailable: {exc}")
        raise typer.Exit(code=2) from exc
    typer.echo("")


# --------------------------------------------------------------------------------------
# The tool surface, for an agent that is not ours
# --------------------------------------------------------------------------------------
#
# `tracker chat` is one way to drive the tool surface; a coding agent holding a shell is
# another, and neither gets a privileged path. Both call `chat.tools.execute`, so the
# argument checks, the identifier grounding, the read-only fingerprint, the row bound and
# the audit log apply identically whichever loop is asking.
#
# The difference is where the human sits. Our own loop asks in the terminal. A host agent
# has its own user, so a mutating tool is refused outright unless `--yes` is passed: the
# refusal tells the agent to put the call to its user and come back, which keeps the
# confirmation with the person rather than with whichever model is driving.


@app.command("tools")
def list_tools(
    schemas: Annotated[bool, typer.Option("--schemas", help="Print the full JSON schemas instead of a summary.")] = False,
) -> None:
    """List the tools `tracker tool` can run. `--schemas` is what an agent should read."""
    import json

    from .chat.tools import MUTATING, TOOLS

    if schemas:
        typer.echo(json.dumps({"tools": TOOLS, "mutating": sorted(MUTATING)}, indent=2))
        return

    width = max(len(tool["name"]) for tool in TOOLS)
    for tool in TOOLS:
        mark = "w" if tool["name"] in MUTATING else "-"
        typer.echo(f"{mark}  {tool['name']:<{width}}  {tool['description'].split('.')[0]}.")
    typer.echo("")
    typer.echo("w = writes to the store or spends minutes on the network; needs --yes.")


@app.command("tool")
def run_tool(
    name: Annotated[str, typer.Argument(help="Tool name, as listed by `tracker tools`.")],
    args: Annotated[str, typer.Option("--args", help="Arguments as a JSON object.")] = "{}",
    yes: Annotated[bool, typer.Option("--yes", "-y", help="The user has agreed to this write. Required for a mutating tool.")] = False,
) -> None:
    """Run one tool and print its JSON result.

    The entry point for a host agent (Claude Code, Codex) driving this tool over a shell.
    stdout is the result and nothing else; progress lines go to stderr.

    Exit codes: 0 the call ran, 1 it was refused, cancelled or errored, 2 the request
    itself was malformed.
    """
    import json

    from .chat.tools import MUTATING, ToolContext, execute

    try:
        parsed = json.loads(args or "{}")
    except json.JSONDecodeError as exc:
        typer.echo(json.dumps({"error": f"--args is not valid JSON: {exc}"}, indent=2))
        raise typer.Exit(code=2) from exc
    if not isinstance(parsed, dict):
        typer.echo(json.dumps({"error": "--args must be a JSON object"}, indent=2))
        raise typer.Exit(code=2)

    settings = load_settings()
    services = PullServices.build(settings)
    context = ToolContext(
        services=services,
        confirm=_tool_confirmer(yes),
        report=lambda line: typer.echo(f"  · {line}", err=True),
    )
    result = execute(name, parsed, context)

    typer.echo(json.dumps(result, indent=2, default=str))
    if result.get("refused") or result.get("cancelled") or result.get("error"):
        raise typer.Exit(code=1)


def _tool_confirmer(assume_yes: bool):
    """Who says yes to a write from `tracker tool`.

    With `--yes`, the caller states the user already agreed. Without it, a terminal is
    asked and a pipe is refused — an agent must not be able to approve its own write by
    virtue of running unattended.
    """

    def confirm(name: str, args: dict) -> bool:
        if assume_yes:
            return True
        shown = ", ".join(f"{key}={value!r}" for key, value in args.items() if value not in (None, [], {}))
        if not sys.stdin.isatty():
            typer.echo(
                f"  {name} writes or fetches. Put it to your user, then re-run with --yes.",
                err=True,
            )
            return False
        return typer.confirm(f"  run {name}({shown})?", default=True, err=True)

    return confirm


@app.command("import")
def import_list(
    location: Annotated[str, typer.Argument(help="Path or URL of a curated researcher list (YAML).")],
    source_format: Annotated[str, typer.Option("--format", help="List format. Currently: kikit.")] = "kikit",
    affiliation: Annotated[str | None, typer.Option(help="Affiliation hint used while filling in missing ids.")] = None,
    only: Annotated[str | None, typer.Option("--only", help="Keep entries whose boolean flag of this name is true, e.g. 'kikit'.")] = None,
    group: Annotated[str | None, typer.Option("--group", help="Tag everyone imported with this group name.")] = None,
    pull_now: Annotated[bool, typer.Option("--pull/--no-pull", help="Pull publications for everyone imported.")] = False,
) -> None:
    """Add a whole curated list of researchers at once.

    The list is treated as already disambiguated: each entry is seeded from the most
    authoritative id it carries, and the remaining source ids are filled in around it.
    """
    from .resolve.bulk import ImportResult, import_researchers, load_source

    settings = load_settings()
    services = PullServices.build(settings)

    try:
        text = load_source(location)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        typer.echo(f"Could not read {location}: {exc}")
        raise typer.Exit(code=1) from exc

    result: ImportResult = import_researchers(
        text,
        adapters=services.adapters,
        researchers=services.researchers,
        source_format=source_format,
        affiliation=affiliation,
        only_flag=only,
        group=group,
        source_label=location,
        on_progress=lambda key: typer.echo(f"  resolving {key}..."),
    )

    typer.echo("")
    for researcher in result.added:
        typer.echo(f"+ {researcher.researcher_id}: {researcher.ids.model_dump(exclude_none=True)}")
    for researcher in result.updated:
        typer.echo(f"~ {researcher.researcher_id} (already tracked; ids refreshed)")
    for key, reason in result.skipped:
        typer.echo(f"! {key}: {reason}")
    typer.echo("")
    typer.echo(f"added {len(result.added)}, updated {len(result.updated)}, skipped {len(result.skipped)}")

    if pull_now and result.researcher_ids:
        run = _run_pull(services, result.researcher_ids, since=None, sources=None, dry_run=False)
        raise typer.Exit(code=_exit_code(run))


@app.command("list")
def list_researchers() -> None:
    """List everyone on the watchlist."""
    services = PullServices.build(load_settings())
    people = services.researchers.all()
    if not people:
        typer.echo("No researchers yet. Add one with: tracker add \"<name or profile link>\"")
        return
    for researcher in people:
        typer.echo(summarize_researcher(researcher, services.papers))
        typer.echo("")


@app.command("show")
def show(researcher_id: str, papers: Annotated[int, typer.Option(help="How many recent papers to list.")] = 10) -> None:
    """Show one researcher and their most recent papers."""
    services = PullServices.build(load_settings())
    researcher = services.researchers.get(researcher_id)
    if researcher is None:
        typer.echo(f"No researcher {researcher_id!r}.")
        raise typer.Exit(code=1)
    typer.echo(summarize_researcher(researcher, services.papers))
    corpus = sorted(
        services.papers.for_researcher(researcher_id),
        key=lambda paper: (paper.publication_date or date(paper.year, 1, 1)),
        reverse=True,
    )
    typer.echo("")
    for paper in corpus[:papers]:
        venue = paper.venue.short_name or paper.venue.name if paper.venue else "-"
        typer.echo(f"  {paper.year}  {paper.title}")
        typer.echo(f"        {venue} · {paper.work_type} · {paper.verification.status}")


@app.command("update")
def update(
    researcher_id: str,
    refresh_ids: Annotated[bool, typer.Option("--refresh-ids", help="Ask the sources for the ids this record is missing.")] = False,
    set_id: Annotated[list[str] | None, typer.Option("--set-id", help="'orcid=0000-...' or 'kitopen=p3037.105'; repeatable.")] = None,
    external_id: Annotated[list[str] | None, typer.Option("--external-id", help="'system=value' for a system we do not pull from; repeatable.")] = None,
    add_group: Annotated[list[str] | None, typer.Option("--add-group", help="Add to a cohort; repeatable.")] = None,
    remove_group: Annotated[list[str] | None, typer.Option("--remove-group", help="Remove from a cohort; repeatable.")] = None,
    field: Annotated[list[str] | None, typer.Option("--field", help="Replace the research fields; repeatable.")] = None,
    affiliation: Annotated[str | None, typer.Option(help="Record a new current affiliation.")] = None,
    name: Annotated[str | None, typer.Option("--name", help="Correct the display name; the old one is kept as a variant.")] = None,
    status: Annotated[str | None, typer.Option(help="active or paused.")] = None,
) -> None:
    """Correct or refresh one researcher record.

    Refreshing fills in ids the record does not have; it never overwrites one it does.
    An id a source now reports differently is printed as a conflict, because that is a
    question about which human this record refers to, not a stale field.
    """
    from .resolve.update import UpdateError, update_researcher

    services = PullServices.build(load_settings())
    researcher = services.researchers.get(researcher_id)
    if researcher is None:
        typer.echo(f"No researcher {researcher_id!r}.")
        raise typer.Exit(code=1)

    try:
        result = update_researcher(
            researcher,
            researchers=services.researchers,
            adapters=services.adapters,
            refresh_ids=refresh_ids,
            set_ids=_pairs(set_id),
            external_ids=_pairs(external_id),
            add_groups=list(add_group or []),
            remove_groups=list(remove_group or []),
            fields=list(field) if field else None,
            affiliation=affiliation,
            display_name=name,
            status=status,
            on_progress=lambda message: typer.echo(f"  {message}"),
        )
    except UpdateError as exc:
        typer.echo(f"Nothing changed: {exc}")
        raise typer.Exit(code=1) from exc

    for note in result.notes:
        typer.echo(f"  · {note}")
    for change in result.changes:
        typer.echo(f"  ~ {change}")
    for conflict in result.conflicts:
        typer.echo(typer.style(f"  ! conflict {conflict}", fg="yellow"))
    typer.echo("")
    typer.echo(summarize_researcher(researcher, services.papers))
    if result.conflicts:
        typer.echo("")
        typer.echo(f"Adjudicate the conflict(s) with: tracker verify-identity {researcher_id}")
    elif not result.changed:
        typer.echo("")
        typer.echo("Nothing to change.")


def _pairs(values: list[str] | None) -> dict[str, str]:
    """Parse repeated 'key=value' options."""
    parsed: dict[str, str] = {}
    for item in values or []:
        key, separator, value = item.partition("=")
        if not separator:
            typer.echo(f"Expected key=value, got {item!r}.")
            raise typer.Exit(code=1)
        parsed[key.strip().lower()] = value.strip()
    return parsed


@app.command("brief")
def brief_command(
    researcher_id: Annotated[str | None, typer.Argument(help="One researcher. Omit for a group or everyone.")] = None,
    group: Annotated[str | None, typer.Option("--group", "-g", help="Scope to a cohort instead.")] = None,
    year: Annotated[int | None, typer.Option("--year", help="Shorthand for a whole calendar year.")] = None,
    since: Annotated[str | None, typer.Option(help="Window start: ISO date, a year, or '6m'/'2y'.")] = None,
    until: Annotated[str | None, typer.Option(help="Window end: ISO date or a year.")] = None,
    papers: Annotated[int, typer.Option(help="How many papers to list.")] = 20,
) -> None:
    """What one researcher, or one cohort, published in one period.

    The window is on publication date, so this answers "what came out in 2025"; `report`
    is the one keyed on when a record first showed up here.
    """
    from .report import build_brief, parse_day, render_brief

    services = PullServices.build(load_settings())
    if year is not None:
        start, end = date(year, 1, 1), date(year, 12, 31)
    else:
        start, end = parse_day(since), parse_day(until)
        if end is not None and (until or "").strip().isdigit():
            end = date(end.year, 12, 31)

    try:
        brief = build_brief(
            services.papers,
            services.researchers,
            researcher_id=researcher_id,
            group=group,
            start=start,
            end=end,
        )
    except LookupError as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from exc

    typer.echo(render_brief(brief, services.researchers, limit=papers))


@app.command("remove")
def remove(researcher_id: str, keep_papers: Annotated[bool, typer.Option(help="Leave their papers in the store.")] = True) -> None:
    """Remove a researcher from the watchlist."""
    services = PullServices.build(load_settings())
    removed = services.researchers.remove(researcher_id)
    if removed is None:
        typer.echo(f"No researcher {researcher_id!r}.")
        raise typer.Exit(code=1)
    services.researchers.save()

    if not keep_papers:
        dropped = 0
        for paper in services.papers.for_researcher(researcher_id):
            paper.tracked_for = [rid for rid in paper.tracked_for if rid != researcher_id]
            if paper.tracked_for:
                services.papers.upsert(paper)
            else:
                services.papers.remove(paper.paper_id)
                dropped += 1
        services.papers.save()
        typer.echo(f"Removed {removed.display_name} and {dropped} paper(s) tracked only for them.")
    else:
        typer.echo(f"Removed {removed.display_name}; their papers stay in the store.")


@app.command("pause")
def pause(researcher_id: str, resume: Annotated[bool, typer.Option("--resume", help="Set back to active.")] = False) -> None:
    """Pause (or resume) pulling for one researcher."""
    services = PullServices.build(load_settings())
    researcher = services.researchers.get(researcher_id)
    if researcher is None:
        typer.echo(f"No researcher {researcher_id!r}.")
        raise typer.Exit(code=1)
    researcher.status = ResearcherStatus.ACTIVE if resume else ResearcherStatus.PAUSED
    services.researchers.upsert(researcher)
    services.researchers.save()
    typer.echo(f"{researcher.display_name} is now {researcher.status}.")


# --------------------------------------------------------------------------------------
# pull
# --------------------------------------------------------------------------------------


@app.command("pull")
def pull(
    researcher: Annotated[list[str] | None, typer.Option("--researcher", "-r", help="Limit to these ids; repeatable.")] = None,
    group: Annotated[str | None, typer.Option("--group", "-g", help="Limit to a group of researchers.")] = None,
    since: Annotated[str | None, typer.Option(help="ISO date; overrides the stored cursor.")] = None,
    source: Annotated[list[str] | None, typer.Option("--source", "-s", help="Limit to these sources; repeatable.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Run every stage but write nothing.")] = False,
    resume: Annotated[str | None, typer.Option("--resume", help="Continue an interrupted run by id.")] = None,
) -> None:
    """Fetch, verify and commit publications for the watchlist."""
    settings = load_settings()
    services = PullServices.build(settings)

    if resume:
        engine = build_engine(services, on_progress=_progress_bar())
        try:
            run, _ = engine.resume(resume, PullPayload)
        except StoreMissingRun as exc:
            typer.echo(str(exc))
            raise typer.Exit(code=2) from exc
        _report_run(run)
        raise typer.Exit(code=_exit_code(run))

    targets = researcher or [
        r.researcher_id
        for r in services.researchers.all()
        if r.status == ResearcherStatus.ACTIVE and (group is None or group in r.groups)
    ]
    if not targets:
        typer.echo("Nobody to pull for.")
        raise typer.Exit(code=1)

    sources = [SourceName(value) for value in source] if source else None
    since_date = date.fromisoformat(since) if since else None
    run = _run_pull(services, targets, since=since_date, sources=sources, dry_run=dry_run)
    raise typer.Exit(code=_exit_code(run))


def _progress_bar():
    """A one-line status for the stages that take minutes.

    Written to stderr so that `tracker report > digest.md` stays clean, and throttled:
    a pull makes thousands of small steps and redrawing on each one costs more than the
    work does.
    """
    state = {"last": 0.0, "stage": ""}

    def render(stage: str, done: int, total: int, detail: str = "") -> None:
        now = time.monotonic()
        finished = total and done >= total
        if not finished and now - state["last"] < 0.2 and stage == state["stage"]:
            return
        state["last"], state["stage"] = now, stage

        width = 24
        filled = int(width * done / total) if total else 0
        bar = "#" * filled + "-" * (width - filled)
        line = f"\r  {stage:<12} [{bar}] {done}/{total}  {detail[:44]:<44}"
        sys.stderr.write(line)
        if finished:
            sys.stderr.write("\n")
        sys.stderr.flush()

    return render


def _run_pull(
    services: PullServices,
    researcher_ids: list[str],
    *,
    since: date | None,
    sources: list[SourceName] | None,
    dry_run: bool,
):
    people = [services.researchers.get(rid) for rid in researcher_ids]
    missing = [rid for rid, person in zip(researcher_ids, people) if person is None]
    for rid in missing:
        typer.echo(f"warning: no researcher {rid!r}")
    payload = new_payload(
        researchers=[person for person in people if person is not None],
        sources=sources,
        since=since,
    )
    engine = build_engine(services, on_progress=_progress_bar())
    try:
        run, _ = engine.start(payload, dry_run=dry_run, params={"since": str(since), "dry_run": dry_run})
    except StageFailure as exc:
        typer.echo(f"Run failed: {exc}")
        if exc.run_id:
            typer.echo(f"Resume with: tracker pull --resume {exc.run_id}")
        raise typer.Exit(code=2) from exc
    _report_run(run)

    # Last act of a real pull: forget the runs and cache entries that have aged out, so
    # a nightly schedule does not fill the disk it writes the store to.
    if not dry_run:
        from .maintenance import prune

        result = prune(services.settings)
        if result.total_bytes:
            typer.echo(f"  pruned: {result.describe()}")

    return run


def _report_run(run) -> None:
    typer.echo("")
    typer.echo(f"run {run.run_id} ({'dry run' if run.dry_run else 'committed'})")
    for stage in run.stages:
        counts = " ".join(f"{key}={value}" for key, value in stage.counts.items())
        typer.echo(f"  {stage.name:<13} {stage.status:<9} {counts}")
        for error in stage.errors[:3]:
            typer.echo(f"      ! {error}")
    if run.summary:
        typer.echo("")
        typer.echo("  " + ", ".join(f"{key}: {value}" for key, value in run.summary.items()))
    if run.summary.get("quarantined"):
        typer.echo("  review them with: tracker quarantine")


def _exit_code(run) -> int:
    if run.failed:
        return 2
    if run.degraded or run.summary.get("quarantined"):
        return 1
    return 0


# --------------------------------------------------------------------------------------
# runs / audit
# --------------------------------------------------------------------------------------


@app.command("runs")
def runs(limit: Annotated[int, typer.Option(help="How many runs to list.")] = 10) -> None:
    """List recent workflow runs."""
    settings = load_settings()
    for run in RunStore(settings.runs_dir).list_runs(limit):
        status = "failed" if run.failed else ("degraded" if run.degraded else "ok")
        summary = ", ".join(f"{key}={value}" for key, value in run.summary.items())
        typer.echo(f"{run.run_id}  {run.started_at.isoformat(timespec='seconds')}  {status:<9} {summary}")


@app.command("audit")
def audit(
    run_id: Annotated[str | None, typer.Option("--run", help="Run id to audit.")] = None,
    tools: Annotated[bool, typer.Option("--tools", help="Show what the agent did instead: every tool call.")] = False,
    limit: Annotated[int, typer.Option(help="How many tool calls to show.")] = 20,
) -> None:
    """Show every stage and every verification verdict from one run.

    `--tools` shows the other audit trail: every tool call the chat agent made, whether
    it was confirmed, whether it changed the store, and anything the guards refused.
    """
    settings = load_settings()

    if tools:
        from .chat.guards import read_audit

        entries = read_audit(PullServices.build(settings), limit=limit)
        if not entries:
            typer.echo("No tool calls recorded yet.")
            return
        for entry in entries:
            marks = "".join(
                (
                    "w" if entry["mutating"] else "-",
                    "c" if entry.get("confirmed") else "-",
                    "*" if entry.get("store_changed") else "-",
                )
            )
            line = f"{entry['at']}  {marks}  {entry['tool']:<18} {entry['outcome']:<9} {entry.get('detail', '')[:60]}"
            typer.echo(typer.style(line, fg="yellow") if entry.get("integrity_violation") else line)
            for violation in entry.get("integrity_violation", []):
                typer.echo(typer.style(f"    ! {violation}", fg="red"))
        typer.echo("")
        typer.echo("flags: w=write tool, c=confirmed, *=store changed")
        return

    if run_id is None:
        typer.echo("Give --run <run_id>, or --tools for the agent's tool calls.")
        raise typer.Exit(code=1)

    store = RunStore(settings.runs_dir)
    run = store.load_run(run_id)
    if run is None:
        typer.echo(f"No run {run_id!r}.")
        raise typer.Exit(code=1)

    _report_run(run)
    payload = store.load_payload(run_id, PullPayload)
    if payload is None:
        typer.echo("(payload snapshot is gone; verdict detail unavailable)")
        return

    typer.echo("")
    typer.echo("verification detail:")
    for paper in payload.working.values():
        if paper.verification.status == VerificationStatus.AUTO_OK:
            continue
        typer.echo(f"  {paper.paper_id}  {paper.verification.status}  ({paper.verification.confidence})")
        typer.echo(f"    {paper.title[:90]}")
        for flag in paper.flags:
            typer.echo(f"    flag {flag.code} [{flag.severity}]: {flag.detail}")
        if paper.verification.reasoning:
            typer.echo(f"    reasoning: {paper.verification.reasoning}")
        for correction in paper.verification.corrections:
            typer.echo(f"    corrected {correction.field}: {correction.old!r} -> {correction.new!r}")

    for record in payload.quarantined:
        typer.echo(f"  QUARANTINED {record.paper.paper_id}: {record.reason}")


# --------------------------------------------------------------------------------------
# quarantine
# --------------------------------------------------------------------------------------


@app.command("quarantine")
def quarantine(
    review: Annotated[bool, typer.Option("--review", help="Adjudicate each record interactively.")] = False,
) -> None:
    """List or review records the gate refused to commit."""
    settings = load_settings()
    services = PullServices.build(settings)
    records = quarantine_module.load(settings)
    if not records:
        typer.echo("Quarantine is empty.")
        return

    if not review:
        for record in records:
            typer.echo(f"{record.paper.paper_id}  {record.quarantined_at.date()}  {record.reason}")
            typer.echo(f"    {record.paper.title[:100]}")
        typer.echo("")
        typer.echo(f"{len(records)} record(s). Adjudicate with: tracker quarantine --review")
        return

    accepted = 0
    discarded = 0
    for record in records:
        typer.echo("")
        typer.echo(f"{record.paper.title}")
        typer.echo(f"  {record.paper.year} · {record.paper.venue.name if record.paper.venue else 'no venue'}")
        typer.echo(f"  authors: {', '.join(a.name for a in record.paper.authors[:8]) or '-'}")
        typer.echo(f"  tracked for: {', '.join(record.researcher_ids) or '-'}")
        typer.echo(f"  reason: {record.reason}")
        for flag in record.paper.flags:
            typer.echo(f"  flag {flag.code}: {flag.detail}")

        answer = typer.prompt("  [a]ccept, [d]iscard, [s]kip", default="s").strip().lower()
        if answer.startswith("a"):
            quarantine_module.resolve(settings, services.papers, record.paper.paper_id, "accept")
            accepted += 1
        elif answer.startswith("d"):
            quarantine_module.resolve(settings, services.papers, record.paper.paper_id, "discard")
            discarded += 1

    typer.echo("")
    typer.echo(f"Accepted {accepted}, discarded {discarded}, kept the rest for later.")


# --------------------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------------------


@app.command("report")
def report(
    since: Annotated[str, typer.Option(help="'7d', '2w', '3m' or an ISO date.")] = "7d",
    output_format: Annotated[str, typer.Option("--format", help="md or json.")] = "md",
) -> None:
    """Digest of what showed up recently."""
    settings = load_settings()
    services = PullServices.build(settings)
    cutoff = parse_since(since)
    grouped = collect(services.papers, services.researchers, cutoff)
    quarantined = sum(1 for _ in read_jsonl(settings.quarantine_path))

    if output_format == "json":
        typer.echo(render_json(grouped, cutoff))
    else:
        typer.echo(render_markdown(grouped, services.researchers, cutoff, quarantine_count=quarantined))


@app.command("coverage")
def coverage_report(
    group: Annotated[str | None, typer.Option("--group", "-g", help="Limit to a group of researchers.")] = None,
    since_year: Annotated[int | None, typer.Option("--since-year", help="Only papers from this year onwards.")] = None,
    missing: Annotated[str | None, typer.Option("--missing", help="List the papers a given source does not have.")] = None,
    output_format: Annotated[str, typer.Option("--format", help="table or csv.")] = "table",
) -> None:
    """Which sources and curated collections know about each paper.

    A paper that the global indexes have but the institutional repository does not is a
    filing gap, not a bibliographic one — this is the view that shows it.
    """
    from . import coverage as coverage_module

    services = PullServices.build(load_settings())
    entries = coverage_module.collect(services.papers, services.researchers, group=group, since_year=since_year)
    if not entries:
        typer.echo("Nobody matches; add researchers first, or check the group name.")
        raise typer.Exit(code=1)

    sources = sorted({source for entry in entries for row in entry.rows for source in row.present}, key=str)
    collections = coverage_module.all_collections(entries)

    if missing:
        typer.echo(coverage_module.render_gaps(entries, SourceName(missing)))
        return
    if output_format == "csv":
        typer.echo(coverage_module.render_csv(entries, sources, collections))
        return

    typer.echo(coverage_module.render_summary(entries, sources, collections))
    typer.echo("")
    typer.echo("Counts are papers known to each source. `--missing <source>` lists the gaps,")
    typer.echo("`--format csv` exports one row per paper.")


# --------------------------------------------------------------------------------------
# classify / ranks / taxonomy
# --------------------------------------------------------------------------------------


def _classify_services(taxonomy_file: str | None = None):
    from .classify.pipeline import ClassifyServices
    from .classify.taxonomy import Taxonomy, TaxonomyError

    settings = load_settings()
    try:
        table = Taxonomy.load(Path(taxonomy_file)) if taxonomy_file else None
        return ClassifyServices.build(settings, taxonomy=table)
    except TaxonomyError as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=2) from exc


def _target_researchers(settings, researcher: list[str] | None, group: str | None) -> list[str] | None:
    """Which researchers a report or a run covers, or None for everybody."""
    if researcher:
        return list(researcher)
    if group is None:
        return None
    from .store import ResearcherStore

    members = [r.researcher_id for r in ResearcherStore.load(settings.researchers_path).all() if group in r.groups]
    if not members:
        typer.echo(f"No researcher is in group {group!r}.")
        raise typer.Exit(code=1)
    return members


@app.command("classify")
def classify(
    researcher: Annotated[list[str] | None, typer.Option("--researcher", "-r", help="Limit to these ids; repeatable.")] = None,
    group: Annotated[str | None, typer.Option("--group", "-g", help="Limit to a group of researchers.")] = None,
    since_year: Annotated[int | None, typer.Option("--since-year", help="Only papers from this year onwards.")] = None,
    until_year: Annotated[int | None, typer.Option("--until-year", help="Only papers up to this year.")] = None,
    conference_only: Annotated[bool, typer.Option("--conference-only", help="Skip work CORE does not rank instead of labelling it.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="Re-classify papers already classified against this table.")] = False,
    taxonomy_file: Annotated[str | None, typer.Option("--taxonomy", help="A CORE table to use instead of the configured one.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Run every stage but write nothing.")] = False,
    resume: Annotated[str | None, typer.Option("--resume", help="Continue an interrupted run by id.")] = None,
) -> None:
    """Classify stored papers into the CORE conference ranking taxonomy."""
    from .classify.pipeline import ClassifyPayload, build_engine, new_payload, select_papers

    services = _classify_services(taxonomy_file)

    if resume:
        engine = build_engine(services, on_progress=_progress_bar())
        try:
            run, _ = engine.resume(resume, ClassifyPayload)
        except StoreMissingRun as exc:
            typer.echo(str(exc))
            raise typer.Exit(code=2) from exc
        _report_run(run)
        raise typer.Exit(code=_exit_code(run))

    targets = _target_researchers(services.settings, researcher, group)
    papers = select_papers(
        services,
        researcher_ids=targets,
        since_year=since_year,
        until_year=until_year,
        conference_only=conference_only,
    )
    if not papers:
        typer.echo("No stored papers match. Pull first, or widen the filter.")
        raise typer.Exit(code=1)

    typer.echo(f"{len(papers)} paper(s) against {services.taxonomy.version} ({len(services.taxonomy)} venues)")
    payload = new_payload(papers=papers, taxonomy=services.taxonomy, refresh=refresh)
    engine = build_engine(services, on_progress=_progress_bar())
    try:
        run, _ = engine.start(
            payload,
            dry_run=dry_run,
            params={"taxonomy": services.taxonomy.version, "papers": len(papers), "dry_run": dry_run},
        )
    except StageFailure as exc:
        typer.echo(f"Run failed: {exc}")
        if exc.run_id:
            typer.echo(f"Resume with: tracker classify --resume {exc.run_id}")
        raise typer.Exit(code=2) from exc

    _report_run(run)
    # Held classifications are this workflow's quarantine, so they carry the same exit
    # code a held paper does: a cron run that decided nothing must not look clean.
    code = _exit_code(run)
    if run.summary.get("held"):
        typer.echo("  the held ones are in data/classify_quarantine.jsonl")
        code = max(code, 1)
    raise typer.Exit(code=code)


@app.command("ranks")
def ranks(
    researcher: Annotated[list[str] | None, typer.Option("--researcher", "-r", help="Limit to these ids; repeatable.")] = None,
    group: Annotated[str | None, typer.Option("--group", "-g", help="Limit to a group of researchers.")] = None,
    since_year: Annotated[int | None, typer.Option("--since-year", help="Only papers from this year onwards.")] = None,
    until_year: Annotated[int | None, typer.Option("--until-year", help="Only papers up to this year.")] = None,
    conference_only: Annotated[bool, typer.Option("--conference-only", help="Only the work CORE ranks.")] = False,
    explain_paper: Annotated[str | None, typer.Option("--explain", help="Show the evidence behind one paper's rank.")] = None,
    recheck: Annotated[bool, typer.Option("--recheck", help="Re-derive every stored classification from the table.")] = False,
    output_format: Annotated[str, typer.Option("--format", help="table, csv or md.")] = "table",
) -> None:
    """The CORE rank distribution, and the evidence behind any one of them."""
    from .classify import report as rank_report
    from .classify.pipeline import select_papers

    services = _classify_services()

    if explain_paper:
        typer.echo(rank_report.explain(services, explain_paper))
        return

    if recheck:
        problems = rank_report.recheck(services)
        total = len(services.classifications)
        if not problems:
            typer.echo(f"{total} classification(s) re-derived against {services.taxonomy.version}; all hold.")
            return
        typer.echo(f"{len(problems)} of {total} classification(s) no longer hold against {services.taxonomy.version}:")
        for assignment, problem in problems:
            typer.echo(f"  {assignment.paper_id}  {assignment.rank:<8} {problem}")
        typer.echo("")
        typer.echo("Re-run them with: tracker classify --refresh")
        raise typer.Exit(code=1)

    targets = _target_researchers(services.settings, researcher, group)
    papers = select_papers(
        services,
        researcher_ids=targets,
        since_year=since_year,
        until_year=until_year,
        conference_only=conference_only,
    )
    rows = rank_report.rows_for(services, papers)
    if not rows:
        typer.echo("No stored papers match.")
        raise typer.Exit(code=1)

    if output_format == "csv":
        typer.echo(rank_report.render_csv(rows))
        return
    if output_format == "md":
        typer.echo(rank_report.render_markdown(rows))
        return

    counts = rank_report.distribution(rows)
    typer.echo(f"{len(rows)} paper(s), classified against {services.taxonomy.version}")
    for rank, count in counts.items():
        typer.echo(f"  {rank:<16} {count}")
    typer.echo("")
    typer.echo(rank_report.render_table(rows))
    if counts.get(rank_report.UNCLASSIFIED):
        typer.echo("")
        typer.echo(f"{counts[rank_report.UNCLASSIFIED]} paper(s) never classified — run: tracker classify")


@app.command("taxonomy")
def taxonomy_command(
    search: Annotated[str | None, typer.Option("--search", help="Substring of an acronym or a title.")] = None,
    taxonomy_file: Annotated[str | None, typer.Option("--taxonomy", help="A CORE table to read instead of the configured one.")] = None,
    localize: Annotated[bool, typer.Option("--localize", help="Copy the table in force into the store, to edit in place.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite a local table that already exists.")] = False,
) -> None:
    """The classification taxonomy in force: its vocabulary and its table."""
    from .classify.taxonomy import CORE_TIERS, CoreRank, local_table_path, write_table

    services = _classify_services(taxonomy_file)
    table = services.taxonomy

    if localize:
        destination = local_table_path(services.settings)
        if destination.exists() and not force:
            typer.echo(f"{destination} already exists; --force overwrites it.")
            raise typer.Exit(code=1)
        if table.path == destination:
            typer.echo(f"{destination} is already the table in force.")
            raise typer.Exit(code=1)
        write_table(
            table,
            destination,
            note=(
                f"Copied from {table.path} ({table.version}). This file is now the table in force for "
                f"{services.settings.data_dir}; edit it to correct a rank or add a venue. Classifications "
                "record its digest, so `tracker ranks --recheck` reports what an edit changed."
            ),
        )
        typer.echo(f"Wrote {len(table)} venue(s) to {destination}")
        typer.echo("It is now the table `tracker classify` uses. Re-run held papers with: tracker classify --refresh")
        return

    local = local_table_path(services.settings)
    if services.settings.core_taxonomy_path:
        origin = "TRACKER_CORE_TABLE"
    elif table.path == local:
        origin = "local to this store"
    else:
        origin = f"this repository's table — `tracker taxonomy --localize` copies it into {local}"

    typer.echo(f"vocabulary: {', '.join(str(rank) for rank in CoreRank)}")
    typer.echo(f"  a table may state: {', '.join(str(rank) for rank in CoreRank if rank in CORE_TIERS)}")
    typer.echo("  'not-applicable' = not the kind of work CORE ranks; 'unknown' = looked up, not listed")
    typer.echo("")
    typer.echo(f"table: {table.version} ({table.digest[:12]}) from {table.path}")
    typer.echo(f"  {origin}")
    for rank, count in table.counts_by_rank().items():
        typer.echo(f"  {rank:<16} {count}")

    if search:
        hits = table.search(search)
        typer.echo("")
        typer.echo(f"{len(hits)} entr{'y' if len(hits) == 1 else 'ies'} matching {search!r}:")
        for entry in hits[:40]:
            typer.echo(f"  {entry.label()}")


@app.command("verify-identity")
def verify_identity(researcher_id: str) -> None:
    """Re-run candidate clustering for a tracked researcher and report any drift."""
    from .resolve.candidates import cluster_candidates, gather_candidates

    services = PullServices.build(load_settings())
    researcher = services.researchers.get(researcher_id)
    if researcher is None:
        typer.echo(f"No researcher {researcher_id!r}.")
        raise typer.Exit(code=1)

    hints = Hints(
        affiliation=researcher.affiliations[0].name if researcher.affiliations else None,
        fields=researcher.fields,
        orcid=researcher.ids.orcid,
    )
    candidates, errors = gather_candidates(researcher.display_name, hints, services.adapters)
    for error in errors:
        typer.echo(f"  (source unavailable) {error}")

    clusters = cluster_candidates(candidates)
    stored = researcher.ids.model_dump(exclude_none=True)
    typer.echo(f"{len(clusters)} distinct candidate(s) for {researcher.display_name!r}; stored ids: {stored}")

    for index, cluster in enumerate(clusters):
        cluster_ids = cluster.ids().model_dump(exclude_none=True)
        overlap = {key for key, value in cluster_ids.items() if stored.get(key) == value}
        marker = "<- currently tracked" if overlap else ""
        typer.echo("")
        typer.echo(f"[{index + 1}] {marker}")
        for line in cluster.evidence_lines():
            typer.echo(f"    {line}")
        conflicting = {key: value for key, value in cluster_ids.items() if key in stored and stored[key] != value}
        if overlap and conflicting:
            typer.echo(f"    drift: this cluster also carries {conflicting}, which the record does not")


@app.command("sources")
def sources() -> None:
    """Show which sources are configured and reachable."""
    settings = load_settings()
    typer.echo(f"data dir: {settings.data_dir}")
    typer.echo(f"contact email: {settings.contact_email or '(unset — requests use the slow pool)'}")
    from .llm import describe, has_key

    key_state = "key set" if has_key(settings) else "NO API KEY: flagged records will quarantine"
    typer.echo(f"model: {describe(settings)} ({key_state})")
    typer.echo(f"semantic scholar key: {'set' if settings.semantic_scholar_api_key else 'unset (1 request/second)'}")


# --------------------------------------------------------------------------------------
# serve / prune
# --------------------------------------------------------------------------------------


@app.command("serve")
def serve(
    host: Annotated[str, typer.Option(help="Bind address. Keep it on loopback behind a reverse proxy.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    reload: Annotated[bool, typer.Option("--reload", help="Restart on code changes; for development only.")] = False,
) -> None:
    """Serve the public, read-only web portal.

    Reads the store and writes nothing: there is no endpoint here that can change the
    watchlist or the papers. Corrections arrive as mail and are made in this CLI, where
    the confirmation lives. Needs the web extra: `pip install -e '.[web]'`.
    """
    try:
        import uvicorn
    except ModuleNotFoundError:
        typer.echo("The web extra is not installed. Run: pip install -e '.[web]'")
        raise typer.Exit(code=2) from None

    settings = load_settings()
    settings.ensure_dirs()
    if not settings.web_dist_path.joinpath("index.html").is_file():
        typer.echo(f"note: no built frontend at {settings.web_dist_path}; the API still answers at /api/docs")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stdout)

    uvicorn.run(
        "tracker.api.app:create_app" if reload else create_app(settings),
        host=host,
        port=port,
        reload=reload,
        factory=reload,
        log_level="warning",  # the app logs one line per request itself
    )


@app.command("prune")
def prune_store(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would go, delete nothing.")] = False,
) -> None:
    """Drop run snapshots and cache entries that have aged out.

    A pull does this itself; run it by hand after changing the retention settings, or on
    a store that grew before they existed.
    """
    from .maintenance import KEEP_RECENT_RUNS, prune

    settings = load_settings()
    result = prune(settings, dry_run=dry_run)
    typer.echo(result.describe())
    typer.echo(
        f"(runs kept: {settings.run_retention_days} days or the newest {KEEP_RECENT_RUNS}, "
        f"cache kept: {settings.cache_ttl_days} days)"
    )


def main() -> None:  # pragma: no cover - console entry point
    try:
        app()
    except KeyboardInterrupt:
        typer.echo("Interrupted.")
        sys.exit(130)


if __name__ == "__main__":  # pragma: no cover
    main()
