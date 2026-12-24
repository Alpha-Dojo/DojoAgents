"""Replayable local consumer. Only canonical Turn records supply evidence."""

from __future__ import annotations

from dataclasses import asdict, replace

import anyio

from .policy import call_policy
from .telemetry import bind_activity, memory_call, MemoryRef

from dojoagents.agent.telemetry import bind_run_id
from dojoagents.logging import LOGGER
from dojoagents.sessions.models import CheckpointWrite, TurnQuery
from .interfaces.contracts import BranchPolicy, ProposalPolicy, RunContext, Scope, Source, SourceRef
from .layers import CommittedTurnSource, PersonalLayers
from .interfaces.store import ChangeSet, DispatchStore, Pending, digest


def scope_for(principal, project=""):
    return Scope(principal.tenant_id, principal.user_id, project)


class SourceDescriptor:
    def __init__(self, policy, config):
        self.policy, self.config = policy, config
        self.namespace = digest([policy.harness_id, policy.policy_version])

    def describe(self, request):
        source = request.memory_source
        if not isinstance(source, Source) or source.holdout or not source.author or not source.purpose:
            return None
        if source.kind == "saved" and source.verified_ref and source.author == request.user_id:
            action = "REFERENCE_SAVED_ASSET"
        elif not self.config.extract:
            return None
        elif source.kind == "user" and source.author == request.user_id and self.policy.user and source.stage == "private":
            action = "PROPOSE_MEMORY"
        elif source.kind == "tool" and source.licensed and isinstance(self.policy.rsi, (BranchPolicy, ProposalPolicy)) and source.verified_ref:
            if isinstance(self.policy.rsi, ProposalPolicy) and not (source.source_hash and source.grant_ref and source.target_kind):
                return None
            action = "PROPOSE_KNOWLEDGE"
        else:
            return None
        return dict(
            owner=self.config.dispatch,
            source=asdict(source),
            namespace=self.namespace,
            action=action,
            identity=digest(asdict(scope_for(request.principal, source.project))),
            message_hash=digest(request.message),
        )


class ManagedHandoff(SourceDescriptor):
    """Only serialize provenance. The host session transaction owns durable dispatch."""

    def __init__(self, policy, config, store=None):
        self.store = store
        if config.dispatch != "managed":
            raise ValueError("managed dispatch required")
        super().__init__(policy, config)

    async def wake(self, principal, session_id, project=""):
        # The session commit itself was the handoff.
        return None

    async def reconcile(self, principal, session_id, project=""):
        return None


class ScopedWorker(SourceDescriptor):
    def __init__(self, service, store: DispatchStore, policy, config, *, layers=None):
        self.layers = layers or PersonalLayers()
        if config.dispatch != "local":
            raise ValueError("local consumption disabled")
        super().__init__(policy, config)
        self.service, self.store = service, store
        self._lock = anyio.Lock()
        self.scheduler = None
        self.skill_jobs = None

    async def wake(self, principal, session_id, project=""):
        if self.scheduler and self.scheduler.notify(principal, session_id, project):
            return
        await self.sync_pending(principal, session_id, project)

    async def reconcile(self, principal, session_id, project=""):
        if not self.scheduler or not self.scheduler.owns(principal, project):
            await self.sync_pending(principal, session_id, project)

    async def sync_pending(self, principal, session_id, project=""):
        async with self._lock:
            count = await self._drain(principal, session_id, project)
        if count and self.skill_jobs and self.skill_jobs.auto_enabled:
            try:
                await self.skill_jobs.plan(self, principal, project)
            except Exception as exc:
                LOGGER.warning("Skill draft planning deferred (%s)", type(exc).__name__)
        return count

    async def _drain(self, principal, session_id, project):
        scope = scope_for(principal, project)
        identity = digest(asdict(scope))
        key = "scoped-" + digest([self.namespace, identity])[:32]
        checkpoint = await self.service.get_checkpoint(principal, session_id, "memory", key)
        watermark = checkpoint.payload["sequence"] if checkpoint else 0
        after = watermark
        if watermark:
            # Retry older registered jobs even when their checkpoint already advanced.
            base = await self.store.snapshot(scope)
            for job in await self.store.pending(base, self.namespace, session_id):
                after = min(after, max(0, job.sequence - 1))
        cursor = None
        count = 0
        while True:
            page = await self.service.turns(principal, session_id, TurnQuery(limit=512, cursor=cursor, after_sequence=after))
            jobs, turns = {}, {}
            last = watermark
            for turn in page.items:
                last = max(last, turn.sequence)
                meta = turn.memory_source
                if not isinstance(meta, dict) or meta.get("owner", "local") != "local" or meta.get("namespace") != self.namespace or meta.get("identity") != identity:
                    continue
                if not isinstance(turn.input, dict) or digest(turn.input.get("message")) != meta.get("message_hash"):
                    continue
                source = digest([turn.session_uid, turn.turn_id, meta])
                op = digest([identity, self.namespace, source, meta["action"]])
                turns[op] = turn
                if turn.sequence > watermark:
                    jobs[op] = Pending(
                        operation=op,
                        source=source,
                        session=session_id,
                        turn=turn.turn_id,
                        action=meta["action"],
                        sequence=turn.sequence,
                        namespace=self.namespace,
                    )
            if jobs:
                with memory_call(
                    "register",
                    layer="L0",
                    tenant_id=scope.tenant,
                    user_id=scope.owner,
                    project_id=scope.project,
                    harness_id=self.policy.harness_id,
                    session_id=session_id,
                    input_count=len(jobs),
                ) as metric:
                    base = await self.store.snapshot(scope)
                    await self.store.apply(base, "register-" + digest(list(jobs)), ChangeSet(enqueue=tuple(jobs.values())))
                    metric["count"] = len(jobs)
            if last > watermark:
                checkpoint = await self.service.put_checkpoint(
                    principal, CheckpointWrite(session_id, "memory", key, {"sequence": last}), checkpoint.version if checkpoint else None
                )
                watermark = last
            if turns:
                base = await self.store.snapshot(scope)
                pending = {job.operation: job for job in await self.store.pending(base, self.namespace, session_id)}
                for op, turn in turns.items():
                    if op in pending:
                        try:
                            job = pending[op]
                            with (
                                bind_run_id(turn.run_id),
                                bind_activity(
                                    origin="job",
                                    branch="rsi" if job.action == "PROPOSE_KNOWLEDGE" else "user",
                                    job_id=op,
                                    run_id=turn.run_id,
                                    session_id=session_id,
                                    turn_id=turn.turn_id,
                                    tenant_id=scope.tenant,
                                    user_id=scope.owner,
                                    project_id=scope.project,
                                    harness_id=self.policy.harness_id,
                                    policy_version=self.policy.policy_version,
                                    dispatch="local",
                                    phase=turn.memory_source["source"].get("stage", ""),
                                    purpose=turn.memory_source["source"].get("purpose", ""),
                                ),
                            ):
                                with memory_call("job", branch="rsi" if job.action == "PROPOSE_KNOWLEDGE" else "user", reason=job.action) as metric:
                                    applied = await self._consume(scope, job, turn)
                                    count += applied
                                    metric["count"] = applied
                                    if not applied:
                                        metric["status"] = "skipped"
                        except Exception as exc:
                            LOGGER.warning("Scoped memory job remains pending: %s (%s)", op, type(exc).__name__)
            cursor = page.next_cursor
            if not cursor:
                return count

    async def _consume(self, scope, job, turn):
        op = job.operation
        adapter = CommittedTurnSource(turn, self.namespace, "local")
        saved = job.action == "REFERENCE_SAVED_ASSET"
        if not saved and not self.config.extract:
            return 0
        if job.action != turn.memory_source.get("action"):
            raise PermissionError("job action changed")
        if job.action == "PROPOSE_MEMORY":
            await self.layers.process(self.store, adapter, scope, job.source, self.policy, op, holdings=self.config.holdings, complete=True)
            return 1
        base = await self.store.snapshot(scope)
        source = (await adapter.load(scope, job.source)).source
        rsi = job.action == "PROPOSE_KNOWLEDGE"
        common = dict(
            harness=self.policy.harness_id,
            version=self.policy.policy_version,
            purpose=source.purpose,
            known=turn.created_at.timestamp(),
            dependencies=[job.source],
            branch="rsi" if rsi else "user",
        )
        items = []
        if saved:
            items.append(dict(common, asset=op, layer="reference", value=source.verified_ref, category="saved"))
        else:
            policy = self.policy.rsi
            # RSI receives a licensed reference only, never the transcript.
            source = replace(source, author="", project="")
            if policy is None:
                return 0
            if isinstance(policy, ProposalPolicy):
                from .knowledge import propose

                if self.policy.current_items is None:
                    raise RuntimeError("current item store unavailable")
                context = RunContext(
                    scope.tenant,
                    scope.owner,
                    scope.project,
                    turn.run_id,
                    self.policy.harness_id,
                    source.stage,
                    source.purpose,
                    turn.created_at.timestamp(),
                )
                refs = (SourceRef(scope, "licensed_tool", source.verified_ref, source.source_hash, source.grant_ref),)
                items_store = self.policy.current_items(scope)
                candidate = await propose(policy, context, refs, "L1", source.target_kind)
                if candidate is not None:
                    with memory_call("submit", branch="rsi", layer="L1") as metric:
                        item = await items_store.submit(context, refs, "L1", candidate)
                        metric["items"] = (MemoryRef(item.knowledge_id, item.content_sha256),)
                candidates = ()
            else:
                candidates = await call_policy(policy.extract, source, source.verified_ref)
            for i, candidate in enumerate(candidates):
                if candidate.category == "holdings" and (not self.config.holdings or not candidate.expires):
                    continue
                observation = digest([op, i])
                item = dict(common, **asdict(candidate), asset=observation, layer="L1")
                items.append(dict(item, reference=source.verified_ref))
        await self.store.apply(base, op, ChangeSet(complete=op, revisions=tuple(items)))
        return 1
