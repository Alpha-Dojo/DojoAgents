"""Framework-neutral telemetry hooks.

DojoAgents is a public framework and must not carry project-specific storage
semantics. This module lets a host application (e.g. dojoagent-service) observe
LLM calls, tools, memory, Skills and run boundaries via *neutral* events, then decide for
itself how to persist them (usage tables, run-timing rows, a trace backend).

Design constraints (mirrors OpenTelemetry GenAI semantic-convention guidance):

* Events are plain frozen dataclasses — no storage schema, no field names that
  leak the host's column names.
* ``emit`` is synchronous and never awaits: observability must not perturb the
  run path. Every hook is wrapped in try/except so a broken sink only logs a
  warning, never fails the request.
* Hooks are registered process-wide via :func:`register`; the registry is a
  module-level list so registration is one line at app startup.

Timing values are monotonic-clock based (``time.perf_counter``) where the caller
has them; wall-clock fallbacks are documented per field.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import time
from uuid import uuid4
from typing import Any, Mapping, Protocol

LOGGER = logging.getLogger("dojoagents.telemetry")

# Correlation id for events emitted deep inside the framework (e.g. the tool
# executor, which has no run parameter). The host run loop binds it once per
# run; asyncio tasks spawned inside that run inherit it automatically. This is
# process-local context propagation — the observability equivalent of an OTel
# span context — not a data channel into persistence.
_ACTIVE_RUN_ID: ContextVar[str] = ContextVar("dojoagents_active_run_id", default="")


class bind_run_id:
    """Bind the emitting run id for the enclosing context (run loop scope)."""

    __slots__ = ("_token",)

    def __init__(self, run_id: str) -> None:
        self._token = _ACTIVE_RUN_ID.set(run_id or "")

    def unbind(self) -> None:
        _ACTIVE_RUN_ID.reset(self._token)

    def __enter__(self) -> "bind_run_id":
        return self

    def __exit__(self, *exc: object) -> None:
        self.unbind()


def current_run_id() -> str:
    return _ACTIVE_RUN_ID.get()


@dataclass(frozen=True)
class LLMCallEvent:
    """One completed LLM invocation, emitted once per model call."""

    run_id: str
    model: str
    provider: str
    started_at: float | None = None
    request_ms: int = 0
    # Time to first chunk (reasoning included) / first content chunk / decode
    # window. None means "not measurable on this provider or path".
    ttft_ms: int | None = None
    ttfc_ms: int | None = None
    decode_ms: int | None = None
    usage: Mapping[str, int] | None = None
    status: str = "succeeded"
    error_code: str | None = None
    invocation_id: str = ""
    native_search: Mapping[str, int | bool | None] | None = None


@dataclass(frozen=True)
class LLMRequestEvent:
    """HTTP attempt/retry/final outcome, independent of log-level filtering."""

    run_id: str
    provider: str
    model: str
    event: str
    attempt: int
    outcome: str = ""
    elapsed_ms: float = 0
    invocation_id: str = ""


@dataclass(frozen=True)
class ToolCallEvent:
    """One completed tool invocation."""

    run_id: str
    tool_name: str
    call_id: str
    latency_ms: int = 0
    ok: bool = True
    # Optional per-tool internal spans (HTTP / DB / postprocess). Neutral dicts,
    # shape owned by the host.
    spans: tuple[Mapping[str, Any], ...] = ()
    # Aggregate sub-step breakdown (wait/handler/postprocess/total) alongside
    # ``spans``. Neutral mapping; None when the framework did not measure it.
    timing: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class RunEvent:
    """Run lifecycle boundary."""

    run_id: str
    session_id: str
    status: str = "succeeded"
    latency_ms: int = 0


@dataclass(frozen=True)
class MemoryRef:
    """Stable semantic asset and exact revision, never the content."""

    asset_id: str
    revision_id: str


@dataclass(frozen=True)
class SkillRef:
    skill_id: str
    version_id: str = ""
    binding_id: str = ""
    resource_id: str = ""
    producer_harness_id: str = ""


@dataclass(frozen=True, kw_only=True)
class _Activity:
    operation: str
    event_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=time)
    latency_ms: float = 0
    run_id: str = field(default_factory=current_run_id)
    session_id: str = ""
    turn_id: str = ""
    invocation_id: str = ""
    call_id: str = ""
    job_id: str = ""
    tenant_id: str = ""
    user_id: str = ""
    project_id: str = ""
    harness_id: str = ""
    phase: str = ""
    purpose: str = ""
    policy_version: str = ""
    dispatch: str = ""
    origin: str = ""
    status: str = "succeeded"
    reason: str = ""
    error_code: str | None = None
    count: int = 0
    input_count: int | None = None
    size_bytes: int | None = None
    command: str = ""
    branch: str = ""
    provider: str = ""
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryEvent(_Activity):
    """A memory operation or observation. Delivery does not imply relevance."""

    branch: str = "user"
    layer: str = ""
    generation: str = ""
    epoch: int | None = None
    indexed: bool | None = None
    budget: int | None = None
    items: tuple[MemoryRef, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SkillEvent(_Activity):
    """Catalog visibility, resource access, delivery or a lifecycle operation."""

    skills: tuple[SkillRef, ...] = ()


class MemoryTelemetryHook(Protocol):
    def on_memory_event(self, event: MemoryEvent) -> None: ...


class SkillTelemetryHook(Protocol):
    def on_skill_event(self, event: SkillEvent) -> None: ...


class TelemetryHook(Protocol):
    """Contract a host implements to receive framework events."""

    def on_llm_call_end(self, event: LLMCallEvent) -> None: ...

    def on_tool_call_end(self, event: ToolCallEvent) -> None: ...

    def on_run_end(self, event: RunEvent) -> None: ...


Hook = TelemetryHook | MemoryTelemetryHook | SkillTelemetryHook
_HOOKS: list[Hook] = []
_CALLBACKS = {
    LLMRequestEvent: "on_llm_request",
    LLMCallEvent: "on_llm_call_end",
    ToolCallEvent: "on_tool_call_end",
    RunEvent: "on_run_end",
    MemoryEvent: "on_memory_event",
    SkillEvent: "on_skill_event",
}


def has_activity_hooks() -> bool:
    """Old LLM-only sinks should not enable per-run memory tracking."""
    return bool(_ACTIVITY_HOOKS)


_ACTIVITY_HOOKS: set[int] = set()


def register(hook: Hook) -> None:
    """Add a hook. Idempotent per instance; safe to call once at startup."""
    if hook not in _HOOKS:
        _HOOKS.append(hook)
        try:
            if callable(getattr(hook, "on_memory_event", None)) or callable(getattr(hook, "on_skill_event", None)):
                _ACTIVITY_HOOKS.add(id(hook))
        except Exception:
            LOGGER.warning("Cannot inspect activity hook %s", type(hook).__name__)


def unregister(hook: Hook) -> None:
    try:
        registered = _HOOKS.pop(_HOOKS.index(hook))
        _ACTIVITY_HOOKS.discard(id(registered))
    except ValueError:
        pass


def emit(event: object) -> None:
    """Fan an event out to every hook. Never raises."""
    if not _HOOKS:
        return
    method = _CALLBACKS.get(type(event))
    if not method:
        method = next((name for kind, name in _CALLBACKS.items() if isinstance(event, kind)), None)
    if not method:
        return
    for hook in tuple(_HOOKS):
        try:
            callback = getattr(hook, method, None)
            if callback is not None:
                callback(event)
        except Exception:
            # Sink errors can themselves contain sensitive application payloads.
            LOGGER.warning("telemetry hook %s failed for %s", type(hook).__name__, type(event).__name__)


def _reset_for_tests() -> None:
    _HOOKS.clear()
    _ACTIVITY_HOOKS.clear()
