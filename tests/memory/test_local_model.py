import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from dojoagents.agent.models import ChatRequest, LLMResult
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.agent.runtime import Runtime
from dojoagents.config.models import AgentsConfig, MemoryConfig, SessionsConfig, StoreProviderConfig
from dojoagents.memory import Scope, Source, Selection
from dojoagents.memory.admin import PersonalMemory
from dojoagents.memory.stores.local import LocalBackend
from dojoagents.sessions.models import SessionPrincipal
from tests.test_runtime_multi_agent_plan import _make_store


def config(tmp_path):
    return AgentsConfig(
        memory=MemoryConfig(mode="scoped", extract=True, recall=True, root=str(tmp_path / "fallback")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )


@pytest.mark.asyncio
async def test_model_extracts_from_only_the_committed_statement_into_registered_store(tmp_path, monkeypatch):
    from dojoagents.harnesses.built_in.financial import FinancialHarness

    cfg = config(tmp_path)
    store = LocalBackend(tmp_path / "custom")
    factory = AsyncMock(return_value=store)
    configure = FinancialHarness.configure

    def configure_with_store(self, builder, context):
        configure(self, builder, context)
        builder.set_memory_store(factory)

    monkeypatch.setattr(FinancialHarness, "configure", configure_with_store)
    runtime = await Runtime.create(_make_store(cfg))
    try:
        agent = runtime.agent
        principal = SessionPrincipal("alice")
        text = "我希望你今后默认用中文回复，先给结论。"
        payload = {
            "candidates": [
                {"key": "language", "value": "zh", "evidence": "今后默认用中文回复"},
                {"key": "ordering", "value": "conclusion_first", "evidence": "先给结论"},
            ]
        }
        agent.llm_provider = StaticLLMProvider([LLMResult("assistant secret"), LLMResult(json.dumps(payload))])
        response = await agent.run(ChatRequest(text, principal=principal, session_id="a", memory_source=Source("alice", "user"), context={"noise": "context secret"}))
        assert response.content == "assistant secret"
        factory.assert_awaited_once()
        assert runtime.memory_store is agent.memory_sync_worker.store is store and not (tmp_path / "fallback").exists()
        chat, extraction = agent.llm_provider.calls
        assert extraction["tools"] == [] and not extraction["stream"]
        assert extraction["model"] == chat["model"]
        assert len(extraction["messages"]) == 2
        assert json.loads(extraction["messages"][1]["content"])["source_text"] == text
        assert "secret" not in str(extraction)
        assert not await agent.memory_sync_worker.sync_pending(principal, "a")
        assert len(agent.llm_provider.calls) == 2
        snapshot = await store.snapshot(Scope("default", "alice"))
        assert len(await store.search(snapshot, Selection("financial", "1", "presentation", "L1"))) == 2
        rows = await PersonalMemory(agent.memory_sync_worker, principal).list()
        assert {row["value"] for row in rows} == {"zh", "conclusion_first"}
        assert {text[row["evidence_start"] : row["evidence_end"]] for row in rows} == {"今后默认用中文回复", "先给结论"}
    finally:
        await runtime.shutdown()
    factory.return_value = LocalBackend(tmp_path / "custom")
    runtime = await Runtime.create(_make_store(cfg))
    try:
        agent = runtime.agent
        agent.llm_provider = StaticLLMProvider([LLMResult("ok"), LLMResult('{"candidates":[]}')])
        await agent.run(ChatRequest("hello", principal=principal, session_id="b", memory_source=Source("alice", "user")))
        assert "conclusion_first" in str(agent.llm_provider.calls[0]["messages"])
        assert json.loads(agent.llm_provider.calls[1]["messages"][1]["content"]) == {"source_text": "hello"}
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_failed_model_output_stays_pending_then_recovers_once(tmp_path):
    runtime = await Runtime.create(_make_store(config(tmp_path)))
    try:
        agent = runtime.agent
        principal = SessionPrincipal("alice")
        text = "以后希望默认用中文回复"
        agent.llm_provider = StaticLLMProvider([LLMResult("ok"), LLMResult('{"candidates":[{"key":"language","value":"en","evidence":"invented"}]}')])
        result = await agent.run(ChatRequest(text, principal=principal, session_id="s", memory_source=Source("alice", "user")))
        assert result.content == "ok"
        worker = agent.memory_sync_worker
        scope = Scope("default", "alice")
        snapshot = await worker.store.snapshot(scope)
        assert len(await worker.store.pending(snapshot, worker.namespace)) == 1
        assert not snapshot.data["members"]
        agent.llm_provider = StaticLLMProvider([LLMResult('{"candidates":[{"key":"language","value":"zh","evidence":"默认用中文"}]}')])
        assert await worker.sync_pending(principal, "s") == 1
        assert await worker.sync_pending(principal, "s") == 0
        assert len(agent.llm_provider.calls) == 1
        (row,) = await PersonalMemory(worker, principal).list()
        assert row["value"] == "zh"
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_licensed_memory_uses_registered_store_and_never_sends_chat_to_extraction(tmp_path):
    from time import time
    from dojoagents.memory import RunContext
    from dojoagents.memory.interfaces.store import digest
    from dojoagents.harnesses.built_in.financial.memory import FinancialKnowledgeProvider

    runtime = Runtime.compose(_make_store(config(tmp_path)))
    evidence = "Compare the recipient against the issuer before computing proceeds."
    resolve = AsyncMock(return_value=evidence)
    store = LocalBackend(tmp_path / "licensed", authorize=lambda ctx, op: ctx.actor == "alice")
    policy = replace(runtime.capabilities.memory_policy, rsi=FinancialKnowledgeProvider(resolve))
    runtime.capabilities = replace(runtime.capabilities, memory_store=store, memory_policy=policy)
    await runtime.startup()
    try:
        agent = runtime.agent
        source = Source(
            "feed",
            "tool",
            purpose="research",
            stage="objective",
            licensed=True,
            verified_ref="example",
            grant_ref="grant",
            source_hash=digest(evidence),
            target_kind="method",
        )
        proposal = {
            "key": "recipient-check",
            "value": "Verify the recipient before deriving net financing.",
            "evidence": ["Compare the recipient"],
        }
        agent.llm_provider = StaticLLMProvider([LLMResult("private answer"), LLMResult(json.dumps(proposal))])
        await agent.run(ChatRequest("private request", session_id="s", user_id="alice", memory_source=source))
        chat, extraction = agent.llm_provider.calls
        assert "private request" in str(chat["messages"])
        assert "private" not in extraction["messages"][1]["content"] and evidence in extraction["messages"][1]["content"]
        assert "grant" not in extraction["messages"][1]["content"]
        assert resolve.await_count == 2
        ctx = RunContext("default", "alice", "", "review", "financial", "review", "research", time())
        db = LocalBackend(tmp_path / "licensed", authorize=lambda *_: True).current_items(ctx.scope)
        (row,) = await db.inspect(ctx)
        assert row["status"] == "PENDING" and row["body"] == proposal["value"]
        assert not (await agent.memory_manager.lookup_knowledge(ctx, "method")).items
        from dojoagents.memory import ItemRef

        ref = ItemRef(ctx.scope, row["knowledge_id"], row["content_sha256"])
        await db.review(ctx, ref, activate=True)
        active = await agent.memory_manager.lookup_knowledge(replace(ctx, run_id="next", as_of=time()), "method")
        assert active.items == ((ref, proposal["value"]),)
        assert not (tmp_path / "fallback").exists()
        assert not (await store.snapshot(ctx.scope)).data["members"]
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_configured_openai_provider_receives_isolated_model_request(tmp_path, monkeypatch):
    import httpx
    import openai
    from dojoagents.config.models import LLMConfig, LLMProviderConfig

    calls = []

    async def transport(request):
        body = json.loads(request.content)
        calls.append(body)
        if body["stream"]:
            chunk = {"id": "r", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        content = json.dumps({"candidates": [{"key": "format", "value": "table", "evidence": "prefer tables"}]})
        return httpx.Response(200, json={"id": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]})

    client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: client(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport))))
    llm = LLMConfig(
        default="openai",
        providers={"openai": LLMProviderConfig(model="test-model", api_key="test", base_url="https://fixture.invalid/v1", context_lookup_mode="local", context_window=32768)},
    )
    runtime = await Runtime.create(_make_store(replace(config(tmp_path), llm_provider=llm)))
    try:
        agent = runtime.agent
        await agent.run(ChatRequest("I always prefer tables for comparisons.", user_id="alice", session_id="s", memory_source=Source("alice", "user")))
        assert [body["stream"] for body in calls] == [True, False]
        assert calls[1]["model"] == "test-model" and not calls[1].get("tools")
        (row,) = await PersonalMemory(agent.memory_sync_worker, SessionPrincipal("alice")).list()
        assert row["value"] == "table"
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "disabled", "sensitive", "template", "holdout", "transient"])
async def test_private_extraction_requires_authorized_committed_source(tmp_path, mode):
    cfg = config(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, dispatch="managed" if mode == "managed" else "local", extract=mode != "disabled"))
    runtime = await Runtime.create(_make_store(cfg))
    try:
        agent = runtime.agent
        agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        text = "密码：synthetic" if mode == "sensitive" else "以后默认用中文"
        source = Source("alice", "template" if mode == "template" else "user", holdout=mode == "holdout")
        await agent.run(ChatRequest(text, user_id="alice", session_id="s", memory_source=source, metadata={"persist_session": mode != "transient"}))
        assert len(agent.llm_provider.calls) == 1
        if mode == "managed":
            assert runtime.memory_store is None and not (tmp_path / "fallback").exists()
        else:
            assert not await PersonalMemory(agent.memory_sync_worker, SessionPrincipal("alice")).list()
    finally:
        await runtime.shutdown()
