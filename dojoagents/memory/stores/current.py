"""Single-user current knowledge. No release heads, previous bodies or personal recall."""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from time import time

import portalocker

from dojoagents.utils.async_runtime import run_sync_bounded

from ..interfaces.contracts import Candidate, ItemRef, Lookup
from ..telemetry import memory_call, context_fields, MemoryRef
from .local_store import LocalMemoryStore, _path, _write
from ..interfaces.store import Conflict, digest


class LocalCurrentItems:
    """Bind to a trusted local scope. Host authorization is checked on each operation."""

    def __init__(self, store: LocalMemoryStore, scope, authorize):
        self.store, self.scope, self.authorize = store, scope, authorize

    def _require(self, context, operation):
        if (
            context.scope != self.scope
            or not context.run_id
            or not context.harness
            or not context.phase
            or not context.purpose
            or not 0 <= context.as_of <= time()
            or self.authorize(context, operation) is not True
        ):
            raise PermissionError("knowledge operation denied")

    def _transaction(self, context, operation, fn, write=False):
        self._require(context, operation)
        root = self.store._directory(self.scope)
        with portalocker.Lock(str(_path(root, "write.lock")), timeout=10):
            self._require(context, operation)
            path = _path(root, "knowledge.json")
            state = json.loads(path.read_bytes()) if path.exists() else {"items": {}, "denied": []}
            for key, row in state["items"].items():
                candidate = Candidate(row["key"], row["body"], row["kind"], row["expires"])
                if key != digest([row["harness"], row["purpose"], row["kind"], row["key"]]) or digest(asdict(candidate)) != row["hash"]:
                    raise Conflict("corrupt current knowledge item")
            result = fn(state)
            if write:
                _write(path, state)
            return result

    @staticmethod
    def _visible(context, row):
        return (row["harness"], row["purpose"]) == (context.harness, context.purpose)

    def _status(self, context, row):
        if not row or not self._visible(context, row) or row["status"] != "ACTIVE" or context.run_id in row["runs"]:
            return "denied"
        if row["active_at"] > context.as_of:
            return "not_yet_active"
        if row["expires"] is not None and row["expires"] <= time():
            return "expired"
        return "valid"

    async def submit(self, context, sources, layer, candidate, *, expected=None):
        if not sources or layer not in ("L1", "L2") or not candidate.key or not candidate.value:
            raise ValueError("incomplete proposal")
        if candidate.expires is not None and (not math.isfinite(candidate.expires) or candidate.expires <= time()):
            raise ValueError("expired proposal")
        origins = {}
        for source in sources:
            if (
                source.scope != self.scope
                or not source.grant_ref
                or not source.source_id
                or not source.source_hash
                or source.source_kind not in ("licensed_tool", "licensed_evidence")
            ):
                raise PermissionError("independently licensed references required")
            origin = digest([source.source_kind, source.source_id])
            origins[origin] = asdict(source)
        key = digest([context.harness, context.purpose, candidate.category, candidate.key])
        fingerprint = digest(asdict(candidate))
        ref = ItemRef(self.scope, key, fingerprint)

        def submit(state):
            if set(origins).intersection(state["denied"]):
                raise PermissionError("source revoked")
            row = state["items"].get(key)
            if row and row["hash"] == fingerprint:
                if any(k in row["origins"] and row["origins"][k] != v for k, v in origins.items()):
                    raise Conflict("source changed, re-evaluate first")
                row["origins"].update(origins)
                row["layers"] = sorted(set(row["layers"]) | {layer})
                if context.run_id not in row["runs"]:
                    row["runs"].append(context.run_id)
                return ref
            if expected != (ItemRef(self.scope, key, row["hash"]) if row else None):
                raise Conflict("current item changed")
            state["items"][key] = dict(
                harness=context.harness,
                purpose=context.purpose,
                key=candidate.key,
                kind=candidate.category,
                body=candidate.value,
                hash=fingerprint,
                status="PENDING",
                origins=origins,
                layers=[layer],
                runs=[context.run_id],
                expires=candidate.expires,
            )
            return ref

        return await run_sync_bounded(self._transaction, context, "submit", submit, True)

    async def review(self, context, ref, *, activate):
        if type(activate) is not bool:
            raise ValueError("explicit review decision required")

        def review(state):
            row = state["items"].get(ref.knowledge_id)
            if ref.scope != self.scope or not row or not self._visible(context, row):
                raise PermissionError("inaccessible item")
            if row["hash"] != ref.content_sha256:
                raise Conflict("review target changed")
            if activate and row["expires"] is not None and row["expires"] <= time():
                raise PermissionError("expired item")
            if activate and (set(row["origins"]).intersection(state["denied"]) or context.run_id in row["runs"]):
                raise PermissionError("review blocked")
            status = "ACTIVE" if activate else "DISABLED"
            if row["status"] != status:
                row.update(status=status, active_at=time())

        with memory_call("activate" if activate else "disable", branch="rsi", **context_fields(context), run_id=context.run_id, purpose=context.purpose) as metric:
            await run_sync_bounded(self._transaction, context, "activate" if activate else "disable", review, True)
            metric["items"] = (MemoryRef(ref.knowledge_id, ref.content_sha256),)

    async def revoke_source(self, context, source):
        if source.scope != self.scope:
            raise PermissionError("scope mismatch")

        def revoke(state):
            origin = digest([source.source_kind, source.source_id])
            if origin not in state["denied"]:
                state["denied"].append(origin)
            for row in state["items"].values():
                if origin in row["origins"]:
                    row["status"] = "DISABLED"

        with memory_call("revoke_source", branch="rsi", **context_fields(context), run_id=context.run_id, purpose=context.purpose):
            await run_sync_bounded(self._transaction, context, "revoke", revoke, True)

    async def lookup(self, context, query):
        def lookup(state):
            matches = []
            limits = set()
            for key, row in state["items"].items():
                if not self._visible(context, row) or row["kind"] != query:
                    continue
                status = self._status(context, row)
                if status == "valid":
                    matches.append((ItemRef(self.scope, key, row["hash"]), row["body"]))
                elif status != "denied":
                    limits.add(status)
            return Lookup(tuple(matches), tuple(sorted(limits)))

        return await run_sync_bounded(self._transaction, context, "read", lookup)

    async def validate_use(self, context, refs):
        def validate(state):
            for ref in refs:
                row = state["items"].get(ref.knowledge_id)
                if ref.scope != self.scope or not row or not self._visible(context, row):
                    return "denied"
                if row["hash"] != ref.content_sha256:
                    return "changed"
                status = self._status(context, row)
                if status != "valid":
                    return status
            return "valid"

        try:
            return await run_sync_bounded(self._transaction, context, "read", validate)
        except PermissionError:
            return "denied"
        except Conflict:
            return "changed"

    async def inspect(self, context):
        def inspect(state):
            return [
                dict(
                    knowledge_id=key,
                    content_sha256=row["hash"],
                    kind=row["kind"],
                    layers=row["layers"],
                    status=row["status"],
                    sources=[s["source_id"] for s in row["origins"].values()],
                    body=row["body"],
                )
                for key, row in state["items"].items()
                if self._visible(context, row)
            ]

        return await run_sync_bounded(self._transaction, context, "inspect", inspect)
