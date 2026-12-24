import pytest
from dojoagents.agent.telemetry import MemoryEvent, SkillEvent, register, unregister, emit


def test_optional_hooks_are_independent_and_idempotent():
    events = []

    class Sink:
        def on_memory_event(self, event):
            events.append(event)

    class Broken:
        def on_memory_event(self, event):
            raise RuntimeError("sink failure")

    broken, sink = Broken(), Sink()
    register(broken)
    register(sink)
    register(sink)
    try:
        event = MemoryEvent(operation="query")
        emit(event)
        emit(SkillEvent(operation="catalog"))
    finally:
        unregister(sink)
        unregister(broken)
    emit(event)
    assert events == [event]


@pytest.fixture
def capture():
    events = []

    class Recorder:
        def on_memory_event(self, event):
            events.append(event)

        def on_skill_event(self, event):
            events.append(event)

    sink = Recorder()
    register(sink)
    try:
        yield events
    finally:
        unregister(sink)


@pytest.mark.asyncio
async def test_receipts_and_delivery_track_real_calls_without_body(tmp_path, capture):
    import json
    from dataclasses import asdict
    from dojoagents.agent.models import ChatRequest, LLMResult, ToolCall
    from dojoagents.agent.providers import StaticLLMProvider
    from dojoagents.agent.runtime import Runtime
    from dojoagents.memory import Source, SkillContext, SkillJob, SkillOwner, SkillOrigin, SkillBinding, SkillReview, Conflict
    from dojoagents.memory.admin import PersonalMemory
    from dojoagents.sessions.models import SessionPrincipal, TurnQuery
    from tests.test_runtime_multi_agent_plan import _make_store
    from tests.memory.test_local_model import config

    rt = await Runtime.create(_make_store(config(tmp_path)))
    try:
        agent = rt.agent
        principal = SessionPrincipal("alice", "tenant")
        admin = PersonalMemory(agent.memory_sync_worker, principal)

        def req(session, stage="private"):
            return ChatRequest("偏好：简洁", session_id=session, principal=principal, memory_source=Source("alice", "user", stage=stage))

        draft = json.dumps(dict(description="internal description", instructions="confidential body", evidence=["简洁"]))
        agent.llm_provider = StaticLLMProvider([LLMResult("secret answer"), LLMResult(draft)])
        await agent.run(req("first"))
        (row,) = await admin.list()
        ctx = SkillContext("tenant", "alice", "financial")
        skills = rt.skill_lifecycle
        job = SkillJob("private operation", SkillOwner("user", "alice"), "guide", (SkillOrigin("memory", row["asset"], row["revision"]),))
        v = await skills.generate(ctx, job)
        await skills.generate(ctx, job)
        await skills.publish(ctx, v.version_id, SkillReview(v.content_hash, True, "private review"), 0)
        await skills.store.bind(ctx, v.skill_id, SkillBinding("user", "alice", "financial", ("private",)))
        agent.llm_provider = StaticLLMProvider([LLMResult("", [ToolCall("use-1", "skill_view", {"name": "guide"})]), LLMResult("ok")])
        await agent.run(req("second"))
        (turn,) = (await rt.session_service.turns(principal, "second", TurnQuery())).items
        events = [e for e in capture if e.run_id == turn.run_id]
        assert events and all(e.tenant_id == "tenant" and e.user_id == "alice" and e.harness_id == "financial" for e in events)

        def find(kind, op):
            return [e for e in events if isinstance(e, kind) and e.operation == op]

        assert find(MemoryEvent, "select")[0].items[0].revision_id == row["revision"]
        assert len(find(MemoryEvent, "project")) == 1
        assert len(find(MemoryEvent, "delivered")) == 2
        assert len({e.invocation_id for e in find(MemoryEvent, "delivered")}) == 2
        assert len(find(SkillEvent, "catalog")) == 1
        assert find(SkillEvent, "catalog")[0].skills[0].version_id == v.version_id
        (loaded,) = find(SkillEvent, "read")
        (sent,) = find(SkillEvent, "delivered")
        assert sent.call_id == loaded.call_id == "use-1"
        assert sent.skills == loaded.skills and sent.skills[0].resource_id == "main"
        assert sent.invocation_id == find(MemoryEvent, "delivered")[-1].invocation_id
        assert {e.operation for e in events} >= {"run", "disposition", "extract", "consolidate", "commit"}
        assert [e.status for e in capture if e.operation == "generate"] == ["succeeded", "skipped"]
        assert len({e.event_id for e in capture}) == len(capture)
        await agent.run(req("review", "guardian"))
        assert not any(e.operation == "delivered" and e.session_id == "review" for e in capture)
        assert any(e.status == "skipped" and e.operation == "project" and e.session_id == "review" for e in capture)
        (row,) = await admin.list()
        args = (row["asset"], row["revision"], "private key", "详细")
        await admin.change(*args)
        await admin.change(*args)
        with pytest.raises(Conflict):
            await admin.change(row["asset"], row["revision"], "other", "详细")
        (row,) = await admin.list()
        await admin.change(row["asset"], row["revision"], "forget-id")
        assert [e.status for e in capture if e.command == "correct"] == ["succeeded", "skipped", "conflict"]
        assert any(e.command == "forget" and e.epoch == 1 for e in capture)
        raw = json.dumps([asdict(e) for e in capture], ensure_ascii=False, allow_nan=False)
        for secret in [
            "简洁",
            "详细",
            "secret answer",
            "confidential body",
            "internal description",
            "private operation",
            "private review",
            "private key",
        ]:
            assert secret not in raw
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_outcomes_and_task_local_correlation(capture):
    import anyio
    from dojoagents.agent.telemetry import bind_run_id
    from dojoagents.memory.telemetry import bind_activity, memory_call

    async def work(name):
        with bind_run_id(name), bind_activity(tenant_id="org-" + name):
            with memory_call("command", command="list"):
                await anyio.sleep(0)

    async with anyio.create_task_group() as group:
        for name in ("alice", "bob"):
            group.start_soon(work, name)
    assert {(e.run_id, e.tenant_id) for e in capture} == {("alice", "org-alice"), ("bob", "org-bob")}
    with pytest.raises(PermissionError):
        with memory_call("read"):
            raise PermissionError("sensitive access reason")
    assert capture[-1].status == "denied" and capture[-1].run_id == ""
    with anyio.CancelScope() as scope:
        with memory_call("extract"):
            scope.cancel()
            await anyio.sleep(0)
    assert scope.cancelled_caught and capture[-1].status == "cancelled"
    assert "sensitive" not in repr(capture)


@pytest.mark.asyncio
async def test_failed_model_call_does_not_report_delivery(tmp_path, capture):
    from dojoagents.agent.models import ChatRequest, LLMResult
    from dojoagents.agent.providers import StaticLLMProvider
    from dojoagents.agent.runtime import Runtime
    from dojoagents.memory import Source
    from tests.test_runtime_multi_agent_plan import _make_store
    from tests.memory.test_local_model import config
    from unittest.mock import AsyncMock

    rt = await Runtime.create(_make_store(config(tmp_path)))
    try:
        agent = rt.agent
        agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        await agent.run(ChatRequest("偏好：简洁", session_id="A", user_id="alice", memory_source=Source("alice", "user")))
        agent.llm_provider.chat = AsyncMock(side_effect=RuntimeError("sensitive message"))
        with pytest.raises(RuntimeError):
            await agent.run(ChatRequest("hello", session_id="B", user_id="alice", memory_source=Source("alice", "user")))
        relevant = [e for e in capture if e.session_id == "B"]
        assert any(e.operation == "project" and e.count == 1 for e in relevant)
        assert not any(e.operation == "delivered" for e in relevant)
        assert any(e.operation == "run" and e.status == "failed" for e in relevant)
        assert "sensitive message" not in repr(relevant)
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_no_false_positive_for_truncated_resource(capture):
    from dojoagents.agent.models import ChatRequest
    from dojoagents.agent.telemetry import SkillRef
    from dojoagents.memory.telemetry import observe_run, bind_tool, remember_read, model_response

    with observe_run(ChatRequest("secret", session_id="a", user_id="u"), "harness", "turn", None):
        with bind_tool("tool"):
            remember_read("sensitive method", SkillRef("guide", "v1", resource_id="main"))
        model_response([{"role": "tool", "tool_call_id": "tool", "content": "truncated"}], "a")
        model_response([{"role": "tool", "tool_call_id": "other", "content": "sensitive method"}], "b")
        model_response([{"role": "tool", "tool_call_id": "tool", "content": "sensitive method"}], "c")
    assert [e.invocation_id for e in capture if e.operation == "delivered"] == ["c"]
    assert "sensitive" not in repr(capture)


@pytest.mark.asyncio
async def test_model_usage_metrics_exclude_source_and_model_text(capture):
    from dojoagents.agent.providers import StaticLLMProvider
    from dojoagents.agent.models import LLMResult
    from dojoagents.memory.inference import RuntimeExtractionModel, ExtractionError

    adapter = StaticLLMProvider(
        [
            LLMResult('{"value":"private result"}', metadata={"usage": {"prompt_tokens": 13, "completion_tokens": 7}}),
            LLMResult("invalid JSON"),
        ]
    )
    await RuntimeExtractionModel(lambda: (adapter, "model")).generate("secret", "private input")
    with pytest.raises(ExtractionError):
        await RuntimeExtractionModel(lambda: (adapter, "model"), skill=True).generate("secret", "private input")
    success, failure = capture
    assert isinstance(success, MemoryEvent) and success.input_tokens == 13 and success.output_tokens == 7
    assert isinstance(failure, SkillEvent) and failure.status == "failed"
    assert "private" not in repr(capture) and "invalid JSON" not in repr(capture)


@pytest.mark.asyncio
async def test_async_reconciliation_attributes_job_to_original_turn(tmp_path, capture):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dojoagents.agent.models import ChatRequest
    from dojoagents.agent.telemetry import bind_run_id
    from dojoagents.config.models import MemoryConfig
    from dojoagents.harnesses.built_in.financial.memory import FinancialMemoryProvider
    from dojoagents.memory import MemoryPolicySpec, Source
    from dojoagents.memory.jobs import ScopedWorker
    from dojoagents.memory.stores.local_store import LocalMemoryStore
    from dojoagents.sessions.models import TurnRecord, TurnPage, SessionPrincipal

    service = AsyncMock()
    service.get_checkpoint.return_value = None
    service.put_checkpoint.return_value = SimpleNamespace(version=1)
    user = SessionPrincipal("alice", "tenant")
    worker = ScopedWorker(
        service,
        LocalMemoryStore(tmp_path),
        MemoryPolicySpec("financial", "1", FinancialMemoryProvider()),
        MemoryConfig(mode="scoped", extract=True),
    )
    request = ChatRequest("偏好：详细", session_id="s", principal=user, memory_source=Source("alice", "user"))
    turn = TurnRecord("uid", "s", "original", "t", 1, {"message": request.message}, "", memory_source=worker.describe(request))
    service.turns.return_value = TurnPage((turn,))
    with bind_run_id("later"):
        assert await worker.sync_pending(user, "s") == 1
    jobs = [e for e in capture if e.operation in ("job", "extract", "consolidate", "commit")]
    assert len(jobs) == 4 and all(e.run_id == "original" and e.turn_id == "t" and e.origin == "job" and e.job_id for e in jobs)


@pytest.mark.asyncio
async def test_read_denial_has_no_untrusted_skill_name(capture):
    from dojoagents.memory.skill_manager import SkillManager, SkillCatalog
    from dojoagents.tools.skill_manage import SkillViewTool

    result = await SkillViewTool(SkillManager(catalog=SkillCatalog([]))).handle_call({"name": "user-supplied-secret"})
    assert not result["metadata"]["ok"]
    (event,) = capture
    assert event.operation == "read" and event.status == "unavailable"
    assert "user-supplied-secret" not in repr(event)


@pytest.mark.asyncio
async def test_scoped_disabled_and_budget_have_distinct_reasons(tmp_path, capture):
    from dataclasses import replace
    from dojoagents.agent.models import ChatRequest, LLMResult
    from dojoagents.agent.providers import StaticLLMProvider
    from dojoagents.agent.runtime import Runtime
    from dojoagents.memory import Source
    from tests.test_runtime_multi_agent_plan import _make_store
    from tests.memory.test_local_model import config

    cfg = config(tmp_path)
    for label, recall in [("first", True), ("off", False), ("budget", True)]:
        rt = await Runtime.create(_make_store(replace(cfg, memory=replace(cfg.memory, recall=recall, token_budget=1))))
        try:
            rt.agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
            await rt.agent.run(ChatRequest("偏好：简洁", session_id=label, user_id="alice", memory_source=Source("alice", "user")))
        finally:
            await rt.shutdown()
    assert any(e.session_id == "off" and e.reason == "recall_disabled" for e in capture)
    assert any(e.session_id == "budget" and e.operation == "select" and e.reason == "budget" and e.input_count == 1 and not e.items for e in capture)
    assert not any(e.operation == "delivered" for e in capture)


@pytest.mark.asyncio
async def test_legacy_summary_does_not_emit_name_or_text(tmp_path, capture):
    from dojoagents.harnesses.built_in.financial.memory.skill_summary import SkillSummaryMemoryProvider

    provider = SkillSummaryMemoryProvider(tmp_path)
    await provider.initialize("session-1")
    await provider.on_session_end([{"content": "confidential answer"}])
    (event,) = capture
    assert event.operation == "generate" and event.dispatch == "legacy"
    assert event.session_id == "session-1" and event.count == 1
    assert "generated-" not in repr(event) and "confidential" not in repr(event)
