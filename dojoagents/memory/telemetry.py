"""Content-free instrumentation shared by the framework and host-owned memory commands."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from time import perf_counter, time

from dojoagents.agent import telemetry
from dojoagents.agent.telemetry import MemoryEvent, MemoryRef, SkillEvent, SkillRef
from .interfaces.store import Conflict

_LOG = logging.getLogger("dojoagents.telemetry")
_scope = ContextVar("memory_metric_scope", default={})
_call = ContextVar("skill_tool_call", default="")


@dataclass
class _Delivery:
    projection: object | None = None
    # Only the hash is retained for matching tool results after presentation/truncation.
    reads: dict[str, tuple[str, SkillRef]] = field(default_factory=dict)


_delivery = ContextVar("memory_delivery", default=None)


@contextmanager
def bind_activity(**fields):
    token = _scope.set({**_scope.get(), **fields})
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def activity(event_type, operation, **fields):
    """Emit one end metric even on failure or cancellation. No raw args or exception messages."""
    if not telemetry.has_activity_hooks():
        yield fields
        return
    started = time()
    start = perf_counter()
    try:
        yield fields
    except BaseException as exc:
        if isinstance(exc, PermissionError):
            status = "denied"
        elif isinstance(exc, Conflict):
            status = "conflict"
        elif isinstance(exc, Exception):
            status = "failed"
        else:
            status = "cancelled"
        fields.update(status=status, error_code=type(exc).__name__)
        raise
    finally:
        try:
            data = {**_scope.get(), **fields}
            refs = data.get("items", data.get("skills"))
            if refs is not None:
                data.setdefault("count", len(refs))
            if data.get("status") in ("failed", "denied", "cancelled", "conflict"):
                data.pop("items", None)
                data.pop("skills", None)
                data["count"] = 0
            telemetry.emit(event_type(operation=operation, started_at=started, latency_ms=(perf_counter() - start) * 1000, **data))
        except Exception:
            _LOG.warning("Could not construct %s telemetry", event_type.__name__)


def memory_call(operation, **fields):
    return activity(MemoryEvent, operation, **fields)


def skill_call(operation, **fields):
    fields.setdefault("call_id", _call.get())
    return activity(SkillEvent, operation, **fields)


def memory_refs(rows):
    return tuple(MemoryRef(row["asset"], row["revision"]) for row in rows) if telemetry.has_activity_hooks() else ()


def skill_ref(entry, resource_id=""):
    if hasattr(entry, "skill_id"):
        return SkillRef(entry.skill_id, entry.version_id, entry.binding_id, resource_id, entry.producer_harness)
    # Static names can be derived from session names. Use a deterministic identifier instead.
    main = next((r for r in entry.resources if r.id == "main"), None)
    return SkillRef(sha256(entry.name.encode()).hexdigest(), main.sha256 if main else "", resource_id=resource_id)


def context_fields(context):
    return dict(tenant_id=context.tenant, user_id=context.actor, project_id=context.project, harness_id=context.harness, phase=context.phase)


@contextmanager
def observe_run(request, harness_id, turn_id, worker):
    if not telemetry.has_activity_hooks():
        yield
        return
    source = request.memory_source
    principal = request.principal
    state = _delivery.set(_Delivery())
    try:
        with bind_activity(
            origin="runtime",
            run_id=telemetry.current_run_id(),
            session_id=request.session_id,
            turn_id=turn_id,
            harness_id=harness_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            phase=source.stage if source else "objective",
            purpose=source.purpose if source else "",
            project_id=source.project if source else "",
            dispatch=getattr(getattr(worker, "config", None), "dispatch", "legacy"),
            policy_version=getattr(getattr(worker, "policy", None), "policy_version", ""),
        ):
            with memory_call("run"):
                yield
    finally:
        _delivery.reset(state)


@contextmanager
def bind_tool(call_id):
    token = _call.set(call_id)
    try:
        yield
    finally:
        _call.reset(token)


def remember_projection(projection):
    state = _delivery.get()
    if state is not None:
        state.projection = projection


def remember_read(content, ref):
    state = _delivery.get()
    call_id = _call.get()
    if state is not None and call_id and content:
        state.reads[call_id] = (sha256(content.encode()).hexdigest(), ref)
    return call_id


def model_response(messages, invocation_id):
    """Only count content present in the request that produced this response."""
    state = _delivery.get()
    if state is None:
        return
    try:
        projection = state.projection
        if projection and any(m.get("role") == "system" and projection.text in m.get("content", "") for m in messages):
            base = projection.pin.snapshot
            with memory_call(
                "delivered",
                layer="L3",
                items=memory_refs(projection.rows),
                generation=base.head,
                epoch=base.epoch,
                invocation_id=invocation_id,
                size_bytes=len(projection.text.encode()),
            ):
                pass
        for msg in messages:
            if msg.get("role") != "tool":
                continue
            call_id = msg.get("tool_call_id")
            read = state.reads.get(call_id)
            if read and isinstance(msg.get("content"), str) and read[0] == sha256(msg["content"].encode()).hexdigest():
                with skill_call("delivered", skills=(read[1],), call_id=call_id, invocation_id=invocation_id):
                    pass
    except Exception:
        _LOG.warning("Could not correlate memory delivery")
