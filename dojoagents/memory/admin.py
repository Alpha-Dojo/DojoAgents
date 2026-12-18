"""Local personal administration shared by CLI and Dashboard."""

from time import time

from dojoagents.sessions.models import SessionListQuery

from .interfaces.layers import HarnessMemoryProvider
from .interfaces.contracts import KnowledgeReview, RunContext
from .jobs import ScopedWorker, scope_for
from .reader import KnowledgeReader
from .telemetry import memory_call, MemoryRef, bind_activity
from .manager import MemoryManager
from .interfaces.store import MemoryFeedback
from .interfaces.store import ChangeSet, Conflict, MemoryStore, digest


class MemoryAdmin:
    """Account-scoped administration independent of scheduler ownership."""

    def __init__(self, store: MemoryStore, scope, policy, config):
        self.store, self.scope, self.policy = store, scope, policy
        self.namespace = digest([policy.harness_id, policy.policy_version])
        self.reader = KnowledgeReader(store, policy, config)

    def _command(self, command):
        return memory_call(
            "command",
            command=command,
            tenant_id=self.scope.tenant,
            user_id=self.scope.owner,
            project_id=self.scope.project,
            harness_id=self.policy.harness_id,
            policy_version=self.policy.policy_version,
        )

    async def list(self):
        with self._command("list") as metric:
            rows = await self._list()
            metric["count"] = len(rows)
            return rows

    async def _list(self):
        pin = await self.reader.open_snapshot(self.scope, "presentation")
        return await self.reader.select(pin, automatic=False, budget=float("inf"))

    async def knowledge(self, purpose):
        with self._command("knowledge") as metric:
            metric["branch"] = "rsi"
            result = await self._knowledge(purpose)
            if result is None:
                metric.update(status="skipped", reason="unavailable")
            else:
                metric["count"] = len(result)
            return result

    async def _knowledge(self, purpose):
        factory = self.policy.current_items
        if factory is None:
            return None
        items = factory(self.scope)
        if not isinstance(items, KnowledgeReview):
            return None
        context = RunContext(
            self.scope.tenant,
            self.scope.owner,
            self.scope.project,
            "local-admin",
            self.policy.harness_id,
            "inspect",
            purpose,
            time(),
        )
        return await items.inspect(context)

    async def change(self, asset, revision, operation, value=None):
        with self._command("forget" if value is None else "correct") as metric:
            with bind_activity(harness_id=self.policy.harness_id, policy_version=self.policy.policy_version):
                receipt = await self._change(asset, revision, operation, value, metric)
            metric.update(items=(MemoryRef(asset, revision),), epoch=receipt["epoch"])
            return receipt

    async def _change(self, asset, revision, operation, value, metric):
        if not asset or not revision or not operation:
            raise ValueError("expected asset, revision and operation")
        store = self.store
        base = await store.snapshot(self.scope)
        key = "admin-" + digest([self.namespace, operation])
        request = digest([asset, revision, value])
        existing = await store.operation(base, key)
        if existing:
            if existing.get("request") != request:
                raise Conflict("operation reused")
            metric.update(status="skipped", reason="replay")
            return existing
        if await store.current(base, asset) != revision:
            raise Conflict("revision changed")
        row = await store.read(base, revision)
        if (row["harness"], row["version"], row["branch"], row["layer"], row["purpose"]) != (
            self.policy.harness_id,
            self.policy.policy_version,
            "user",
            "L2",
            "presentation",
        ):
            raise PermissionError("not a personal preference")
        now = time()
        feedback = MemoryFeedback(key, asset, revision, now)
        if value is None:
            change = ChangeSet(revoke=asset, request=request)
        else:
            if isinstance(self.policy.user, HarnessMemoryProvider):
                value = self.policy.user.correct(row, value)
            elif not isinstance(value, str) or not value.strip():
                raise ValueError("empty correction")
            change = ChangeSet(revisions=(dict(row, value=value, known=now, verified_at=now, author=self.scope.owner, correction=key),), request=request)
        return await MemoryManager.publish_update(store, base, feedback, change)


class PersonalMemory(MemoryAdmin):
    def __init__(self, worker, principal):
        if not isinstance(worker, ScopedWorker):
            raise ValueError("memory administration belongs to the host")
        super().__init__(worker.store, scope_for(principal), worker.policy, worker.config)
        self.worker, self.principal = worker, principal

    async def consume(self, *, scheduled=False):
        with self._command("consume") as metric:
            if scheduled:
                metric["origin"] = "scheduler"
            result = await self._consume()
            metric["count"] = result["consumed"]
            return result

    async def _consume(self):
        cursor = None
        count = 0
        while True:
            page = await self.worker.service.list_sessions(self.principal, SessionListQuery(cursor=cursor))
            for session in page.items:
                if session.harness_id == self.worker.policy.harness_id:
                    count += await self.worker.sync_pending(self.principal, session.session_id)
            cursor = page.next_cursor
            if not cursor:
                state = await self.store.snapshot(self.scope)
                pending = await self.store.pending(state, self.namespace)
                return {"consumed": count, "pending": len(pending)}
