"""Storage-independent Skill job handler and approval lifecycle."""

from __future__ import annotations

import json
from hashlib import sha256
from dataclasses import replace
from time import time

import anyio

from dojoagents.logging import LOGGER
from dojoagents.sessions.errors import SessionNotFoundError, SessionAccessDeniedError
from dojoagents.sessions.models import SessionPrincipal, TurnQuery
from .interfaces import (
    Conflict,
    ExtractionModel,
    HarnessSkillProvider,
    Scope,
    SkillContext,
    SkillEvidenceReader,
    SkillJob,
    SkillJobStore,
    SkillOrigin,
    SkillReader,
    SkillStore,
    SkillDraftPlanner,
    RunContext,
    ItemRef,
)
from .interfaces.skill import validate_package
from .interfaces.store import digest
from .layers import CommittedTurnSource
from .telemetry import skill_call, context_fields, bind_activity, SkillRef


class PersonalSkillEvidence:
    """Read only the selected current L2 value or an explicitly selected authored Turn."""

    def __init__(self, worker):
        self.worker = worker

    async def read_evidence(self, context, origin):
        if origin.kind == "knowledge":
            factory = self.worker.policy.current_items
            if not factory or context.harness != self.worker.policy.harness_id:
                raise PermissionError("knowledge reader unavailable")
            ctx = RunContext(
                context.tenant,
                context.actor,
                context.project,
                "skill-evidence",
                context.harness,
                "skill_generation",
                origin.purpose,
                time(),
            )
            items = factory(ctx.scope)
            ref = ItemRef(ctx.scope, origin.id, origin.sha256)
            for candidate, body in (await items.lookup(ctx, origin.category)).items:
                if candidate == ref and await items.validate_use(ctx, (ref,)) == "valid":
                    return body
            raise PermissionError("knowledge not approved or changed")
        if context.phase != "private":
            raise PermissionError("wrong skill scope")
        scope = Scope(context.tenant, context.actor, context.project)
        if origin.kind == "memory":
            store = self.worker.store
            base = await store.snapshot(scope)
            if await store.current(base, origin.id) != origin.sha256:
                raise PermissionError("memory changed")
            row = await store.read(base, origin.sha256)
            if (
                row["layer"] != "L2"
                or row["branch"] != "user"
                or row["harness"] != context.harness
                or row["version"] != self.worker.policy.policy_version
                or row.get("status", "active") != "active"
                or row["purpose"] != "presentation"
                or row["category"] == "holdings"
                or row["author"] != context.actor
                or max(row["known"], row.get("verified_at", row["known"])) > time()
                or (row.get("expires") is not None and row["expires"] <= time())
            ):
                raise PermissionError("memory not available for skill generation")
            return json.dumps({row["key"]: row["value"]}, ensure_ascii=False)
        if origin.kind == "turn":
            principal = SessionPrincipal(context.actor, context.tenant)
            service = self.worker.service
            session = await service.get_session(principal, origin.session)
            if session.harness_id != context.harness:
                raise PermissionError("wrong source harness")
            cursor = None
            while True:
                page = await service.turns(principal, origin.session, TurnQuery(limit=256, cursor=cursor))
                for turn in page.items:
                    if turn.turn_id == origin.id:
                        adapter = CommittedTurnSource(turn, digest([context.harness, self.worker.policy.policy_version]), "local")
                        item = await adapter.load(scope, origin.sha256)
                        if not item.source.is_private_user(context.actor) or not item.message:
                            raise PermissionError("user-authored turn required")
                        return item.message
                cursor = page.next_cursor
                if not cursor:
                    break
        raise PermissionError("unsupported or missing evidence")

    async def turn_refs(self, context, session_id):
        principal = SessionPrincipal(context.actor, context.tenant)
        cursor = None
        result = []
        while True:
            page = await self.worker.service.turns(principal, session_id, TurnQuery(limit=256, cursor=cursor))
            for turn in page.items:
                if turn.memory_source and turn.memory_source.get("action") == "PROPOSE_MEMORY":
                    ref = SkillOrigin("turn", turn.turn_id, digest([turn.session_uid, turn.turn_id, turn.memory_source]), session_id)
                    await self.read_evidence(context, ref)
                    result.append(ref)
            cursor = page.next_cursor
            if not cursor:
                return tuple(result)


class SkillLifecycle:
    """The trusted job entry point. Local queue ownership is explicitly optional."""

    def __init__(
        self,
        store: SkillReader,
        provider: HarnessSkillProvider | None,
        model: ExtractionModel | None,
        evidence: SkillEvidenceReader | None,
        *,
        managed=False,
    ):
        self.store, self.provider, self.model, self.evidence = store, provider, model, evidence
        self.managed = managed
        self._generation_lock = anyio.Lock()
        self.notify = None
        self.auto_enabled = False

    async def _sources(self, context, origins):
        if self.evidence is None:
            raise PermissionError("no skill evidence reader")
        values = tuple([await self.evidence.read_evidence(context, ref) for ref in origins])
        if not values or any(not isinstance(t, str) or not t.strip() for t in values) or sum(len(t.encode()) for t in values) > 65536:
            raise ValueError("invalid evidence or evidence budget exceeded")
        for ref, text in zip(origins, values):
            if ref.kind == "licensed" and sha256(text.encode()).hexdigest() != ref.sha256:
                raise PermissionError("licensed source digest changed")
        return values

    async def plan(self, worker, principal, project=""):
        if not self.auto_enabled or self.managed or not isinstance(self.provider, SkillDraftPlanner):
            return
        from .reader import KnowledgeReader

        scope = Scope(principal.tenant_id, principal.user_id, project)
        ctx = SkillContext(scope.tenant, scope.owner, worker.policy.harness_id, "private", project)
        reader = KnowledgeReader(worker.store, worker.policy, worker.config)
        pin = await reader.open_snapshot(scope, "presentation")
        repeated = []
        for row in await reader.select(pin, automatic=False):
            if not row.get("previous") or row.get("correction") or row["category"] != "preference":
                continue
            previous = await worker.store.read(pin.snapshot, row["previous"])
            if previous.get("session") != row.get("session") and previous.get("value") == row["value"] and previous.get("status") == "active":
                repeated.append((SkillOrigin("memory", row["asset"], row["revision"]), row["key"], row["value"]))
        if not repeated:
            return
        job = self.provider.suggest(ctx, tuple(repeated))
        if not job:
            return
        if not job.automatic or job.owner.kind != "user" or job.owner.id != ctx.actor or not set(job.origins) <= {r for r, _, _ in repeated}:
            raise PermissionError("invalid automatic draft")
        if any(a.name == job.name and a.owner == job.owner for a in await self.store.list_assets(ctx)):
            return
        if any(p.name == job.name for p in await self.store.pending_jobs(ctx)):
            return
        await self.enqueue(ctx, job)
        if not worker.scheduler or not worker.scheduler.owns(principal, project):
            await self.execute(ctx, job)

    async def enqueue(self, context: SkillContext, job: SkillJob):
        if self.managed or not isinstance(self.store, SkillJobStore):
            raise RuntimeError("skill queue is host-owned")
        with skill_call("enqueue", **context_fields(context), input_count=len(job.origins)):
            await self.store.enqueue(context, job)
        if self.notify:
            self.notify(context)

    async def generate(self, context, job):
        await self.enqueue(context, job)
        return await self.execute(context, job)

    async def execute(self, context: SkillContext, job: SkillJob):
        """Managed callers enter here from a leased Job. No database lock during inference."""
        with bind_activity(
            **context_fields(context),
            origin="job",
            branch="user" if job.owner.kind == "user" else "rsi",
            job_id=digest([context.tenant, context.actor, context.harness, context.project, job.operation]),
            dispatch="managed" if self.managed else "local",
        ):
            with skill_call("update" if job.parent else "generate", input_count=len(job.origins), reason="automatic" if job.automatic else "explicit") as metric:
                v = await self._execute(context, job, metric)
                metric["skills"] = (SkillRef(v.skill_id, v.version_id),)
                return v

    async def _execute(self, context, job, metric):
        if job.automatic and not self.managed and not self.auto_enabled:
            raise PermissionError("automatic generation paused")
        if self.provider is None or self.model is None or not isinstance(self.store, SkillStore):
            raise RuntimeError("skill generation unavailable")
        async with self._generation_lock:
            prior = await self.store.result(context, job)
            if prior:
                metric.update(status="skipped", reason="replay")
                return prior
            if job.owner.kind == "user":
                if job.owner.id != context.actor or context.phase != "private" or any(ref.kind not in ("turn", "memory") for ref in job.origins):
                    raise PermissionError("private origin mismatch")
            elif any(ref.kind not in ("licensed", "knowledge") for ref in job.origins):
                raise PermissionError("independent evidence required")
            evidence = await self._sources(context, job.origins)
            if job.parent:
                parent, package = await self.store.get_version(context, job.parent)
                if parent.skill_id != job.skill_id or parent.status != "published" or not set(parent.origins) <= set(job.origins):
                    raise Conflict("missing parent or dependencies")
                candidate = await self.provider.update(job, package, evidence, self.model)
            else:
                candidate = await self.provider.generate(job, evidence, self.model)
            validate_package(candidate)
            with skill_call("evaluate", input_count=len(evidence)):
                evaluation = await self.provider.evaluate(candidate, evidence)
            if not isinstance(evaluation, str) or not evaluation.strip():
                raise ValueError("missing evaluation")
            if evidence != await self._sources(context, job.origins):
                raise Conflict("evidence changed during skill generation")
            return await self.store.create_version(context, job, candidate, evaluation)

    async def consume(self, context):
        if self.managed or not isinstance(self.store, SkillJobStore):
            raise RuntimeError("skill queue is host-owned")
        count = 0
        for job in await self.store.pending_jobs(context):
            try:
                await self.execute(context, job)
                count += 1
            except Exception as exc:
                LOGGER.warning("Skill generation pending (%s)", type(exc).__name__)
        return count

    async def get_version(self, context, version_id):
        version, package = await self.store.get_version(context, version_id)
        if version.status == "revoked":
            raise PermissionError("revoked version")
        await self._sources(context, version.origins)
        return version, package

    async def publish(self, context, version_id, review, expected_generation):
        with skill_call("publish" if review.approved else "reject", **context_fields(context)) as metric:
            asset = await self._publish(context, version_id, review, expected_generation)
            metric["skills"] = (SkillRef(asset.skill_id, version_id),)
            return asset

    async def _publish(self, context, version_id, review, expected_generation):
        version, _ = await self.store.get_version(context, version_id)
        if review.approved:
            await self._sources(context, version.origins)
        return await self.store.publish(context, version_id, review, expected_generation)

    async def rollback(self, context, version_id, expected_generation):
        with skill_call("rollback", **context_fields(context)) as metric:
            asset = await self._rollback(context, version_id, expected_generation)
            metric["skills"] = (SkillRef(asset.skill_id, version_id),)
            return asset

    async def _rollback(self, context, version_id, expected_generation):
        version, _ = await self.store.get_version(context, version_id)
        await self._sources(context, version.origins)
        return await self.store.rollback(context, version_id, expected_generation)

    async def _check(self, context, selection):
        if self.evidence:
            # Only the built-in private reader needs the producing namespace. Host
            # readers must always see the actual consumer for authorization.
            if isinstance(self.evidence, PersonalSkillEvidence) and all(r.kind in ("turn", "memory") for r in selection.origins):
                context = replace(context, harness=selection.producer_harness)
            await self._sources(context, selection.origins)
        elif not self.managed:
            raise PermissionError("skill evidence unavailable")

    async def resolve(self, context):
        with skill_call("resolve", **context_fields(context)) as metric:
            result = await self._resolve(context, metric)
            metric["count"] = len(result)
            return result

    async def _resolve(self, context, metric):
        visible = []
        for item in await self.store.resolve(context):
            try:
                await self._check(context, item)
            except (PermissionError, FileNotFoundError, SessionNotFoundError, SessionAccessDeniedError):
                metric["reason"] = "dependency_unavailable"
                continue
            visible.append(item)
        if not self.provider or not visible:
            return tuple(visible)
        by_id = {item.version_id: item for item in visible}
        selected = await self.provider.select(context, tuple(visible))
        if not set(selected) <= by_id.keys():
            raise PermissionError("unknown skill selection")
        return tuple(by_id[k] for k in dict.fromkeys(selected))

    async def validate(self, context, selection):
        with skill_call("validate", **context_fields(context)) as metric:
            await self.store.validate(context, selection)
            await self._check(context, selection)
            metric["skills"] = (SkillRef(selection.skill_id, selection.version_id, selection.binding_id),)

    async def read(self, context, selection, resource_id="main"):
        with skill_call("resource", **context_fields(context)) as metric:
            await self.validate(context, selection)
            text = await self.store.read_resource(context, selection, resource_id)
            metric["skills"] = (SkillRef(selection.skill_id, selection.version_id, selection.binding_id, resource_id, selection.producer_harness),)
            return text


async def compose_skills(settings, capabilities, context, worker, model):
    import inspect
    from pathlib import Path

    managed = settings.dispatch == "managed"
    adapter = capabilities.skill_store
    if adapter is None:
        if managed:
            return None
        from .stores.skills import LocalSkillStore

        adapter = LocalSkillStore(Path(settings.root) / "skills-v1")
    elif callable(adapter):
        adapter = adapter(context)
        if inspect.isawaitable(adapter):
            adapter = await adapter
    if not isinstance(adapter, SkillReader):
        raise TypeError("expected a SkillReader")
    evidence = capabilities.skill_evidence
    if evidence is None and not managed:
        evidence = PersonalSkillEvidence(worker)
    if evidence is not None and not isinstance(evidence, SkillEvidenceReader):
        raise TypeError("expected a SkillEvidenceReader")
    lifecycle = SkillLifecycle(adapter, capabilities.skill_provider, model, evidence, managed=managed)
    if not managed and isinstance(adapter, SkillJobStore):
        lifecycle.auto_enabled = settings.auto_skill_drafts and worker.config.extract
        worker.skill_jobs = lifecycle
        lifecycle.notify = lambda ctx: worker.scheduler and worker.scheduler.notify_skill(ctx)
    return lifecycle
