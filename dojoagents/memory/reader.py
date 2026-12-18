"""Personal projections. A pin never overrides current revocation."""

from dataclasses import dataclass
from time import time
import json

from .telemetry import memory_call, memory_refs
from .interfaces.layers import L3Projector, MemoryItem, MemoryReadContext
from .interfaces.store import MemoryReader, Selection, Snapshot


@dataclass(frozen=True)
class RunPin:
    snapshot: Snapshot
    harness: str
    version: str
    purpose: str
    cutoff: float
    model: str


class KnowledgeReader:
    def __init__(self, store: MemoryReader, policy, config):
        self.store, self.policy, self.config = store, policy, config

    async def open_snapshot(self, scope, purpose, model="", cutoff=None, original=None):
        now = time()
        if original:
            if (original.snapshot.scope, original.purpose, original.harness, original.version, original.model) != (
                scope,
                purpose,
                self.policy.harness_id,
                self.policy.policy_version,
                model,
            ):
                raise PermissionError("pin mismatch")
            await self.validate(original)
            return original
        if cutoff is not None and not 0 <= cutoff <= now:
            raise ValueError("invalid cutoff")
        return RunPin(
            await self.store.snapshot(scope),
            self.policy.harness_id,
            self.policy.policy_version,
            purpose,
            now if cutoff is None else cutoff,
            model,
        )

    async def validate(self, pin, projection=()):
        if any(row.get("expires") is not None and row["expires"] <= time() for row in projection):
            raise PermissionError("memory expired")
        current = await self.store.snapshot(pin.snapshot.scope)
        if current.epoch != pin.snapshot.epoch or (pin.harness, pin.version) != (self.policy.harness_id, self.policy.policy_version):
            raise PermissionError("memory access changed")
        if current.head != pin.snapshot.head:
            for row in projection:
                if await self.store.current(current, row["asset"]) != await self.store.current(pin.snapshot, row["asset"]):
                    raise PermissionError("selected memory was superseded")

    async def select(self, pin, *, budget=1024, automatic=True, phase="private"):
        scope = pin.snapshot.scope
        with memory_call(
            "select" if automatic else "inspect",
            layer="L2",
            phase=phase,
            purpose=pin.purpose,
            tenant_id=scope.tenant,
            user_id=scope.owner,
            project_id=scope.project,
            harness_id=pin.harness,
            policy_version=pin.version,
            generation=pin.snapshot.head,
            epoch=pin.snapshot.epoch,
            indexed=self.config.indexed,
            budget=budget if automatic else None,
        ) as metric:
            if phase != "private" or (automatic and not self.config.recall):
                metric.update(status="skipped", reason="phase" if phase != "private" else "recall_disabled")
                return ()
            return await self._select(pin, budget, automatic, phase, metric)

    async def _select(self, pin, budget, automatic, phase, metric):
        await self.validate(pin)
        rows = []
        query = Selection(pin.harness, pin.version, pin.purpose)
        for ref in await self.store.search(pin.snapshot, query, indexed=self.config.indexed):
            while ref:
                item = await self.store.read(pin.snapshot, ref)
                if item["layer"] != "L2" or item["branch"] != "user" or (item["harness"], item["version"], item["purpose"]) != (pin.harness, pin.version, pin.purpose):
                    break
                if item["known"] > pin.cutoff or item.get("verified_at", item["known"]) > pin.cutoff:
                    ref = item["previous"]
                    continue
                if item["category"] == "holdings" and not self.config.holdings:
                    break
                if item.get("expires") is not None and item["expires"] <= max(time(), pin.cutoff):
                    break
                if item.get("status", "active") == "active":
                    rows.append(dict(item, revision=ref))
                break
        allowed = {row["revision"]: row for row in rows}
        refs = tuple(allowed)
        if automatic and isinstance(self.policy.user, L3Projector):
            context = MemoryReadContext(pin.snapshot.scope, pin.purpose, phase, pin.cutoff, budget)
            items = tuple(
                MemoryItem(
                    row["revision"],
                    row["category"],
                    row["key"],
                    row["value"],
                    tuple(row["dependencies"]),
                    row["known"],
                    row.get("verified_at", row["known"]),
                    row.get("status", "active"),
                    row.get("previous"),
                )
                for row in rows
            )
            refs = await self.policy.user.project(context, items)
        selected = []
        for ref in dict.fromkeys(refs):
            if ref not in allowed:
                raise PermissionError("provider selected an unauthorized revision")
            row = allowed[ref]
            # Conservative UTF-8 upper bound, only entire entries are injected.
            cost = len(json.dumps([row["key"], row["value"]], ensure_ascii=False).encode()) + 2
            if cost <= budget:
                selected.append(row)
                budget -= cost
        await self.validate(pin, selected)
        metric.update(input_count=len(allowed), items=memory_refs(selected))
        if len(selected) < len(set(refs)):
            metric["reason"] = "budget"
        elif not selected:
            metric["reason"] = "filtered" if allowed else "empty"
        return tuple(selected)
