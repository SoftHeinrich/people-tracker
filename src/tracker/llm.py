"""One model interface, two providers.

Three places in this tool ask a model something: identity ranking, paper verification and
the chat front end. All three want the same shape — a system prompt, a transcript, a set
of tools, and back either prose or tool calls — so that shape lives here once, and the
provider differences (block lists versus message fields, JSON strings versus objects,
`max_tokens` versus `max_completion_tokens`) stay inside the two adapters.

The transcript is provider-neutral: `Message` objects that each adapter converts on the
way out. That is what lets the chat loop, the verifier and the tests share one path.

The OpenAI adapter speaks `/v1/responses`, not `/v1/chat/completions`: the reasoning
models this tool defaults to refuse function tools on the older endpoint unless reasoning
is turned off entirely, and turning reasoning off is exactly wrong for a verification
agent whose whole job is judging thin evidence.

OpenAI is the driver — `OPENAI_API_KEY`, or `OAI_KEY` as most shells here already export
it. Anthropic stays a first-class alternative behind `TRACKER_LLM_PROVIDER=anthropic`;
nothing above this module knows which one answered.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .config import Settings

Role = Literal["user", "assistant", "tool"]


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class ToolResult:
    id: str
    name: str
    content: str


@dataclass(slots=True)
class Message:
    """One turn of the transcript, in a form both providers can render."""

    role: Role
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)


@dataclass(slots=True)
class Completion:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: Any = None


class LLMUnavailable(RuntimeError):
    """No model configured, or the provider could not be reached.

    `cause` carries the provider exception's class name, because callers distinguish a
    dead connection or a bad key (stop asking) from one malformed answer (retry, then
    quarantine that batch).
    """

    def __init__(self, message: str, *, cause: str = "") -> None:
        super().__init__(message)
        self.cause = cause


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        force_tool: str | None = None,
        max_tokens: int = 4096,
    ) -> Completion: ...


# --------------------------------------------------------------------------------------
# Anthropic
# --------------------------------------------------------------------------------------


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, api_key: str, model: str, client: Any | None = None) -> None:
        self.model = model
        if client is not None:
            self._client = client
            return
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise LLMUnavailable(f"anthropic SDK not installed: {exc}") from exc
        self._client = anthropic.Anthropic(api_key=api_key)

    def complete(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        force_tool: str | None = None,
        max_tokens: int = 4096,
    ) -> Completion:
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [block for message in messages for block in self._render(message)],
        }
        if tools:
            request["tools"] = tools
            if force_tool:
                request["tool_choice"] = {"type": "tool", "name": force_tool}

        try:
            response = self._client.messages.create(**request)
        except Exception as exc:  # noqa: BLE001 - normalized for the caller
            raise LLMUnavailable(f"{type(exc).__name__}: {exc}", cause=type(exc).__name__) from exc

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in getattr(response, "content", []):
            kind = getattr(block, "type", None)
            if kind == "text":
                text_parts.append(block.text)
            elif kind == "tool_use":
                calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {})))
        return Completion(text="\n".join(text_parts).strip(), tool_calls=calls, raw=response)

    @staticmethod
    def _render(message: Message) -> list[dict[str, Any]]:
        if message.role == "tool":
            return [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": result.id, "content": result.content}
                        for result in message.tool_results
                    ],
                }
            ]
        if message.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if message.text:
                blocks.append({"type": "text", "text": message.text})
            blocks.extend(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
                for call in message.tool_calls
            )
            return [{"role": "assistant", "content": blocks}] if blocks else []
        return [{"role": "user", "content": message.text}]


# --------------------------------------------------------------------------------------
# OpenAI
# --------------------------------------------------------------------------------------


class OpenAIClient:
    provider = "openai"

    def __init__(self, api_key: str, model: str, client: Any | None = None, service_tier: str = "") -> None:
        self.model = model
        #: 'flex' trades latency for price, which suits batched verification; empty means
        #: "whatever the account defaults to".
        self.service_tier = service_tier
        if client is not None:
            self._client = client
            return
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise LLMUnavailable(f"openai SDK not installed: {exc}") from exc
        self._client = OpenAI(api_key=api_key)

    def complete(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        force_tool: str | None = None,
        max_tokens: int = 4096,
    ) -> Completion:
        request: dict[str, Any] = {
            "model": self.model,
            "instructions": system,
            "input": [rendered for message in messages for rendered in self._render(message)],
            "max_output_tokens": max_tokens,
        }
        if self.service_tier:
            request["service_tier"] = self.service_tier
        if tools:
            request["tools"] = [self._render_tool(tool) for tool in tools]
            request["tool_choice"] = {"type": "function", "name": force_tool} if force_tool else "auto"

        try:
            response = self._client.responses.create(**request)
        except Exception as exc:  # noqa: BLE001 - normalized for the caller
            raise LLMUnavailable(f"{type(exc).__name__}: {exc}", cause=type(exc).__name__) from exc

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for item in getattr(response, "output", []) or []:
            kind = getattr(item, "type", None)
            if kind == "function_call":
                # `call_id` is what a result must be addressed to; `id` identifies the item.
                calls.append(
                    ToolCall(
                        id=getattr(item, "call_id", None) or getattr(item, "id", ""),
                        name=item.name,
                        arguments=_loads(item.arguments),
                    )
                )
            elif kind == "message":
                text_parts.extend(
                    block.text for block in (getattr(item, "content", None) or []) if getattr(block, "text", None)
                )
        return Completion(text="\n".join(text_parts).strip(), tool_calls=calls, raw=response)

    @staticmethod
    def _render_tool(tool: dict[str, Any]) -> dict[str, Any]:
        """Our tools are declared in Anthropic's shape; the Responses API flattens it."""
        return {
            "type": "function",
            "name": tool["name"],
            "description": tool.get("description", ""),
            "parameters": tool["input_schema"],
        }

    @staticmethod
    def _render(message: Message) -> list[dict[str, Any]]:
        """One transcript turn as Responses input items.

        A tool call and its result are separate top-level items here, addressed to each
        other by `call_id` — not fields hanging off an assistant message as in the
        Chat Completions shape.
        """
        if message.role == "tool":
            return [
                {"type": "function_call_output", "call_id": result.id, "output": result.content}
                for result in message.tool_results
            ]
        if message.role == "assistant":
            items: list[dict[str, Any]] = []
            if message.text:
                items.append({"role": "assistant", "content": message.text})
            items.extend(
                {
                    "type": "function_call",
                    "call_id": call.id,
                    "name": call.name,
                    "arguments": json.dumps(call.arguments),
                }
                for call in message.tool_calls
            )
            return items
        return [{"role": "user", "content": message.text}]


def _loads(arguments: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not arguments:
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


# --------------------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------------------

DEFAULT_MODELS = {"anthropic": "claude-sonnet-5", "openai": "gpt-5.6-terra"}

#: OpenAI drives by default: `OAI_KEY` is what the shells around this tool already export,
#: and picking the same provider every time keeps verdicts comparable between runs.
#: `TRACKER_LLM_PROVIDER=anthropic` overrides it.
DEFAULT_PROVIDER = "openai"


def resolve_provider(settings: Settings) -> str:
    """Which provider to use: the configured one, else OpenAI, else whatever has a key."""
    configured = (settings.llm_provider or "auto").lower()
    if configured in ("anthropic", "openai"):
        return configured
    if settings.openai_api_key:
        return DEFAULT_PROVIDER
    if settings.anthropic_api_key:
        return "anthropic"
    raise LLMUnavailable(
        "no model key found. Set OPENAI_API_KEY / OAI_KEY, or ANTHROPIC_API_KEY for Claude."
    )


def model_for(settings: Settings, provider: str | None = None) -> str:
    provider = provider or resolve_provider(settings)
    return settings.model or DEFAULT_MODELS[provider]


def build_client(settings: Settings, *, client: Any | None = None) -> LLMClient:
    """The client the whole tool uses. `client` injects a stub in tests."""
    provider = resolve_provider(settings)
    model = model_for(settings, provider)
    if provider == "openai":
        key = settings.openai_api_key or ""
        if not key and client is None:
            raise LLMUnavailable("OPENAI_API_KEY / OAI_KEY is not set")
        return OpenAIClient(api_key=key, model=model, client=client, service_tier=settings.openai_service_tier)

    key = settings.anthropic_api_key or ""
    if not key and client is None:
        raise LLMUnavailable("ANTHROPIC_API_KEY is not set")
    return AnthropicClient(api_key=key, model=model, client=client)


def has_key(settings: Settings) -> bool:
    """Can any model be reached at all? Decides whether verification is even offered."""
    if (settings.llm_provider or "auto").lower() == "openai":
        return bool(settings.openai_api_key)
    if (settings.llm_provider or "auto").lower() == "anthropic":
        return bool(settings.anthropic_api_key)
    return bool(settings.openai_api_key or settings.anthropic_api_key)


def describe(settings: Settings) -> str:
    """'openai/gpt-5', or a plain statement that nothing is configured.

    Used where a model is named rather than called — the `checked_by` field on a
    verification, the status line, the chat's system prompt — so it must never raise.
    """
    try:
        provider = resolve_provider(settings)
    except LLMUnavailable:
        return settings.model or "(no model key)"
    return f"{provider}/{model_for(settings, provider)}"
