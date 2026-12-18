import pytest

from dojoagents.agent.models import ChatRequest, LLMResult
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.agent.runtime import Runtime
from dojoagents.config.models import AgentsConfig, MemoryConfig, SessionsConfig, StoreProviderConfig
from dojoagents.memory.interfaces.contracts import Source, Scope
from dojoagents.memory.reader import KnowledgeReader
from dojoagents.sessions.models import SessionPrincipal, TurnQuery
from tests.test_runtime_multi_agent_plan import _make_store


@pytest.mark.asyncio
async def test_real_runtime_restart_isolation_and_forgetting(tmp_path):
    config = AgentsConfig(
        memory=MemoryConfig(mode="scoped", extract=True, recall=True, root=str(tmp_path / "memory")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )
    alice = SessionPrincipal("alice")
    scope = Scope("default", "alice")

    async def run(session, text, source, principal=alice):
        runtime = await Runtime.create(_make_store(config))
        try:
            llm = StaticLLMProvider([LLMResult("ok")])
            runtime.agent.llm_provider = llm
            await runtime.agent.run(ChatRequest(text, session_id=session, principal=principal, memory_source=source))
            turns = await runtime.session_service.turns(principal, session, TurnQuery())
            return runtime.agent.memory_sync_worker, turns.items[-1], str(llm.calls[0]["messages"])
        finally:
            await runtime.shutdown()

    worker, turn, _ = await run("a", "偏好：简洁", Source("alice", "user"))
    assert turn.memory_source["source"]["author"] == "alice"
    reader = KnowledgeReader(worker.store, worker.policy, worker.config)
    pin = await reader.open_snapshot(scope, "presentation")
    (row,) = await reader.select(pin)
    assert row["turn"] == turn.turn_id
    _, recalled, messages = await run("b", "hello", Source("alice", "user"))
    assert "简洁" in messages
    assert recalled.completion["memory_usage"]["used"] == [row["revision"]]
    assert "简洁" not in (await run("a", "hello", Source("alice", "user", stage="audit")))[2]
    assert "简洁" not in (await run("a", "hello", Source("alice", "user"), SessionPrincipal("alice", "other")))[2]
    await run("c", "偏好：详细", Source("alice", "user"))
    current = await reader.open_snapshot(scope, "presentation")
    assert [i["value"] for i in await reader.select(current)] == ["详细"]
    await worker.store.revoke(current.snapshot, row["asset"], "forget")
    with pytest.raises(PermissionError):
        await reader.select(pin)
    assert not await reader.select(await reader.open_snapshot(scope, "presentation"))


@pytest.mark.asyncio
async def test_tool_round_trip_only_learns_after_commit(tmp_path):
    from dojoagents.agent.models import ToolCall

    config = AgentsConfig(
        memory=MemoryConfig(mode="scoped", extract=True, recall=False, root=str(tmp_path / "memory")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )
    runtime = await Runtime.create(_make_store(config))
    try:
        agent = runtime.agent
        worker = agent.memory_sync_worker
        scope = Scope("default", "alice")
        agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        await agent.run(ChatRequest("偏好：详细", user_id="alice", session_id="temporary", memory_source=Source("alice", "user"), metadata={"persist_session": False}))
        assert not (await worker.store.snapshot(scope)).head
        agent.llm_provider = StaticLLMProvider([LLMResult("", [ToolCall("list", "skills_list", {})]), LLMResult("ok")])
        await agent.run(ChatRequest("偏好：简洁", user_id="alice", session_id="chat", memory_source=Source("alice", "user")))
        assert len(agent.llm_provider.calls) == 2
        state = await worker.store.snapshot(scope)
        assert len(state.data["history"]) == 2
        assert not state.data["jobs"]
        assert not agent.memory_manager.turns
        assert not await worker.sync_pending(SessionPrincipal("alice"), "chat")
    finally:
        await runtime.shutdown()
