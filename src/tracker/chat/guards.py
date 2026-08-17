"""What every tool call must pass through, whether or not the model cooperates.

The agent is the least trustworthy component in this tool: it is the one part whose
behaviour is not determined by the code. So `execute` does not hand a call to a handler
and hope. Every call — read or write, from the chat or from a test — goes through the
checks below, and there is no second dispatch path that skips them.

Before the handler runs:

* **arguments match the declared schema.** Unknown keys, missing required ones, wrong
  types. A model that invents an argument is told so instead of having it ignored.
* **identifiers exist.** A researcher id, group, source or quarantined paper id that
  names nothing is refused *with the valid set*, so the next call is right. This is the
  check that stops an invented id from reaching machinery that would act on it.
* **writes were confirmed.** Enforced in `execute`; recorded here.

After it returns:

* **read tools did not write.** The store is fingerprinted before and after; a tool
  outside `MUTATING` that changed it is an integrity violation, reported to the user and
  to the audit log rather than passed off as a normal result.
* **every id in the answer is real.** An id in a result that was in the store neither
  before nor after the call cannot have come from the store.
* **results stay bounded.** No single call can spend the context window.

And every call, refused or not, is appended to `data/tool_audit.jsonl`. That file is the
record of what the agent actually did, independent of what it said it did.

Refusals come back as ordinary tool results (`refused: true`, plus `error` so the reason
is displayed), because a model that is told precisely what was wrong fixes it on the next
call, whereas an exception ends the turn.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from ..models import SourceName
from ..quarantine import load as load_quarantine
from ..textutil import stable_hash

#: No result payload may carry more rows than this, whatever a handler returns.
MAX_RESULT_ROWS = 50

#: Arguments that name something the store must already know, and where to look.
#: `add_researcher`, `import_list` and `update_researcher` create groups, so a group name
#: they have not seen before is the point rather than a mistake.
GROUP_ARG_EXEMPT = frozenset({"add_researcher", "import_list", "update_researcher"})


class Refusal(Exception):
    """A call that will not be run. Carries what the model needs to correct itself."""

    def __init__(self, reason: str, **detail: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail

    def as_result(self) -> dict[str, Any]:
        # `error` as well as `refused`, so every existing surface that looks for an error
        # (the CLI's yellow line, the agent's own handling) shows it.
        return {"refused": True, "error": self.reason, **self.detail}


# --------------------------------------------------------------------------------------
# Before the call: arguments
# --------------------------------------------------------------------------------------


def check_arguments(declaration: dict[str, Any], args: dict[str, Any], services) -> dict[str, Any]:
    """Validate and normalize one call's arguments. Raises `Refusal` if it cannot.

    Returns the arguments to actually run with: types the model expressed as strings
    ("2025", "true") are coerced, because refusing those is pedantry rather than safety.
    """
    schema = declaration["input_schema"]
    properties: dict[str, Any] = schema.get("properties", {})
    name = declaration["name"]

    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise Refusal(
            f"{name} has no argument(s) {unknown}",
            allowed_arguments=sorted(properties),
        )

    missing = [key for key in schema.get("required", []) if args.get(key) in (None, "")]
    if missing:
        raise Refusal(f"{name} needs {sorted(missing)}", required=sorted(schema.get("required", [])))

    checked: dict[str, Any] = {}
    for key, value in args.items():
        # An optional argument the model filled in as null or "" means "no filter", but a
        # handler reading it literally would filter on the empty string. Drop it here so
        # no handler has to remember the difference.
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        checked[key] = _coerce(name, key, value, properties[key])

    _check_identifiers(name, checked, services)
    return checked


def _coerce(tool: str, key: str, value: Any, spec: dict[str, Any]) -> Any:
    expected = spec.get("type")
    if expected == "array":
        if not isinstance(value, list):
            raise Refusal(f"{tool}.{key} must be a list, got {type(value).__name__}")
        item_type = (spec.get("items") or {}).get("type")
        return [_coerce(tool, f"{key}[]", item, {"type": item_type}) for item in value]
    if expected == "object":
        if not isinstance(value, dict):
            raise Refusal(f"{tool}.{key} must be an object, got {type(value).__name__}")
        return {str(name): str(item) for name, item in value.items()}
    if expected == "integer":
        return _as_int(tool, key, value)
    if expected == "number":
        return _as_float(tool, key, value)
    if expected == "boolean":
        if isinstance(value, bool):
            return value
        if str(value).strip().lower() in {"true", "yes", "1"}:
            return True
        if str(value).strip().lower() in {"false", "no", "0"}:
            return False
        raise Refusal(f"{tool}.{key} must be true or false, got {value!r}")
    if expected == "string" and not isinstance(value, str):
        raise Refusal(f"{tool}.{key} must be a string, got {type(value).__name__}")
    return value


def _as_int(tool: str, key: str, value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise Refusal(f"{tool}.{key} must be a whole number, got {value!r}") from exc


def _as_float(tool: str, key: str, value: Any) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise Refusal(f"{tool}.{key} must be a number, got {value!r}") from exc


def _check_identifiers(tool: str, args: dict[str, Any], services) -> None:
    """Nothing runs against an id, group or source the store does not have."""
    known_researchers = {person.researcher_id for person in services.researchers.all()}

    for key in ("researcher_id",):
        if args.get(key) and args[key] not in known_researchers:
            raise Refusal(
                f"no researcher {args[key]!r}",
                known_researchers=sorted(known_researchers)[:MAX_RESULT_ROWS],
            )

    unknown_ids = [rid for rid in (args.get("researcher_ids") or []) if rid not in known_researchers]
    if unknown_ids:
        raise Refusal(
            f"no researcher(s) {sorted(unknown_ids)}",
            known_researchers=sorted(known_researchers)[:MAX_RESULT_ROWS],
        )

    if args.get("group") and tool not in GROUP_ARG_EXEMPT:
        groups = {name for person in services.researchers.all() for name in person.groups}
        if args["group"] not in groups:
            raise Refusal(
                f"no researcher is in group {args['group']!r}; there is no group meaning 'everyone'",
                known_groups=sorted(groups),
            )

    for key in ("source", "missing_source"):
        if args.get(key):
            _check_source(key, args[key])
    for value in args.get("sources") or []:
        _check_source("sources", value)

    if tool == "resolve_quarantine" and args.get("paper_id"):
        held = {record.paper.paper_id for record in load_quarantine(services.settings)}
        if args["paper_id"] not in held:
            raise Refusal(
                f"{args['paper_id']!r} is not in quarantine",
                quarantined_paper_ids=sorted(held)[:MAX_RESULT_ROWS],
            )
    if tool == "resolve_quarantine" and args.get("action") not in (None, "accept", "discard"):
        raise Refusal(f"action must be 'accept' or 'discard', got {args['action']!r}")


def _check_source(key: str, value: str) -> None:
    try:
        SourceName(value)
    except ValueError as exc:
        raise Refusal(f"{key}: unknown source {value!r}", known_sources=[str(s) for s in SourceName]) from exc


# --------------------------------------------------------------------------------------
# Around the call: what the store looked like
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoreState:
    """A cheap, comparable summary of the store, taken either side of a call."""

    fingerprint: str
    researcher_ids: frozenset[str] = field(default_factory=frozenset)
    paper_ids: frozenset[str] = field(default_factory=frozenset)


def snapshot_store(services) -> StoreState:
    researchers = services.researchers.all()
    papers = services.papers.all()
    researcher_ids = frozenset(person.researcher_id for person in researchers)
    paper_ids = frozenset(paper.paper_id for paper in papers)
    fingerprint = stable_hash(
        # Researcher records are few and change field by field, so hash them whole.
        json.dumps([person.model_dump(mode="json") for person in sorted(researchers, key=lambda r: r.researcher_id)], sort_keys=True),
        # Papers are many: identity, verdict and last-touched are what a write moves.
        json.dumps(
            sorted((paper.paper_id, str(paper.verification.status), paper.last_updated.isoformat()) for paper in papers)
        ),
    )
    return StoreState(fingerprint=fingerprint, researcher_ids=researcher_ids, paper_ids=paper_ids)


# --------------------------------------------------------------------------------------
# After the call: the result
# --------------------------------------------------------------------------------------


def check_result(
    tool: str,
    result: dict[str, Any],
    *,
    mutating: bool,
    before: StoreState,
    after: StoreState,
) -> tuple[dict[str, Any], list[str]]:
    """Bound the result, ground its ids, and catch a read tool that wrote.

    Returns the result to hand back, plus any integrity violations found. Violations are
    stated in the result rather than swallowed: a read tool that changed the store is a
    defect, and the answer that came with it should not read as routine.
    """
    violations: list[str] = []

    if not mutating and before.fingerprint != after.fingerprint:
        violations.append(f"{tool} is declared read-only but the store changed while it ran")

    known = (before.researcher_ids | after.researcher_ids, before.paper_ids | after.paper_ids)
    bounded = _bound(result)
    invented = sorted(_ungrounded(bounded, known))
    if invented:
        violations.append(f"{tool} returned identifier(s) the store does not hold: {invented[:5]}")

    if violations:
        bounded = {**bounded, "integrity_violation": violations}
    return bounded, violations


def _bound(value: Any, depth: int = 0) -> Any:
    """Truncate every list in a payload, however deeply a handler nested it."""
    if depth > 4:
        return value
    if isinstance(value, list):
        trimmed = [_bound(item, depth + 1) for item in value[:MAX_RESULT_ROWS]]
        return trimmed
    if isinstance(value, dict):
        bounded = {key: _bound(item, depth + 1) for key, item in value.items()}
        oversized = [
            key
            for key, item in value.items()
            if isinstance(item, list) and len(item) > MAX_RESULT_ROWS
        ]
        if oversized:
            bounded["truncated"] = {key: len(value[key]) for key in oversized}
        return bounded
    return value


def _ungrounded(value: Any, known: tuple[frozenset[str], frozenset[str]], depth: int = 0) -> set[str]:
    """Ids in a result that the store holds neither before nor after the call."""
    researchers, papers = known
    found: set[str] = set()
    if depth > 4:
        return found
    if isinstance(value, list):
        for item in value:
            found |= _ungrounded(item, known, depth + 1)
        return found
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "researcher_id" and isinstance(item, str) and item not in researchers:
                found.add(item)
            elif key == "paper_id" and isinstance(item, str) and item not in papers:
                found.add(item)
            else:
                found |= _ungrounded(item, known, depth + 1)
    return found


# --------------------------------------------------------------------------------------
# The audit log
# --------------------------------------------------------------------------------------


def record(
    services,
    *,
    tool: str,
    args: dict[str, Any],
    mutating: bool,
    confirmed: bool,
    outcome: str,
    store_changed: bool,
    detail: str = "",
    violations: Iterable[str] = (),
) -> None:
    """Append one line to `data/tool_audit.jsonl`. Never raises: an audit failure must
    not become the reason a question goes unanswered, but it is reported to stderr."""
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": tool,
        "arguments": _summarize(args),
        "mutating": mutating,
        "confirmed": confirmed,
        "outcome": outcome,  # ok | refused | cancelled | error
        "store_changed": store_changed,
    }
    if detail:
        entry["detail"] = detail[:400]
    violations = list(violations)
    if violations:
        entry["integrity_violation"] = violations

    path = services.settings.tool_audit_path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
    except OSError as exc:  # pragma: no cover - depends on the filesystem
        import sys

        print(f"warning: could not write the tool audit log: {exc}", file=sys.stderr)


def _summarize(args: dict[str, Any]) -> dict[str, Any]:
    """Arguments as logged: whole, but never long enough to bloat the file."""
    return {key: (value[:200] if isinstance(value, str) else value) for key, value in args.items()}


def read_audit(services, limit: int = 20) -> list[dict[str, Any]]:
    """The most recent audit entries, newest last. Used by `tracker audit --tools`."""
    path = services.settings.tool_audit_path
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries[-limit:]


__all__ = [
    "MAX_RESULT_ROWS",
    "Refusal",
    "StoreState",
    "check_arguments",
    "check_result",
    "read_audit",
    "record",
    "snapshot_store",
]
