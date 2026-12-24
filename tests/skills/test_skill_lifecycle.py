from dataclasses import replace
from hashlib import sha256
from time import time

import pytest

from dojoagents.memory import (
    Conflict,
    SkillOrigin,
    SkillContext,
    SkillOwner,
    SkillJob,
    SkillPackage,
    SkillBinding,
    SkillReview,
    SkillResource,
    SkillStore,
)
from dojoagents.memory.stores.skills import LocalSkillStore

USER = SkillContext("tenant", "alice", "analyst")
ORIGIN = SkillOrigin("memory", "asset", sha256(b"source").hexdigest())
PRIVATE = SkillJob("gen-1", SkillOwner("user", "alice"), "guide", (ORIGIN,))
BIND = SkillBinding("user", "alice", "analyst", ("private",))
PKG = SkillPackage("guide description", "first instructions", (SkillResource("check", "detail"),))


@pytest.mark.asyncio
async def test_version_review_binding_and_revoke(tmp_path):
    db = LocalSkillStore(tmp_path)
    assert isinstance(db, SkillStore)
    await db.enqueue(USER, PRIVATE)
    assert await LocalSkillStore(tmp_path).pending_jobs(USER) == (PRIVATE,)
    v = await db.create_version(USER, PRIVATE, PKG, "ok")
    assert not await db.pending_jobs(USER)
    assert await db.result(USER, PRIVATE) == v
    assert not await db.resolve(USER)
    with pytest.raises(Conflict):
        await db.bind(USER, v.skill_id, BIND)
    with pytest.raises(Conflict):
        await db.publish(USER, v.version_id, SkillReview("bad", True, "ok"), 0)
    asset = await db.publish(USER, v.version_id, SkillReview(v.content_hash, True, "ok"), 0)
    assert not await db.resolve(USER)
    for b in [replace(BIND, target_id="bob"), replace(BIND, target_type="harness", target_id="analyst"), replace(BIND, phases=("audit",))]:
        with pytest.raises(PermissionError):
            await db.bind(USER, v.skill_id, b)
    g = await db.bind(USER, v.skill_id, BIND)
    assert (await db.bind(USER, v.skill_id, BIND)) == g
    db = LocalSkillStore(tmp_path)
    (item,) = await db.resolve(USER)
    assert await db.read_resource(USER, item, "check") == "detail"
    for c in [
        replace(USER, actor="bob"),
        replace(USER, tenant="other"),
        replace(USER, phase="audit"),
        replace(USER, harness="other"),
        replace(USER, project="p"),
    ]:
        assert not await db.resolve(c)
        with pytest.raises(PermissionError):
            await db.read_resource(c, item, "main")
    with pytest.raises(PermissionError):
        await db.read_resource(USER, item, "../main")
    update = replace(PRIVATE, operation="update", skill_id=v.skill_id, parent=v.version_id, generation=asset.generation)
    new = await db.create_version(USER, update, replace(PKG, instructions="second"), "ok")
    assert new.number == 2 and new.parent == v.version_id
    assert (await db.resolve(USER)) == (item,)
    review = SkillReview(new.content_hash, True, "reviewed")
    with pytest.raises(Conflict):
        await db.publish(USER, new.version_id, review, 0)
    await db.publish(USER, new.version_id, review, 1)
    with pytest.raises(PermissionError):
        await db.validate(USER, item)
    assert (await db.get_version(USER, v.version_id))[1] == PKG
    assert (await db.resolve(USER))[0].version_id == new.version_id
    await db.rollback(USER, v.version_id, 2)
    assert (await db.resolve(USER))[0].version_id == v.version_id
    await db.unbind(USER, g.binding_id)
    assert not await db.resolve(USER)
    await db.bind(USER, v.skill_id, replace(BIND, version_id=new.version_id))
    assert (await db.resolve(USER))[0].version_id == new.version_id
    await db.revoke(USER, v.skill_id, new.version_id)
    assert not await db.resolve(USER)
    with pytest.raises(Conflict):
        await db.rollback(USER, new.version_id, 4)
    await db.revoke(USER, v.skill_id)
    assert (await db.list_assets(USER))[0].status == "revoked"


@pytest.mark.asyncio
async def test_independent_shared_review_and_harness_grants(tmp_path):
    def authorize(ctx, action, owner):
        return action == "read" or ctx.actor in ("author", "maintainer")

    db = LocalSkillStore(tmp_path, authorize=authorize, verify_review=lambda ctx, v, r: r.benchmark_ref == "passed")
    author = replace(USER, actor="author", phase="objective")
    reviewer = replace(author, actor="maintainer")
    shared = replace(PRIVATE, owner=SkillOwner("harness", "analyst"))
    with pytest.raises(PermissionError):
        await db.enqueue(author, shared)
    shared = replace(shared, origins=(replace(ORIGIN, kind="licensed"),))
    v = await db.create_version(author, shared, PKG, "ok")
    review = SkillReview(v.content_hash, True, "ok", "replay", "passed", "guardian")
    with pytest.raises(PermissionError):
        await db.publish(author, v.version_id, review, 0)
    with pytest.raises(PermissionError):
        await db.publish(reviewer, v.version_id, replace(review, benchmark_ref="failed"), 0)
    await db.publish(reviewer, v.version_id, review, 0)
    for name in ("analyst", "strategy"):
        await db.bind(reviewer, v.skill_id, SkillBinding("harness", name, name, ("objective",)))
    for name in ("analyst", "strategy"):
        ctx = replace(USER, harness=name, phase="objective")
        (selection,) = await db.resolve(ctx)
        assert await db.read_resource(ctx, selection, "main") == PKG.instructions
        with pytest.raises(PermissionError):
            await db.read_resource(ctx, selection, "check")
    assert not await db.resolve(replace(USER, harness="operation", phase="objective"))
    assert not await db.resolve(USER)
    assert not await db.resolve(replace(USER, tenant="other", phase="objective"))


@pytest.mark.asyncio
async def test_rejected_draft_and_tamper(tmp_path):
    db = LocalSkillStore(tmp_path)
    v = await db.create_version(USER, PRIVATE, PKG, "ok")
    await db.publish(USER, v.version_id, SkillReview(v.content_hash, False, "reject"), 0)
    with pytest.raises(Conflict):
        await db.publish(USER, v.version_id, SkillReview(v.content_hash, True, "retry"), 0)
    with pytest.raises(Conflict):
        await db.result(USER, replace(PRIVATE, name="renamed"))
    v2 = await db.create_version(USER, replace(PRIVATE, operation="retry", skill_id=v.skill_id), PKG, "ok")
    await db.publish(USER, v2.version_id, SkillReview(v2.content_hash, True, "ok"), 0)
    with pytest.raises(ValueError):
        await db.bind(USER, v2.skill_id, replace(BIND, expires_at=time() - 1))
    await db.bind(USER, v2.skill_id, BIND)
    (item,) = await db.resolve(USER)
    path = next(tmp_path.rglob(v2.version_id + "/SKILL.md"))
    path.write_text("other instructions")
    with pytest.raises(Conflict):
        await db.read_resource(USER, item, "main")
    path.unlink()
    path.symlink_to(tmp_path / "other")
    with pytest.raises(PermissionError):
        await db.read_resource(USER, item, "main")


@pytest.mark.asyncio
async def test_durable_jobs_cancel_retry_and_shared_update(tmp_path):
    from dojoagents.memory.skill_lifecycle import SkillLifecycle
    from dojoagents.harnesses.built_in.financial.memory.skills import FinancialSkillProvider
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    import anyio

    def allow_operation(_context, _operation, _owner):
        return True

    auth = allow_operation
    db = LocalSkillStore(tmp_path, authorize=auth, verify_review=lambda *_: True)
    job = replace(
        PRIVATE,
        owner=SkillOwner("harness", "analyst"),
        origins=(replace(ORIGIN, kind="licensed", sha256=sha256(b"sample method").hexdigest()),),
    )
    reader = SimpleNamespace(read_evidence=AsyncMock(return_value="sample method"))
    model = SimpleNamespace(generate=AsyncMock(side_effect=[TimeoutError(), {"description": "facts", "instructions": "Verify the facts.", "evidence": ["sample"]}]))
    service = SkillLifecycle(db, FinancialSkillProvider(), model, reader)
    await service.enqueue(USER, job)
    assert await service.consume(USER) == 0
    assert await db.pending_jobs(USER) == (job,)
    service = SkillLifecycle(LocalSkillStore(tmp_path, authorize=auth, verify_review=lambda *_: True), FinancialSkillProvider(), model, reader)
    async with anyio.create_task_group() as group:
        group.start_soon(service.execute, USER, job)
        group.start_soon(service.execute, USER, job)
    assert model.generate.await_count == 2
    version = await db.result(USER, job)
    reviewer = replace(USER, actor="reviewer")
    await service.publish(reviewer, version.version_id, SkillReview(version.content_hash, True, "pass", "r", "b", "g"), 0)
    update = replace(job, skill_id=version.skill_id, operation="v2", generation=1, parent=version.version_id)
    model.generate = AsyncMock(return_value={"description": "facts2", "instructions": "Check the facts twice.", "evidence": ["sample"]})
    v2 = await service.generate(USER, update)
    assert v2.parent == version.version_id and "Verify the facts." in model.generate.await_args.args[1]
    await service.enqueue(USER, replace(update, operation="cancel"))
    await db.cancel_job(USER, "cancel")
    with pytest.raises(Conflict):
        await service.execute(USER, replace(update, operation="cancel"))


@pytest.mark.asyncio
async def test_roles_projects_and_revocation_while_in_use(tmp_path):
    db = LocalSkillStore(tmp_path, authorize=lambda *_: True, verify_review=lambda *_: True)
    owner = SkillOwner("harness", "analyst")
    v = await db.create_version(USER, replace(PRIVATE, owner=owner, origins=(replace(ORIGIN, kind="licensed"),)), replace(PKG, roles=("editor",)), "ok")
    await db.publish(replace(USER, actor="reviewer"), v.version_id, SkillReview(v.content_hash, True, "reviewed", "r", "b", "g"), 0)
    grant = await db.bind(USER, v.skill_id, SkillBinding("project", "p", "analyst", ("private",)))
    ctx = replace(USER, project="p", roles=("editor",))
    (item,) = await db.resolve(ctx)
    assert not await db.resolve(replace(ctx, project="q"))
    assert not await db.resolve(replace(ctx, roles=()))
    assert await db.read_resource(ctx, item, "main") == PKG.instructions
    await db.unbind(USER, grant.binding_id)
    with pytest.raises(PermissionError):
        await db.validate(ctx, item)


@pytest.mark.asyncio
async def test_scheduler_resumes_persisted_skill_job(tmp_path):
    import anyio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dojoagents.memory.skill_lifecycle import SkillLifecycle
    from dojoagents.harnesses.built_in.financial.memory.skills import FinancialSkillProvider
    from dojoagents.memory.scheduler import LocalScheduler
    from dojoagents.memory.jobs import ScopedWorker
    from dojoagents.memory.stores.local import LocalBackend
    from dojoagents.memory import MemoryPolicySpec
    from dojoagents.config.models import MemoryConfig
    from dojoagents.sessions.models import SessionPrincipal
    from dojoagents.harnesses.built_in.financial.memory import FinancialMemoryProvider

    db = LocalSkillStore(tmp_path / "skills")
    await db.enqueue(USER, PRIVATE)
    worker = ScopedWorker(
        SimpleNamespace(list_sessions=AsyncMock(return_value=SimpleNamespace(items=(), next_cursor=None))),
        LocalBackend(tmp_path / "memory"),
        MemoryPolicySpec("analyst", "1", FinancialMemoryProvider()),
        MemoryConfig(mode="scoped"),
    )
    model = SimpleNamespace(generate=AsyncMock(return_value={"description": "facts", "instructions": "compare facts", "evidence": ["facts"]}))
    worker.skill_jobs = SkillLifecycle(
        LocalSkillStore(tmp_path / "skills"),
        FinancialSkillProvider(),
        model,
        SimpleNamespace(read_evidence=AsyncMock(return_value="facts")),
    )
    scheduler = LocalScheduler(worker, SessionPrincipal("alice", "tenant"))
    async with anyio.create_task_group() as tasks:
        await tasks.start(scheduler.run)
        with anyio.fail_after(4):
            while await db.pending_jobs(USER):
                await anyio.sleep(0.01)
        tasks.cancel_scope.cancel()
    assert (await db.result(USER, PRIVATE)).status == "pending"
    assert not await db.resolve(USER)
