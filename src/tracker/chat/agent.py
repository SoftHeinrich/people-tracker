"""The conversation loop.

A turn is: send the transcript, run whatever tools the model asks for, send the results
back, repeat until it answers in prose. The loop is bounded — a model that keeps calling
tools without concluding is stopped rather than left to spend the account.

Nothing here decides what the tools may do; `tools.MUTATING` and the `confirm` callback
own that. The agent's own contribution to safety is that it cannot answer from anywhere
but a tool result, because it has no other access to the store.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..llm import LLMClient, LLMUnavailable, Message, ToolResult, build_client
from ..pull.pipeline import PullServices
from .context import build_system_prompt
from .tools import TOOLS, ToolContext, execute

MAX_TOKENS = 4096
MAX_TOOL_ROUNDS = 8


@dataclass(slots=True)
class Event:
    """Something worth showing the user as the turn unfolds."""

    kind: str  # text | tool_call | tool_result | notice
    text: str = ""
    name: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


#: Kept as an alias so callers do not have to know where the failure came from.
ChatUnavailable = LLMUnavailable


@dataclass(slots=True)
class ChatAgent:
    services: PullServices
    settings: Settings
    client: LLMClient | None = None
    confirm: Callable[[str, dict[str, Any]], bool] = lambda name, args: True
    #: Called the moment a tool reports progress. Without it the notices only surface
    #: once the tool returns, which for a pull is exactly when they stop being useful.
    on_notice: Callable[[str], None] | None = None
    messages: list[Message] = field(default_factory=list)
    system_prompt: str | None = None

    def __post_init__(self) -> None:
        if self.client is None:
            self.client = build_client(self.settings)
        if self.system_prompt is None:
            self.system_prompt = build_system_prompt(self.services, self.settings)

    @property
    def model(self) -> str:
        return f"{self.client.provider}/{self.client.model}"

    def refresh_context(self) -> None:
        """Re-read the store into the system prompt after something changed it."""
        self.system_prompt = build_system_prompt(self.services, self.settings)

    # -- one user turn ----------------------------------------------------------

    def send(self, user_text: str) -> Iterator[Event]:
        """Run one turn, yielding events as they happen."""
        from .tools import MUTATING

        self.messages.append(Message(role="user", text=user_text))
        mutated = False

        for _ in range(MAX_TOOL_ROUNDS):
            completion = self._call()
            self.messages.append(
                Message(role="assistant", text=completion.text, tool_calls=list(completion.tool_calls))
            )

            if completion.text:
                yield Event(kind="text", text=completion.text)

            if not completion.tool_calls:
                if mutated:
                    self.refresh_context()
                return

            results: list[ToolResult] = []
            for call in completion.tool_calls:
                yield Event(kind="tool_call", name=call.name, payload=call.arguments)

                reporter = _Reporter(self.on_notice)
                context = ToolContext(services=self.services, confirm=self.confirm, report=reporter)
                result = execute(call.name, call.arguments, context)
                if self.on_notice is None:
                    # With a live sink the caller has already seen these; replaying them
                    # here would print every progress line twice.
                    for line in reporter.lines:
                        yield Event(kind="notice", text=line)

                if call.name in MUTATING and not result.get("cancelled") and not result.get("error"):
                    mutated = True

                yield Event(kind="tool_result", name=call.name, payload=result)
                results.append(
                    ToolResult(id=call.id, name=call.name, content=json.dumps(result, default=str)[:20000])
                )

            self.messages.append(Message(role="tool", tool_results=results))

        yield Event(
            kind="notice",
            text=f"Stopped after {MAX_TOOL_ROUNDS} rounds of tool calls without a final answer.",
        )

    # -- transport --------------------------------------------------------------

    def _call(self):
        return self.client.complete(
            system=self.system_prompt or "",
            messages=self.messages,
            tools=TOOLS,
            max_tokens=MAX_TOKENS,
        )


class _Reporter:
    """Collects progress lines a tool emits, and forwards them live if asked to."""

    def __init__(self, sink: Callable[[str], None] | None = None) -> None:
        self.lines: list[str] = []
        self._sink = sink

    def __call__(self, message: str) -> None:
        self.lines.append(message)
        if self._sink is not None:
            self._sink(message)
