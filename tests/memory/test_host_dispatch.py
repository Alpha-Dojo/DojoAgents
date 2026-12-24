from dataclasses import replace

import pytest

from dojoagents.agent.models import ChatRequest, LLMResult
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.agent.runtime import Runtime
from dojoagents.config.models import AgentsConfig, MemoryConfig, SessionsConfig, StoreProviderConfig
from dojoagents.memory.interfaces.contracts import Source
from dojoagents.memory.jobs import ManagedHandoff, ScopedWorker
from dojoagents.sessions.models import SessionPrincipal, TurnQuery
from tests.test_runtime_multi_agent_plan import _make_store


@pytest.mark.asyncio
async def test_managed_turn_has_one_owner_even_after_switching_to_local(tmp_path):
    config = AgentsConfig(
        memory=MemoryConfig(mode="scoped", dispatch="managed", extract=True, recall=True, root=str(tmp_path / "memory")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )
    principal = SessionPrincipal("alice")
    runtime = await Runtime.create(_make_store(config))
    try:
        agent = runtime.agent
        assert isinstance(agent.memory_sync_worker, ManagedHandoff)
        agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        await agent.run(ChatRequest("偏好：简洁", principal=principal, session_id="s", memory_source=Source("alice", "user")))
        (turn,) = (await runtime.session_service.turns(principal, "s", TurnQuery())).items
        assert turn.memory_source["owner"] == "managed"
        assert turn.memory_source["action"] == "PROPOSE_MEMORY"
        assert not (tmp_path / "memory").exists()
        with pytest.raises(ValueError):
            ScopedWorker(runtime.session_service, None, runtime.capabilities.memory_policy, config.memory)
        from dojoagents.memory.stores.local_store import LocalMemoryStore

        local = ScopedWorker(
            runtime.session_service,
            LocalMemoryStore(config.memory.root),
            runtime.capabilities.memory_policy,
            replace(config.memory, dispatch="local"),
        )
        assert await local.sync_pending(principal, "s") == 0
    finally:
        await runtime.shutdown()


def test_invalid_dispatch_is_not_a_local_fallback():
    with pytest.raises(ValueError):
        MemoryConfig(dispatch="cloud")


@pytest.mark.asyncio
async def test_local_scheduler_wakes_once_and_stops(tmp_path):
    import anyio
    from dojoagents.memory.scheduler import LocalScheduler

    config = AgentsConfig(
        memory=MemoryConfig(mode="scoped", extract=True, root=str(tmp_path / "memory")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )
    runtime = await Runtime.create(_make_store(config))
    try:
        principal = SessionPrincipal("alice")
        agent = runtime.agent
        agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        worker = agent.memory_sync_worker
        scheduler = LocalScheduler(worker, principal)
        from dojoagents.memory.jobs import scope_for

        async with anyio.create_task_group() as tasks:
            await tasks.start(scheduler.run)
            await agent.run(ChatRequest("偏好：简洁", principal=principal, session_id="s", memory_source=Source("alice", "user")))
            with anyio.fail_after(5):
                while len((await worker.store.snapshot(scope_for(principal))).data["members"]) != 2:
                    await anyio.sleep(0.02)
            assert not scheduler.notify(SessionPrincipal("other"), "s", "")
            tasks.cancel_scope.cancel()
        assert worker.scheduler is None
        assert not await worker.sync_pending(principal, "s")
    finally:
        await runtime.shutdown()
