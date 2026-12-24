import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from dojoagents.agent.models import ChatRequest, LLMResult, ToolCall
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.agent.runtime import Runtime
from dojoagents.memory import Source, SkillJob, SkillOwner, SkillContext, SkillBinding, SkillReview, SkillOrigin
from dojoagents.memory.admin import PersonalMemory
from dojoagents.sessions.models import SessionPrincipal, TurnQuery
from tests.test_runtime_multi_agent_plan import _make_store
from tests.memory.test_local_model import config


@pytest.mark.asyncio
async def test_real_runtime_private_learning_approval_restart_and_forget(tmp_path):
    cfg = config(tmp_path)
    store = _make_store(cfg)
    runtime = await Runtime.create(store)
    ctx = SkillContext("default", "alice", "financial")
    person = SessionPrincipal("alice")

    def request(session, who="alice", stage="private"):
        return ChatRequest("偏好：简洁", session_id=session, user_id=who, memory_source=Source(who, "user", stage=stage))

    try:
        llm = StaticLLMProvider(
            [
                LLMResult("ok"),
                LLMResult(json.dumps(dict(description="Compare options", instructions="Check the facts before comparing.", evidence=["简洁"]))),
            ]
        )
        runtime.agent.llm_provider = llm
        await runtime.agent.run(request("first"))
        personal = PersonalMemory(runtime.agent.memory_sync_worker, person)
        (row,) = await personal.list()
        job = SkillJob("one", SkillOwner("user", "alice"), "comparison", (SkillOrigin("memory", row["asset"], row["revision"]),))
        lifecycle = runtime.skill_lifecycle
        v = await lifecycle.generate(ctx, job)
        assert v.status == "pending"
        assert (await lifecycle.generate(ctx, job)) == v
        assert len(llm.calls) == 2 and not llm.calls[-1]["tools"]
        assert "alice" not in str(llm.calls[-1]["messages"])
        assert not await lifecycle.resolve(ctx)
        await lifecycle.publish(ctx, v.version_id, SkillReview(v.content_hash, True, "approved"), 0)
        await lifecycle.store.bind(ctx, v.skill_id, SkillBinding("user", "alice", "financial", ("private",)))
    finally:
        await runtime.shutdown()
    runtime = await Runtime.create(store)
    try:
        agent = runtime.agent
        llm = StaticLLMProvider([LLMResult("", [ToolCall("read", "skill_view", {"name": "comparison"})]), LLMResult("done")])
        agent.llm_provider = llm
        await agent.run(request("second"))
        assert "Compare options" in str(llm.calls[0]["messages"])
        assert "Check the facts" not in str(llm.calls[0]["messages"])
        assert "Check the facts" in str(llm.calls[1]["messages"])
        (turn,) = (await runtime.session_service.turns(person, "second", TurnQuery())).items
        assert turn.completion["skill_usage"][0]["resources"] == ["main"]
        for req in [request("other", "bob"), request("audit", stage="guardian")]:
            await agent.run(req)
            assert "Compare options" not in str(llm.calls[-1]["messages"])
        assert not await runtime.skill_lifecycle.resolve(ctx)
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_no_local_skill_store_in_managed_mode(tmp_path):
    cfg = config(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, dispatch="managed"))
    runtime = await Runtime.create(_make_store(cfg))
    try:
        assert runtime.skill_lifecycle is None
        assert not (tmp_path / "fallback").exists()
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_opt_in_two_session_drafts_and_forget(tmp_path):
    cfg = config(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, auto_skill_drafts=True))
    runtime = await Runtime.create(_make_store(cfg))
    try:
        ctx = SkillContext("default", "alice", "financial")
        text = "以后请默认用表格做比较"
        proposal = LLMResult(json.dumps({"candidates": [{"key": "format", "value": "table", "evidence": "用表格做比较"}]}))
        draft = LLMResult(json.dumps({"description": "Comparison workflow", "instructions": "Compare facts in a table.", "evidence": ["table"]}))
        agent = runtime.agent
        llm = StaticLLMProvider([LLMResult("ok"), proposal, LLMResult("ok"), proposal, draft])
        agent.llm_provider = llm
        lifecycle = runtime.skill_lifecycle
        for session in ("a", "b"):
            await agent.run(ChatRequest(text, user_id="alice", session_id=session, memory_source=Source("alice", "user")))
            if session == "a":
                assert not await lifecycle.store.list_assets(ctx)
        (asset,) = await lifecycle.store.list_assets(ctx)
        (version,) = await lifecycle.store.versions(ctx, asset.skill_id)
        assert len(llm.calls) == 5 and version.status == "pending" and not asset.current_version
        assert not await lifecycle.store.pending_jobs(ctx)
        await lifecycle.publish(ctx, version.version_id, SkillReview(version.content_hash, True, "confirmed"), 0)
        await lifecycle.store.bind(ctx, asset.skill_id, SkillBinding("user", "alice", "financial", ("private",)))
        (selection,) = await lifecycle.resolve(ctx)
        personal = PersonalMemory(agent.memory_sync_worker, SessionPrincipal("alice"))
        (row,) = await personal.list()
        await personal.change(row["asset"], row["revision"], "forget")
        assert not await lifecycle.resolve(ctx)
        with pytest.raises(PermissionError):
            await lifecycle.read(ctx, selection)
        with pytest.raises(PermissionError):
            await lifecycle.get_version(ctx, version.version_id)
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_managed_host_read_only_adapter_and_factory(tmp_path):
    from dojoagents.memory import SkillSelection

    class Host:
        async def resolve(self, ctx):
            assert (ctx.actor, ctx.tenant, ctx.harness, ctx.phase) == ("alice", "default", "financial", "private")
            return (SkillSelection("asset", "v", "hash", "grant", "host-guide", "Trusted host entry", (), ("main",), (), "financial"),)

        async def validate(self, ctx, item):
            assert item.version_id == "v"

        async def read_resource(self, ctx, item, resource_id):
            return "Verified host method"

    cfg = config(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, dispatch="managed"))
    runtime = Runtime.compose(_make_store(cfg))
    factory = AsyncMock(return_value=Host())
    runtime.capabilities = replace(runtime.capabilities, skill_store=factory)
    await runtime.startup()
    try:
        agent = runtime.agent
        llm = StaticLLMProvider([LLMResult("", [ToolCall("read", "skill_view", {"name": "host-guide"})]), LLMResult("done")])
        agent.llm_provider = llm
        await agent.run(ChatRequest("test", user_id="alice", session_id="s", memory_source=Source("alice", "user")))
        assert "Verified host method" in str(llm.calls[1]["messages"])
        factory.assert_awaited_once()
        assert not (tmp_path / "fallback").exists()
        with pytest.raises(RuntimeError):
            await runtime.skill_lifecycle.consume(SkillContext("default", "alice", "financial"))
    finally:
        await runtime.shutdown()
