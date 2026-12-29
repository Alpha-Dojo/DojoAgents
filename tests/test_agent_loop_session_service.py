import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from strands.types.exceptions import EventLoopException
from unittest.mock import AsyncMock, patch

from dojoagents.agent.loop import AgentLoop, GuardrailHaltException
from dojoagents.agent.events import AgentEventSink
from dojoagents.agent.models import ChatRequest, LLMResult, ToolCall
from dojoagents.agent.providers import ProviderReadTimeout, StaticLLMProvider
from dojoagents.config.models import (
    AgentConfig,
    SessionRuntimeConfig,
    SessionsConfig,
    StoreProviderConfig,
)
from dojoagents.dojo_extensions.registry import DojoExtensionRegistry
from dojoagents.harnesses import CapabilityConflictError, HarnessBuilder, HarnessDescriptor, HarnessRuntime
from dojoagents.memory.manager import MemoryManager
from dojoagents.sessions.blobs.file import FileBlobStore
from dojoagents.sessions.models import (
    BeginRunCommand,
    ContextUsageQuery,
    HistoryQuery,
    SessionCreateSpec,
    SessionListQuery,
    SessionPrincipal,
    TurnQuery,
    UsageQuery,
)
from dojoagents.sessions.compat.strands import strands_to_canonical
from dojoagents.sessions.service import SessionService
from dojoagents.sessions.errors import SessionLeaseLostError
from dojoagents.sessions.stores.file import FileSessionStore
from dojoagents.skills.manager import SkillManager
from dojoagents.tools.code_execution_tool import get_code_execution_spec
from dojoagents.tools.executor import ToolExecutor
from dojoagents.tools.registry import ToolRegistry, ToolSpec
from dojoagents.tools.sandbox import SandboxPolicy


class FailingProvider:
    name = "failing"

    async def chat(self, *args, **kwargs):
        raise RuntimeError("model failed")


class BlockingProvider:
    name = "blocking"

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, *args, **kwargs):
        self.started.set()
        await self.release.wait()
        return LLMResult("hello")


async def _service(tmp_path, *, runtime_config=None):
    store = FileSessionStore(tmp_path / "sessions", cursor_secret=b"secret")
    blobs = FileBlobStore(tmp_path / "blobs")
    config = SessionsConfig(
        store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
        blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        runtime=runtime_config or SessionRuntimeConfig(),
    )
    service = SessionService(store=store, blob_store=blobs, config=config)
    await service.startup()
    return service


def _loop(provider, service):
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_guardrails=False,
            enable_context_compression=False,
        ),
        session_service=service,
        harness_descriptor=HarnessDescriptor("minimal", "1", "Minimal"),
    )
    config = getattr(service, "config", None)
    store_root = getattr(getattr(config, "store", None), "options", {}).get("root")
    if store_root:
        loop.model_context_registry.cache_path = Path(store_root) / "model_limits.json"
    return loop


@pytest.mark.asyncio
async def test_success_commits_one_canonical_turn_and_terminal_run(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    loop = _loop(
        StaticLLMProvider(
            [
                LLMResult(
                    "hello",
                    metadata={"reasoning_content": "I should answer directly."},
                )
            ]
        ),
        service,
    )

    response = await loop.run(
        ChatRequest(
            "hi",
            session_id="s1",
            principal=principal,
            runtime_content=[{"type": "text", "text": "transient runtime content"}],
        )
    )

    sessions = await service.list_sessions(principal, SessionListQuery())
    turns = await service.turns(principal, "s1", TurnQuery())
    runs = await service.list_runs(principal, "s1")
    history = await service.history(principal, "s1", HistoryQuery())
    usage = await service.usage(principal, "s1", UsageQuery())
    context_usage = await service.context_usage(
        principal,
        "s1",
        ContextUsageQuery(),
    )
    assert response.content == "hello"
    assert sessions.items[0].harness_id == "minimal"
    assert len(turns.items) == 1
    assert turns.items[0].input == {"message": "hi", "context": {}}
    assert turns.items[0].output == {"content": "hello"}
    assert [message.role for message in history.items] == ["user", "assistant"]
    assert history.items[0].content == [{"type": "text", "text": "hi"}]
    assert history.items[1].content == [
        {
            "type": "reasoning",
            "text": "I should answer directly.",
        },
        {"type": "text", "text": "hello"},
    ]
    assert "transient runtime content" not in repr(turns.items)
    assert "transient runtime content" not in repr(history.items)
    assert runs[0].status == "completed"
    assert response.metadata["usage"]["total_tokens"] > 0
    assert usage.calls == 1
    assert usage.records[0].turn_id == turns.items[0].turn_id
    assert usage.records[0].category == "agent_inference"
    assert usage.records[0].quality == "estimated"
    assert context_usage.latest is not None
    assert context_usage.latest.invocation_id == usage.records[0].invocation_id
    assert {item.category for item in context_usage.latest.components} >= {
        "system_prompt",
        "conversation",
    }
    await service.shutdown()


@pytest.mark.asyncio
async def test_canonical_history_persists_and_replays_complete_tool_transcript(
    tmp_path,
):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="call-1", name="quote", arguments={"ticker": "AAPL"})],
                metadata={"reasoning_content": "I should fetch the quote first."},
            ),
            LLMResult(content="AAPL is 123.4"),
            LLMResult(content="follow-up complete"),
        ]
    )
    loop = _loop(provider, service)

    async def quote(args):
        return {"content": "123.4"}

    loop.tool_executor.registry.register(
        ToolSpec(
            name="quote",
            description="Return a quote.",
            parameters={"type": "object", "properties": {"ticker": {"type": "string"}}},
            handler=quote,
        )
    )

    await loop.run(ChatRequest("price?", session_id="s1", principal=principal))
    history = await service.history(principal, "s1", HistoryQuery())

    assert [message.role for message in history.items] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert history.items[1].content[0] == {
        "type": "reasoning",
        "text": "I should fetch the quote first.",
    }
    assert history.items[1].content[1] == {
        "type": "tool_use",
        "id": "call-1",
        "name": "quote",
        "input": {"ticker": "AAPL"},
    }
    assert history.items[1].schema_version == 2
    assert history.items[1].raw_provider_payload["content"][0] == {"reasoningContent": {"reasoningText": {"text": "I should fetch the quote first."}}}
    assert history.items[2].content[0]["type"] == "tool_result"
    assert history.items[2].content[0]["tool_use_id"] == "call-1"
    assert history.items[2].content[0]["name"] == "quote"
    assert history.items[2].content[0]["content"] == [{"type": "text", "text": "123.4"}]
    message_paths = sorted((tmp_path / "sessions" / "session_s1" / "agents" / "agent_dojo-agent" / "messages").glob("message_*.json"))
    assert [path.name for path in message_paths] == [
        "message_1.json",
        "message_2.json",
        "message_3.json",
        "message_4.json",
    ]
    state = json.loads((tmp_path / "sessions" / "state.json").read_text(encoding="utf-8"))["data"]
    assert "messages" not in state

    await loop.run(ChatRequest("and now?", session_id="s1", principal=principal))
    replayed = provider.calls[2]["messages"]
    replayed_tool_call = next(message for message in replayed if message.get("role") == "assistant" and message.get("tool_calls"))
    replayed_tool_result = next(message for message in replayed if message.get("role") == "tool")
    assert replayed_tool_call["tool_calls"][0]["id"] == "call-1"
    assert replayed_tool_result == {
        "role": "tool",
        "name": "quote",
        "tool_call_id": "call-1",
        "content": "123.4",
    }
    await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_format", ["delta", "snapshot"])
async def test_gemini_gateway_uses_complete_tool_arguments_for_execution_and_replay(tmp_path, stream_format):
    import httpx

    from dojoagents.agent.provider_factory import build_llm_provider
    from dojoagents.config.loader import _to_config

    cfg = _to_config(
        {
            "llm_provider": {
                "providers": {
                    "gemini": {
                        "base_url": "https://gateway.test/v1beta",
                        "api_key": "test-key",
                        "options": {"stream_format": stream_format},
                    }
                }
            }
        }
    )
    provider = build_llm_provider("gemini", cfg.llm_provider.providers["gemini"])
    service = await _service(tmp_path)
    loop = _loop(provider, service)
    loop.model_context_registry.resolve = AsyncMock(return_value=32768)

    expected_args = {"symbol": "A", "optional": None}
    executed = []

    async def lookup(args):
        executed.append(args)
        return {"content": "Found A"}

    loop.tool_executor.registry.register(ToolSpec("lookup", "Read a record", {"type": "object"}, lookup))
    expected_call = {"id": "lookup-1", "name": "lookup", "args": expected_args}
    first_frames = [
        {"functionCall": {"id": "lookup-1", "name": "lookup", "args": '{"symbol":'}, "thoughtSignature": "tool-signature"},
        {"functionCall": {"id": "lookup-1", "name": None, "args": '"A","optional":null}'}, "thoughtSignature": None},
        {"functionCall": None},
    ]
    requests = []

    def respond(request):
        assert request.url.path.endswith(":streamGenerateContent")
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            parts = first_frames
        else:
            assert len(requests) == 2
            assert body["contents"][-2]["parts"] == [{"functionCall": expected_call, "thoughtSignature": "tool-signature"}]
            assert body["contents"][-1]["parts"] == [{"functionResponse": {"id": "lookup-1", "name": "lookup", "response": {"content": "Found A"}}}]
            parts = [{"text": "Done."}]
        frames = [json.dumps({"candidates": [{"content": {"role": "model", "parts": [part]}}]}) for part in parts]
        frames.append('{"candidates":[{"finishReason":"STOP"}]}')
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(f"data: {frame}\n\n" for frame in frames))

    client = httpx.AsyncClient
    try:
        with patch.object(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)):
            result = await loop.run(ChatRequest("Read the record", session_id="s1", principal=SessionPrincipal("alice")))
        assert result.content == "Done."
        assert executed == [expected_args]
        assert len(requests) == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_parallel_tools_checkpoint_each_transcript_message_once(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"call-{index}",
                        name="quote",
                        arguments={"ticker": ticker, "delay": delay},
                    )
                    for index, (ticker, delay) in enumerate(
                        (
                            ("AAPL", 0.04),
                            ("MSFT", 0.01),
                            ("NVDA", 0.03),
                            ("GOOG", 0.02),
                        ),
                        start=1,
                    )
                ],
            ),
            LLMResult(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call-5",
                        name="quote",
                        arguments={"ticker": "AMZN", "delay": 0.0},
                    )
                ],
            ),
            LLMResult(content="batch complete"),
        ]
    )
    loop = _loop(provider, service)

    async def quote(args):
        await asyncio.sleep(args["delay"])
        return {"content": args["ticker"]}

    loop.tool_executor.registry.register(
        ToolSpec(
            name="quote",
            description="Return a quote.",
            parameters={"type": "object"},
            handler=quote,
        )
    )

    original_append = service._store.append_run_messages
    with patch.object(
        service._store,
        "append_run_messages",
        wraps=original_append,
    ) as append_messages:
        response = await loop.run(ChatRequest("prices?", session_id="s-parallel", principal=principal))
    history = await service.history(principal, "s-parallel", HistoryQuery())

    assert response.content == "batch complete"
    assert append_messages.await_count == len(history.items)
    assert [message.role for message in history.items] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert {block["tool_use_id"] for message in history.items if message.role == "user" for block in message.content if block["type"] == "tool_result"} == {
        "call-1",
        "call-2",
        "call-3",
        "call-4",
        "call-5",
    }
    tools = await service.load_run_tools(
        principal,
        (await service.list_runs(principal, "s-parallel"))[0].run_id,
    )
    assert len(tools) == 5
    assert all(item.state == "succeeded" for item in tools)
    await service.shutdown()


@pytest.mark.asyncio
async def test_tool_does_not_start_when_message_checkpoint_fails(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="call-1", name="quote", arguments={"ticker": "AAPL"})],
                metadata={"reasoning_content": "I should fetch the quote first."},
            ),
            LLMResult(content="done"),
        ]
    )
    loop = _loop(provider, service)
    executed = 0

    async def quote(args):
        nonlocal executed
        executed += 1
        return {"content": args["ticker"]}

    loop.tool_executor.registry.register(
        ToolSpec(
            name="quote",
            description="Return a quote.",
            parameters={"type": "object"},
            handler=quote,
        )
    )

    original_append = service._store.append_run_messages
    checkpoint_count = 0

    async def fail_assistant_checkpoint(*args, **kwargs):
        nonlocal checkpoint_count
        checkpoint_count += 1
        if checkpoint_count == 2:
            raise RuntimeError("message checkpoint failed")
        return await original_append(*args, **kwargs)

    with patch.object(service._store, "append_run_messages", side_effect=fail_assistant_checkpoint):
        with pytest.raises(EventLoopException, match="message checkpoint failed"):
            await loop.run(ChatRequest("price?", session_id="s-checkpoint", principal=principal))

    assert checkpoint_count == 2
    assert executed == 0
    assert (
        await service.load_run_tools(
            principal,
            (await service.list_runs(principal, "s-checkpoint"))[0].run_id,
        )
        == ()
    )
    await service.shutdown()


@pytest.mark.anyio
async def test_bedrock_tool_continuation_stays_out_of_session_history(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from dojoagents.agent import bedrock_provider as br
    from dojoagents.config.models import LLMProviderConfig

    model = "global.openai.gpt-6.3-astra"
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    requests = []
    executed = []

    def events(turn):
        yield {"messageStart": {"role": "assistant"}}
        if turn == 1:
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "private-thinking"}}}}
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "private-signature"}}}}
            yield {"contentBlockStop": {"contentBlockIndex": 0}}
        if turn <= 2:
            index = int(turn == 1)
            yield {"contentBlockDelta": {"contentBlockIndex": index, "delta": {"text": "Checking."}}}
            yield {"contentBlockStop": {"contentBlockIndex": index}}
            use = {"name": "lookup", "toolUseId": f"lookup_{turn}"}
            yield {"contentBlockStart": {"contentBlockIndex": index + 1, "start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"contentBlockIndex": index + 1, "delta": {"toolUse": {"input": json.dumps({"n": turn})}}}}
            yield {"contentBlockStop": {"contentBlockIndex": index + 1}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Done."}}}
            yield {"contentBlockStop": {"contentBlockIndex": 0}}
            yield {"messageStop": {"stopReason": "end_turn"}}

    def invoke(**body):
        requests.append(body["messages"])
        return {"stream": events(len(requests))}

    async def lookup(args):
        executed.append(args["n"])
        return "42"

    client.converse_stream.side_effect = invoke
    service = await _service(tmp_path)
    loop = _loop(br.BedrockNativeProvider(LLMProviderConfig(model=model, api_key="fake", max_retries=0)), service)
    loop.config = replace(loop.config, model=model)
    loop.model_context_registry.resolve = AsyncMock(return_value=128000)
    loop.tool_executor.registry.register(ToolSpec("lookup", "Lookup", {"type": "object", "properties": {"n": {"type": "integer"}}}, lookup))
    request = ChatRequest("check twice", principal=SessionPrincipal("alice"), session_id="private")
    try:
        answer = await loop.run(request)
        assert executed == [1, 2] and len(requests) == 3
        for wire in requests[1:]:
            assert wire[1]["content"][0] == {"reasoningContent": {"reasoningText": {"text": "private-thinking", "signature": "private-signature"}}}
        history = await service.history(request.principal, request.session_id, HistoryQuery())
        assert "private-thinking" not in repr((history, answer, request))
        assert "private-signature" not in repr((history, answer, request))
        await loop.run(replace(request, message="new turn"))
        assert "reasoningContent" not in repr(requests[-1])
    finally:
        await service.shutdown()


@pytest.mark.anyio
async def test_image_turn_allows_calculation_but_not_nested_excluded_tools(tmp_path):
    service = await _service(tmp_path)
    code = """ocf, capex, revenue = 120, 85, 300
fcf = ocf - capex
print(fcf, f'{fcf / revenue:.2%}')
print('terminal allowed:', dojo_tools.call_tool('terminal')['ok'])
"""
    provider = StaticLLMProvider([LLMResult("", [ToolCall("calc", "execute_code", {"code": code})]), LLMResult("done")])
    loop = _loop(provider, service)
    loop.config = replace(loop.config, enable_guardrails=True)
    registry = loop.tool_executor.registry
    loop.tool_executor.sandbox = SandboxPolicy(timeout_seconds=15)

    async def probe(args):
        return {"content": "called"}

    for name in ("terminal", "code_execution", "write_file", "patch"):
        registry.register(ToolSpec(name, name, {"type": "object"}, probe))
    registry.register(get_code_execution_spec(registry, loop.tool_executor.sandbox, preload_packages=()))
    principal = SessionPrincipal("alice")
    try:
        await loop.run(
            ChatRequest(
                "Calculate FCF and margin",
                session_id="s-image",
                principal=principal,
                runtime_content=[
                    {"type": "text", "text": "Calculate FCF and margin"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aQ=="}},
                ],
            )
        )
        assert [tool["name"] for tool in provider.calls[0]["tools"]] == ["execute_code"]
        result = next(m["content"] for m in provider.calls[1]["messages"] if m["role"] == "tool")
        assert "35 11.67%" in result
        assert "terminal allowed: False" in result
        await loop.run(ChatRequest("Next question", session_id="s-image", principal=principal))
        assert "terminal" in {tool["name"] for tool in provider.calls[-1]["tools"]}
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cancelled_before_tool_call_skips_durable_tool_finish(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call-blocked",
                        name="terminal",
                        arguments={"command": "echo blocked"},
                    )
                ],
            ),
            LLMResult(content="answered from image"),
        ]
    )
    loop = _loop(provider, service)
    sink = AgentEventSink(run_id="run-blocked", session_id="s-blocked")

    response = await loop.run(
        ChatRequest(
            "read image",
            session_id="s-blocked",
            principal=principal,
            runtime_content=[
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,aQ=="},
                }
            ],
        ),
        event_sink=sink,
    )

    assert response.content == "answered from image"
    assert (await service.get_run(principal, "run-blocked")).status == "completed"
    assert await service.load_run_tools(principal, "run-blocked") == ()
    history = await service.history(principal, "s-blocked", HistoryQuery())
    assert any(block.get("type") == "tool_result" for message in history.items for block in (message.content if isinstance(message.content, list) else ()))
    await service.shutdown()


@pytest.fixture
async def guarded_turn(tmp_path):
    service = await _service(tmp_path)
    provider = StaticLLMProvider([LLMResult("", [ToolCall("c1", "probe", {})]), LLMResult("recovered")])
    loop = _loop(provider, service)
    loop.config = replace(loop.config, enable_guardrails=True)
    loop.guardrails.same_tool_failure_halt_after = 1
    executed = []

    async def probe(args):
        executed.append(args)
        return {"ok": False, "error": "private diagnostic"}

    loop.tool_executor.registry.register(ToolSpec(name="probe", description="Probe", parameters={"type": "object"}, handler=probe))
    request = ChatRequest("check", session_id="s1", principal=SessionPrincipal("alice"), metadata={"_fail_on_tool_guardrail": True})
    try:
        yield loop, service, provider, request, executed
    finally:
        await service.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("strict", [True, False])
async def test_guardrail_finishes_last_tool_before_terminal_event(guarded_turn, strict):
    loop, service, provider, request, executed = guarded_turn
    sink = AgentEventSink(run_id="r1", session_id="s1")
    if strict:
        with pytest.raises(GuardrailHaltException):
            await loop.run(request, event_sink=sink)
    else:
        response = await loop.run(replace(request, metadata={}), event_sink=sink)
        assert response.metadata["stopped"] == "guardrail_halt"
    assert executed == [{}] and len(provider.calls) == 1
    (row,) = await service.load_run_tools(request.principal, "r1")
    assert row.state == "failed" and row.finished_at is not None
    run = await service.get_run(request.principal, "r1")
    turns = await service.turns(request.principal, "s1", TurnQuery())
    events = await service.read_events(request.principal, "r1", after_seq=0, limit=100)
    terminal = [e.event_type for e in events.items if e.event_type in {"done", "error"}]
    if strict:
        assert run.status == "failed" and not turns.items and terminal == ["error"]
        assert run.error["code"] == "agent_tool_guardrail_halted"
        assert "private diagnostic" not in str(run.error)
    else:
        assert run.status == "completed" and len(turns.items) == 1 and terminal == ["done"]


@pytest.mark.anyio
@pytest.mark.parametrize("same_batch", [True, False])
@pytest.mark.parametrize("strict", [True, False])
async def test_duplicate_tool_rejection_does_not_count_as_second_failure(guarded_turn, same_batch, strict):
    loop, service, _, request, executed = guarded_turn
    if not strict:
        request = replace(request, metadata={})
    loop.guardrails.same_tool_failure_halt_after = 2
    call = ToolCall("c1", "probe", {})
    batches = [[call, call]] if same_batch else [[call], [call]]
    loop.llm_provider = StaticLLMProvider([LLMResult("", batch) for batch in batches] + [LLMResult("recovered")])
    response = await loop.run(request, event_sink=AgentEventSink(run_id="r1", session_id="s1"))
    assert response.content == "recovered" and executed == [{}]
    (row,) = await service.load_run_tools(request.principal, "r1")
    assert row.state == "failed"


@pytest.mark.anyio
async def test_lease_lost_while_finishing_tool_prevents_retry_and_commit(guarded_turn):
    loop, service, provider, request, executed = guarded_turn
    loop.guardrails.same_tool_failure_halt_after = 2
    with patch.object(service, "finish_run_tool", side_effect=SessionLeaseLostError("fenced")) as finish:
        with pytest.raises(SessionLeaseLostError):
            await loop.run(request, event_sink=AgentEventSink(run_id="r1", session_id="s1"))
    assert finish.await_count == 1 and executed == [{}] and len(provider.calls) == 1
    assert (await service.get_run(request.principal, "r1")).status == "running"
    assert not (await service.turns(request.principal, "s1", TurnQuery())).items


@pytest.mark.asyncio
async def test_durable_history_replaces_empty_request_history(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider([LLMResult("first reply"), LLMResult("second reply")])
    loop = _loop(provider, service)

    await loop.run(
        ChatRequest(
            "first question",
            session_id="s1",
            principal=principal,
            metadata={"history": [{"role": "assistant", "content": "imported context"}]},
        )
    )
    assert any(message.get("role") == "assistant" and message.get("content") == "imported context" for message in provider.calls[0]["messages"])
    await loop.run(
        ChatRequest(
            "follow-up",
            session_id="s1",
            principal=principal,
            metadata={"history": []},
        )
    )

    assert any(message.get("role") == "assistant" and message.get("content") == "first reply" for message in provider.calls[1]["messages"])
    await service.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["default", "project", "empty", "error", "foreign", "internal", "pending"])
async def test_harness_history_policy_only_changes_model_replay(tmp_path, mode):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = StaticLLMProvider([LLMResult("original reply"), LLMResult("next reply")])
    loop = _loop(provider, service)
    builder = HarnessBuilder(loop.harness_descriptor)

    class Policy:
        async def project(self, *, principal, session_id, messages):
            assert principal.user_id == "alice" and session_id == "s1"
            assert [message.role for message in messages] == ["user", "assistant"]
            if mode == "error":
                raise PermissionError("history denied")
            if mode == "foreign":
                return (replace(messages[0], session_id="s2"),)
            if mode == "internal":
                return (replace(messages[0], visibility="internal"),)
            if mode == "pending":
                return (replace(messages[0], state="pending"),)
            if mode == "empty":
                return ()
            return (replace(messages[0], content=[{"type": "text", "text": "approved summary"}]),)

    try:
        await loop.run(ChatRequest("original question", session_id="s1", principal=principal))
        before = await service.history(principal, "s1", HistoryQuery())
        if mode != "default":
            builder.set_history_policy(Policy())
            with pytest.raises(CapabilityConflictError):
                builder.set_history_policy(Policy())
        loop.harness_runtime = HarnessRuntime(builder.build(), core_safety_prompt="safe", core_tool_authorizer=lambda *_: None, revalidate_tool_call=lambda call: call)
        request = ChatRequest("next question", session_id="s1", principal=principal, metadata={"history": [{"role": "user", "content": "untrusted fallback"}]})
        if mode in {"error", "foreign", "internal", "pending"}:
            with pytest.raises(PermissionError):
                await loop.run(request)
            assert len(provider.calls) == 1
            assert len(await service.list_runs(principal, "s1")) == 1
            return
        await loop.run(request)
        prompt = str(provider.calls[-1]["messages"])
        assert "next question" in prompt and "untrusted fallback" not in prompt
        assert ("original reply" in prompt) == (mode == "default")
        assert ("original question" in prompt) == (mode == "default")
        assert ("approved summary" in prompt) == (mode == "project")
        after = await service.history(principal, "s1", HistoryQuery())
        assert after.items[:2] == before.items
        assert [m.sequence for m in after.items] == [1, 2, 3, 4]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_model_exception_marks_canonical_run_failed(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    loop = _loop(FailingProvider(), service)

    with pytest.raises(RuntimeError, match="model failed"):
        await loop.run(ChatRequest("hi", session_id="s1", principal=principal))

    runs = await service.list_runs(principal, "s1")
    usage = await service.usage(principal, "s1", UsageQuery())
    assert len(runs) == 1
    assert runs[0].status == "failed"
    assert usage.calls == 1
    assert usage.records[0].status == "failed"
    assert usage.records[0].quality == "unavailable"
    await service.shutdown()


@pytest.mark.asyncio
async def test_gemini_read_timeout_emits_one_typed_persisted_error(tmp_path, monkeypatch):
    import httpx

    from dojoagents.agent.gemini_provider import GeminiNativeProvider
    from dojoagents.dashboard.sse import stream_persisted_run_events

    def timeout(request):
        raise httpx.ReadTimeout("read timed out", request=request)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: async_client(transport=httpx.MockTransport(timeout), **options))
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    sink = AgentEventSink(run_id="gemini-timeout", session_id="s1")
    loop = _loop(GeminiNativeProvider(api_key="test-key"), service)
    try:
        with pytest.raises(ProviderReadTimeout) as exc:
            await loop.run(ChatRequest("hi", session_id="s1", principal=principal), event_sink=sink)
        run = await service.get_run(principal, sink.run_id)
        assert run.status == "failed"
        assert run.error == exc.value.to_payload()
        errors = [event async for event in stream_persisted_run_events(service, principal, sink.run_id) if event["type"] == "error"]
        assert [event["code"] for event in errors] == [ProviderReadTimeout.code]
        assert [event["code"] for event in sink.events if event["type"] == "error"] == [ProviderReadTimeout.code]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_lease_loss_stops_without_attempting_another_terminal_write(tmp_path):
    canonical = AsyncMock()
    canonical.request = ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice"))
    canonical.event_sink = None
    canonical.commit.side_effect = SessionLeaseLostError("lost")
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service=object())
    loop.model_context_registry.cache_path = tmp_path / "model-limits.json"

    with patch("dojoagents.agent.session_run.CanonicalAgentRun.begin", return_value=canonical):
        with pytest.raises(SessionLeaseLostError):
            await loop.run(canonical.request)

    canonical.fail.assert_not_awaited()
    canonical.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_turn_uses_cancel_terminal_path_only():
    canonical = AsyncMock()
    canonical.request = ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice"))
    canonical.event_sink = None
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service=object())
    loop._run_core = AsyncMock(side_effect=asyncio.CancelledError())

    with patch("dojoagents.agent.session_run.CanonicalAgentRun.begin", return_value=canonical):
        with pytest.raises(asyncio.CancelledError):
            await loop.run(canonical.request)

    canonical.cancel.assert_awaited_once()
    canonical.fail.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_event_sink_and_canonical_run_share_one_run_id(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service)
    emitted = []
    sink = AgentEventSink(
        run_id="run-external",
        session_id="s1",
        emit=emitted.append,
    )

    await loop.run(
        ChatRequest("hi", session_id="s1", principal=principal),
        event_sink=sink,
    )

    runs = await service.list_runs(principal, "s1")
    events = await service.read_events(principal, "run-external", after_seq=0, limit=100)
    assert runs[0].run_id == "run-external"
    assert events.items
    assert all(event.payload["run_id"] == "run-external" for event in events.items)
    assert len(emitted) == len(sink.events)
    assert len(events.items) == len(sink.events)
    event_types = [event.event_type for event in events.items]
    assert event_types.count("context_usage_snapshot") == 2
    assert event_types[-2:] == ["turn_usage", "done"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_canonical_events_are_persisted_before_run_completes(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    provider = BlockingProvider()
    loop = _loop(provider, service)
    sink = AgentEventSink(run_id="run-live", session_id="s1")

    task = asyncio.create_task(
        loop.run(
            ChatRequest("hi", session_id="s1", principal=principal),
            event_sink=sink,
        )
    )
    await asyncio.wait_for(provider.started.wait(), timeout=2)

    page = None
    for _ in range(100):
        page = await service.read_events(principal, "run-live", after_seq=0, limit=100)
        if page.items:
            break
        await asyncio.sleep(0.01)

    assert page is not None
    assert page.items
    assert (await service.get_run(principal, "run-live")).status == "running"

    provider.release.set()
    response = await asyncio.wait_for(task, timeout=2)
    assert response.content == "hello"
    assert (await service.get_run(principal, "run-live")).status == "completed"
    await service.shutdown()


@pytest.mark.asyncio
async def test_canonical_heartbeat_keeps_long_run_lease_alive(tmp_path):
    service = await _service(
        tmp_path,
        runtime_config=SessionRuntimeConfig(
            lease_seconds=1,
            heartbeat_seconds=0,
            event_batch_size=20,
        ),
    )
    principal = SessionPrincipal("alice")
    provider = BlockingProvider()
    loop = _loop(provider, service)

    task = asyncio.create_task(
        loop.run(
            ChatRequest("hi", session_id="s1", principal=principal),
            event_sink=AgentEventSink(run_id="run-heartbeat", session_id="s1"),
        )
    )
    await asyncio.wait_for(provider.started.wait(), timeout=2)
    await asyncio.sleep(1.2)
    provider.release.set()

    response = await asyncio.wait_for(task, timeout=2)
    assert response.content == "hello"
    assert (await service.get_run(principal, "run-heartbeat")).status == "completed"
    await service.shutdown()


@pytest.mark.asyncio
async def test_suspended_recoverable_run_replays_from_durable_user_message(tmp_path):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    session = await service.create_session(
        principal,
        SessionCreateSpec("s-recover", "minimal", "1", 1),
    )
    initial = strands_to_canonical(
        {"role": "user", "content": [{"text": "resume me"}]},
        session_uid=session.session_uid,
        session_id=session.session_id,
        agent_id="dojo-agent",
        sequence=0,
    )
    initial = replace(
        initial,
        message_id="turn-recover:message:0",
        run_id="run-recover",
        turn_id="turn-recover",
        state="pending",
        boundary_kind="user_input",
    )
    await service.begin_run_with_lease(
        principal,
        BeginRunCommand(
            "s-recover",
            "run-recover",
            "test-model",
            "idem-recover",
            "worker-1",
            recoverable=True,
            request={"schema_version": 1, "message": "resume me"},
            deadline_at=datetime.now(UTC) + timedelta(minutes=5),
            initial_messages=(initial,),
        ),
    )
    request = ChatRequest(
        "resume me",
        session_id="s-recover",
        principal=principal,
        metadata={
            "run_id": "run-recover",
            "turn_id": "turn-recover",
            "idempotency_key": "idem-recover",
            "_run_holder_id": "worker-1",
            "_run_control": {},
        },
    )
    provider = BlockingProvider()
    task = asyncio.create_task(_loop(provider, service).run(request))
    await asyncio.wait_for(provider.started.wait(), timeout=2)
    request.metadata["_run_control"]["suspending"] = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    recovered = await _loop(
        StaticLLMProvider([LLMResult("recovered")]),
        service,
    ).run(
        ChatRequest(
            "resume me",
            session_id="s-recover",
            principal=principal,
            metadata={
                "run_id": "run-recover",
                "turn_id": "turn-recover",
                "idempotency_key": "idem-recover",
                "_run_holder_id": "worker-2",
                "_dojo_recovering": True,
                "_recovery_original_message": "resume me",
                "_run_control": {},
            },
        )
    )

    assert recovered.content == "recovered"
    history = await service.history(principal, "s-recover", HistoryQuery())
    assert [item.role for item in history.items] == ["user", "assistant"]
    assert history.items[0].content == [{"type": "text", "text": "resume me"}]
    assert history.items[1].content == [{"type": "text", "text": "recovered"}]
    assert (await service.get_run(principal, "run-recover")).status == "completed"
    await service.shutdown()


@pytest.mark.asyncio
async def test_canonical_heartbeat_converts_cancel_request_to_terminal_cancel(tmp_path):
    service = await _service(
        tmp_path,
        runtime_config=SessionRuntimeConfig(
            lease_seconds=3,
            heartbeat_seconds=0,
            event_batch_size=20,
        ),
    )
    principal = SessionPrincipal("alice")
    provider = BlockingProvider()
    loop = _loop(provider, service)

    task = asyncio.create_task(
        loop.run(
            ChatRequest("hi", session_id="s1", principal=principal),
            event_sink=AgentEventSink(run_id="run-cancel-live", session_id="s1"),
        )
    )
    await asyncio.wait_for(provider.started.wait(), timeout=2)
    await service.request_cancel(principal, "run-cancel-live")

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    run = await service.get_run(principal, "run-cancel-live")
    events = await service.read_events(principal, "run-cancel-live", after_seq=0, limit=100)
    usage = await service.usage(principal, "s1", UsageQuery())
    assert run.status == "cancelled"
    assert usage.calls == 1
    assert usage.records[0].status == "cancelled"
    assert events.items[-1].event_type == "error"
    assert events.items[-1].payload["code"] == "cancelled"
    await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("store_delay", [0, 0.002])
@pytest.mark.parametrize("channel", ["cli", "job"])
@pytest.mark.parametrize("fail_once", [False, True])
async def test_openai_burst_through_bridge_and_durable_store(tmp_path, monkeypatch, store_delay, channel, fail_once):
    from types import SimpleNamespace
    import anyio
    from dojoagents.agent.providers import OpenAICompatibleProvider

    service = await _service(tmp_path)
    original_append = service._store.append_events
    failures = 0

    async def slow_append(*args, **kwargs):
        nonlocal failures
        if fail_once and failures == 0 and any(event.event_type == "think_delta" for event in args[2]):
            failures += 1
            raise RuntimeError("transient store error")
        await anyio.sleep(store_delay)
        return await original_append(*args, **kwargs)

    monkeypatch.setattr(service._store, "append_events", slow_append)
    provider = OpenAICompatibleProvider(api_key="test", base_url="https://example.test")
    loop = _loop(provider, service)
    loop.config = replace(loop.config, enable_think_scrubbing=False)
    sink = AgentEventSink(run_id="burst-chain", session_id="burst-session")

    async def chunks():
        # No checkpoints in the source: one socket read can contain many chunks.
        for i in range(2000):
            reasoning = "r" if i < 1000 else None
            delta = SimpleNamespace(reasoning_content=reasoning, content="x" if i >= 1000 else "", tool_calls=None, model_extra=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

    try:
        with patch("openai.AsyncOpenAI") as client:
            client.return_value.chat.completions.create = AsyncMock(return_value=chunks())
            client.return_value.close = AsyncMock()
            with anyio.fail_after(20):
                result = await loop.run(ChatRequest("run", session_id="burst-session", channel=channel, principal=SessionPrincipal("alice")), event_sink=sink)
        assert failures == int(fail_once)
        assert result.content == "x" * 1000
        page = await service.read_events(SessionPrincipal("alice"), "burst-chain", after_seq=0, limit=10000)
        payloads = [event.payload for event in page.items]
        assert "".join(event.get("text", "") for event in payloads if event["type"] == "think_delta") == "r" * 1000
        assert "".join(event.get("text", "") for event in payloads if event["type"] == "delta") == "x" * 1000
        if channel == "job":
            assert sum(event["type"] == "think_delta" for event in payloads) < 50
            assert sum(event["type"] == "delta" for event in payloads) < 50
        assert (await service.get_run(SessionPrincipal("alice"), "burst-chain")).status == "completed"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cancellation_unblocks_full_provider_and_writer_queues(tmp_path, monkeypatch):
    import anyio

    service = await _service(tmp_path)
    entered, release = anyio.Event(), anyio.Event()
    original_append = service._store.append_events

    async def stalled(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_append(*args, **kwargs)

    monkeypatch.setattr(service._store, "append_events", stalled)
    loop = _loop(StaticLLMProvider([LLMResult("x" * 20000)]), service)
    finished = anyio.Event()

    async def run():
        with anyio.CancelScope() as scope:

            async def cancel():
                await entered.wait()
                await anyio.sleep(0.03)
                scope.cancel()
                release.set()

            async with anyio.create_task_group() as group:
                group.start_soon(cancel)
                try:
                    await loop.run(ChatRequest("run", session_id="cancel-burst", principal=SessionPrincipal("alice")))
                finally:
                    finished.set()

    try:
        with anyio.fail_after(5):
            await run()
        assert finished.is_set()
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_background_lease_loss_preserves_original_error_through_cancellation():
    original = SessionLeaseLostError("heartbeat lease lost")
    canonical = AsyncMock()
    canonical.request = ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice"))
    canonical.event_sink = None
    canonical.cancel.side_effect = original
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service=object())
    loop._run_core = AsyncMock(side_effect=asyncio.CancelledError())
    with patch("dojoagents.agent.session_run.CanonicalAgentRun.begin", return_value=canonical):
        with pytest.raises(SessionLeaseLostError) as caught:
            await loop.run(canonical.request)
    assert caught.value is original
    canonical.cancel.assert_awaited_once()
    canonical.fail.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_event_lease_loss_cancels_real_agent_loop_without_terminal_write(tmp_path, monkeypatch):
    from dojoagents.agent.model_context import ModelContextRegistry

    service = await _service(tmp_path)
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service)
    loop.model_context_registry = ModelContextRegistry(cache_path=tmp_path / "model-limits.json")
    original = SessionLeaseLostError("event writer lost original lease")
    append = AsyncMock(side_effect=original)
    finish = AsyncMock(wraps=service._store._finish_run)
    commit = AsyncMock(wraps=service._store.commit_turn)
    monkeypatch.setattr(service._store, "append_events", append)
    monkeypatch.setattr(service._store, "_finish_run", finish)
    monkeypatch.setattr(service._store, "commit_turn", commit)
    try:
        with pytest.raises(SessionLeaseLostError) as caught:
            await loop.run(ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice")))
        assert caught.value is original
        append.assert_awaited_once()
        finish.assert_not_awaited()
        commit.assert_not_awaited()
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_duplicate_background_error_is_unwrapped_but_distinct_errors_stay_grouped():
    original = SessionLeaseLostError("same failure from writer and producer")
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service=object())
    loop._run_scoped = AsyncMock(side_effect=ExceptionGroup("duplicate", [original, original]))
    with pytest.raises(SessionLeaseLostError) as caught:
        await loop.run(ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice")))
    assert caught.value is original
    loop._run_scoped.side_effect = ExceptionGroup("distinct", [ValueError("first"), ValueError("second")])
    with pytest.raises(ExceptionGroup) as caught_group:
        await loop.run(ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice")))
    assert len(caught_group.value.exceptions) == 2


@pytest.mark.anyio
async def test_local_model_policy_reaches_canonical_turn_and_context(tmp_path, monkeypatch):
    from dojoagents.config.loader import _to_config

    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    loop = _loop(StaticLLMProvider([LLMResult("hello")]), service)
    config = _to_config(
        {
            "llm_provider": {
                "providers": {
                    "example": {
                        "model": "test-model",
                        "context_window": 128000,
                        "context_lookup_mode": "local",
                        "input_modalities": ["text"],
                    }
                }
            },
            "agent": {"compression_threshold_ratio": 0.7, "session_max_tokens_cap": 64000},
        }
    )
    loop.config = replace(loop.config, compression_threshold_ratio=config.agent.compression_threshold_ratio, session_max_tokens_cap=config.agent.session_max_tokens_cap)
    loop.provider_config = config.llm_provider.providers["example"]
    monkeypatch.setattr(loop.model_context_registry, "_retrieve_openrouter_info", lambda *args: pytest.fail("unexpected discovery"))
    try:
        await loop.run(ChatRequest("hi", session_id="local-policy", principal=principal))
        turn = (await service.turns(principal, "local-policy", TurnQuery())).items[0]
        state = turn.completion["session_tokens"]
        assert (state["model_context_window"], state["session_max_tokens"], state["compression_threshold_ratio"]) == (128000, 64000, 0.7)
        snapshot = (await service.context_usage(principal, "local-policy", ContextUsageQuery())).latest
        assert (snapshot.model_context_window, snapshot.context_window_tokens, snapshot.compression_threshold_ratio) == (128000, 64000, 0.7)
    finally:
        await service.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["bedrock_search", "gemini_search"])
async def test_native_search_host_policy_and_final_citations(tmp_path, name):
    service = await _service(tmp_path)
    principal = SessionPrincipal("alice")
    info = {"provider": name, "observed": True, "enabled": True, "citations": [{"title": "news", "url": "https://example.org"}]}
    provider = StaticLLMProvider([LLMResult("hello", metadata={"native_search": info})])
    provider.name = name
    loop = _loop(provider, service)
    request = ChatRequest("hi", session_id="s1", principal=principal)
    with pytest.raises(PermissionError):
        await loop.run(request)
    request = replace(request, allow_native_search=True)
    if name == "gemini_search":
        with pytest.raises(PermissionError):
            await loop.run(request)
        request = replace(request, metadata={"persist_session": False})
    sink = AgentEventSink(run_id="run-search", session_id="s1")
    response = await loop.run(request, event_sink=sink)
    assert response.metadata["native_search"] == info
    done = [event for event in sink.events if event["type"] == "done"]
    assert len(done) == 1
    if name == "bedrock_search":
        assert done[0]["native_search"] == info
        turns = await service.turns(principal, "s1", TurnQuery())
        assert turns.items[0].output["native_search"] == info
    else:
        assert "native_search" not in done[0]
        assert not (await service.list_sessions(principal, SessionListQuery())).items


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["gemini_search", "bedrock_search"])
async def test_hosted_search_with_real_agent_tool_roundtrip(name, tmp_path, monkeypatch):
    import httpx
    from dojoagents.agent.provider_factory import build_llm_provider
    from dojoagents.config.models import LLMProviderConfig

    model = "gemini-3.8-flash" if name == "gemini_search" else "global.openai.gpt-5.6-terra"
    provider = build_llm_provider(name, LLMProviderConfig(model=model, api_key="fake", max_retries=0))
    loop = _loop(provider, await _service(tmp_path))
    loop.config = replace(loop.config, model=model)
    loop.model_context_registry.resolve = AsyncMock(return_value=128000)
    requests = []
    calls = []

    async def price(args):
        calls.append(args)
        return "42"

    loop.tool_executor.registry.register(ToolSpec("price", "Read price", {"type": "object"}, price))
    loop.tool_executor.registry.register(ToolSpec("web_search", "Local search", {"type": "object"}, price))

    def handle(request):
        requests.append(json.loads(request.content))
        if name == "gemini_search":
            parts = [{"toolCall": {"id": "search"}}, {"toolResponse": {"id": "search"}}, {"functionCall": {"id": "call1", "name": "price", "args": {}}, "thoughtSignature": "sig"}]
            event = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": parts if len(requests) == 1 else [{"text": "answer"}]},
                        "finishReason": "STOP",
                        "groundingMetadata": {"webSearchQueries": ["query"]},
                    }
                ]
            }
        else:
            output = (
                [{"type": "web_search_call", "id": "ws"}, {"type": "function_call", "name": "price", "arguments": "{}", "call_id": "call1"}]
                if len(requests) == 1
                else [{"type": "web_search_call", "id": "ws2"}, {"type": "message", "content": [{"type": "output_text", "text": "answer"}]}]
            )
            event = {"type": "response.completed", "response": {"status": "completed", "output": output}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="data: " + json.dumps(event) + "\n\n")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    response = await loop.run(
        ChatRequest("hi", session_id="s1", principal=SessionPrincipal("alice"), allow_native_search=True, metadata={"persist_session": name == "bedrock_search"})
    )
    assert calls == [{}]
    assert len(requests) == 2
    assert response.content == "answer"
    assert response.metadata["native_search"]["observed"]
    assert '"name": "web_search"' not in json.dumps(requests[0]["tools"])
    if name == "gemini_search":
        assert "sig" in str(requests[1]["contents"])
    else:
        assert requests[1]["input"][-1]["call_id"] == "call1"
