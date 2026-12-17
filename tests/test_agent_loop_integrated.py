from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from dojoagents.plugins import get_plugin_registry
from dojoagents.agent.events import AgentEventSink
from dojoagents.agent.loop import AgentLoop
from dojoagents.agent.models import ChatRequest, LLMResult, ToolCall
from dojoagents.agent.provider_state import ProviderConversationState
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.config.models import AgentConfig
from dojoagents.dojo_extensions.registry import DojoExtensionRegistry
from dojoagents.memory.manager import MemoryManager
from dojoagents.skills.manager import SkillManager
from dojoagents.tools.executor import ToolExecutor
from dojoagents.tools.registry import ToolRegistry, ToolSpec
from dojoagents.tools.sandbox import SandboxPolicy


@pytest.fixture(autouse=True)
def _isolated_model_context_cache(tmp_path, monkeypatch):
    from dojoagents.agent.model_context import ModelContextRegistry

    monkeypatch.setattr(
        "dojoagents.agent.loop.ModelContextRegistry",
        lambda **kwargs: ModelContextRegistry(tmp_path / "model_limits.json", **kwargs),
    )


@pytest.fixture(autouse=True)
def _reset_plugin_registry_state() -> None:
    reg = get_plugin_registry()
    reg._hooks.clear()
    reg._decl_hooks.clear()
    reg._tools.clear()
    yield
    reg._hooks.clear()
    reg._decl_hooks.clear()
    reg._tools.clear()


@pytest.mark.asyncio
async def test_integrated_think_scrubbing():
    # Verify that thinking block tags are scrubbed from stream callback and final LLMResult
    # StaticLLMProvider yields content and streams it in chunks
    llm = StaticLLMProvider([LLMResult(content="<think>internal logic</think>Here is the clean answer.")])

    streamed_deltas = []

    def callback(delta: str):
        streamed_deltas.append(delta)

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=True,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
        stream_delta_callback=callback,
    )

    response = await loop.run(ChatRequest(user_id="local", session_id="s1", message="Run test."))

    # Check that stream callback did not receive the thinking content
    streamed_text = "".join(streamed_deltas)
    assert "internal logic" not in streamed_text
    assert "<think>" not in streamed_text
    assert "Here is the clean answer." in streamed_text

    # Check that response content is also cleaned
    assert "internal logic" not in response.content
    assert "Here is the clean answer." in response.content


@pytest.mark.asyncio
async def test_request_model_override_is_used_for_provider_call():
    llm = StaticLLMProvider([LLMResult(content="done")])
    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="default-model",
            enable_guardrails=False,
            enable_context_compression=False,
        ),
    )
    loop.model_context_registry.resolve = AsyncMock(return_value=32768)

    await loop.run(
        ChatRequest(
            user_id="local",
            session_id="model-override",
            message="Run test.",
            metadata={"model_override": "deepseek-v4-flash-0731"},
        )
    )

    assert llm.calls[0]["model"] == "deepseek-v4-flash-0731"
    provider_cfg = loop.model_context_registry.resolve.await_args.args[1]
    assert provider_cfg.model == "deepseek-v4-flash-0731"


@pytest.mark.anyio
@pytest.mark.parametrize("block_after", [2, 3])
async def test_integrated_loop_guardrail_block_skips_tool_and_continues(block_after):
    # A block rejects only the current tool call and returns control to the model.
    tool_calls = 0

    async def failing_tool(args):
        nonlocal tool_calls
        tool_calls += 1
        return {"ok": False, "error": "Error: compilation failed", "content": "Error: compilation failed"}

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="fail_tool",
            description="Always fail.",
            parameters={"type": "object"},
            handler=failing_tool,
        )
    )

    # Warn after the second failure; block only once the configured limit is reached.
    llm = StaticLLMProvider(
        [
            *[
                LLMResult(
                    content="",
                    tool_calls=[ToolCall(id=f"c{index}", name="fail_tool", arguments={"v": 1})],
                )
                for index in range(1, block_after + 2)
            ],
            LLMResult(content="Done"),
        ]
    )

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(registry, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=True,
            enable_context_compression=False,
            max_iterations=8,
        ),
    )

    loop.guardrails.exact_failure_block_after = block_after

    response = await loop.run(ChatRequest(user_id="local", session_id="s1", message="Run loop test."))

    assert response.content == "Done"
    assert response.metadata.get("stopped") != "guardrail_halt"
    assert tool_calls == block_after
    assert len(llm.calls) == block_after + 2
    warning_result = next(message for message in llm.calls[2]["messages"] if message.get("role") == "tool" and message.get("tool_call_id") == "c2")
    assert "Error: compilation failed" in warning_result["content"]
    assert "Tool loop warning" in warning_result["content"]
    blocked_result = next(message for message in llm.calls[-1]["messages"] if message.get("role") == "tool" and message.get("tool_call_id") == f"c{block_after + 1}")
    assert "repeated_exact_failure_block" in blocked_result["content"]
    assert '"action": "block"' in blocked_result["content"]
    assert "Blocked fail_tool" in blocked_result["content"]


@pytest.mark.anyio
async def test_integrated_loop_guardrail_halt_ends_session() -> None:
    tool_calls = 0

    async def failing_tool(args):
        nonlocal tool_calls
        tool_calls += 1
        return {"ok": False, "error": "Error: compilation failed", "content": "Error: compilation failed"}

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="fail_tool",
            description="Always fail.",
            parameters={"type": "object"},
            handler=failing_tool,
        )
    )
    llm = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="c1", name="fail_tool", arguments={"v": 1})],
            ),
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="c2", name="fail_tool", arguments={"v": 2})],
            ),
            LLMResult(
                content="This response must not be reached",
                tool_calls=[ToolCall(id="c3", name="fail_tool", arguments={"v": 3})],
            ),
        ]
    )
    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(registry, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=True,
            enable_context_compression=False,
            max_iterations=8,
        ),
    )
    loop.guardrails.same_tool_failure_halt_after = 2

    response = await loop.run(ChatRequest(user_id="local", session_id="halt", message="Run loop test."))

    assert response.metadata.get("stopped") == "guardrail_halt"
    assert "Stopped fail_tool" in response.content
    assert tool_calls == 2
    assert len(llm.calls) == 2


@pytest.mark.asyncio
async def test_integrated_history_formatting_and_reasoning():
    # Setup StaticLLMProvider that expects messages to contain reasoning_content and correct tool formats
    llm = StaticLLMProvider([LLMResult(content="Final output", metadata={"reasoning_content": "think link"})])

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
    )

    # We pass history in metadata
    history = [
        {
            "role": "assistant",
            "content": "some explanation",
            "reasoning_content": "thought chain one",
            "tool_calls": [{"id": "call_abc", "type": "function", "function": {"name": "some_tool", "arguments": {"x": 100}}}],
        },
        {"role": "tool", "name": "some_tool", "tool_call_id": "call_abc", "content": "tool result content"},
    ]

    await loop.run(ChatRequest(user_id="local", session_id="s1", message="What now?", metadata={"history": history}))

    # Inspect the messages sent to the LLM
    assert len(llm.calls) == 1
    sent_messages = llm.calls[0]["messages"]

    # system message, 2 history messages, and 1 user message
    # Let's check history assistant message:
    assistant_msg = sent_messages[1]
    assert assistant_msg["role"] == "assistant"
    assert assistant_msg["content"] == "some explanation"
    assert assistant_msg["reasoning_content"] == "thought chain one"
    assert assistant_msg["tool_calls"][0]["function"]["arguments"] == '{"x": 100}'

    # Let's check history tool message:
    tool_msg = sent_messages[2]
    assert tool_msg["role"] == "tool"
    assert tool_msg["name"] == "some_tool"
    assert tool_msg["tool_call_id"] == "call_abc"
    assert tool_msg["content"] == "tool result content"


@pytest.mark.asyncio
async def test_event_sink_emits_think_events_from_reasoning_content() -> None:
    llm = StaticLLMProvider(
        [
            LLMResult(
                content="Final output",
                metadata={"reasoning_content": "Let me compare the three markets first."},
            )
        ]
    )

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
    )
    event_sink = AgentEventSink(run_id="run-test", session_id="s1")

    response = await loop.run(
        ChatRequest(user_id="local", session_id="s1", message="Which market is cheapest?"),
        event_sink=event_sink,
    )

    assert response.content == "Final output"
    think_events = [event for event in event_sink.events if event["type"].startswith("think_")]
    assert [event["type"] for event in think_events] == [
        "think_start",
        "think_delta",
        "think_end",
    ]
    assert think_events[1]["text"] == "Let me compare the three markets first."


@pytest.mark.asyncio
async def test_streamed_think_events_are_not_replayed_from_final_metadata() -> None:
    class _StreamingReasoningProvider:
        name = "gemini"

        async def chat(self, messages, tools, *, model, stream=False, metadata=None, stream_callback=None):
            assert stream is True
            if stream_callback is not None:
                stream_callback("Hel")
                stream_callback("lo")
            sink = (metadata or {}).get("_dojo_event_sink")
            assert sink is not None
            sink.thinking_start()
            sink.thinking_delta("think ")
            sink.thinking_delta("more")
            sink.thinking_end()
            return LLMResult(
                content="Hello",
                metadata={"reasoning_content": "think more", "reasoning_streamed": True},
            )

    loop = AgentLoop(
        llm_provider=_StreamingReasoningProvider(),
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
    )
    event_sink = AgentEventSink(run_id="run-test", session_id="s1")

    response = await loop.run(
        ChatRequest(user_id="local", session_id="s1", message="Say hello"),
        event_sink=event_sink,
    )

    assert response.content == "Hello"
    think_events = [event for event in event_sink.events if event["type"].startswith("think_")]
    assert [event["type"] for event in think_events] == [
        "think_start",
        "think_delta",
        "think_delta",
        "think_end",
    ]
    assert [event.get("text", "") for event in think_events if event["type"] == "think_delta"] == [
        "think ",
        "more",
    ]


@pytest.mark.asyncio
async def test_integrated_tool_trace_preserves_arguments() -> None:
    async def echo_tool(args):
        return {"content": "ok", "data": {"echo": args}}

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo_tool",
            description="Echo arguments.",
            parameters={"type": "object"},
            handler=echo_tool,
        )
    )

    llm = StaticLLMProvider(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="call-echo", name="echo_tool", arguments={"symbol": "AAPL", "limit": 5})],
            ),
            LLMResult(content="done"),
        ]
    )

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(registry, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_think_scrubbing=False,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
    )

    response = await loop.run(ChatRequest(user_id="local", session_id="s1", message="Run echo tool."))

    assert response.metadata["tool_trace"][0]["call_id"] == "call-echo"
    assert response.metadata["tool_trace"][0]["arguments"] == {"symbol": "AAPL", "limit": 5}


@pytest.mark.asyncio
async def test_history_tool_calls_enriched_from_provider_state() -> None:
    llm = StaticLLMProvider([LLMResult(content="done")])
    provider_state = ProviderConversationState()
    provider_state.record_tool_call(
        provider="gemini",
        model="gemini-2.5-pro",
        session_id="s1",
        tool_call_id="call-prev",
        tool_name="portfolio_read_list",
        arguments={"market": "us"},
        native_model_content={
            "role": "model",
            "parts": [
                {
                    "functionCall": {
                        "name": "portfolio_read_list",
                        "args": {"market": "us"},
                        "thoughtSignature": "sig-prev",
                    }
                }
            ],
        },
    )

    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(ToolRegistry(), SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="gemini-2.5-pro",
            enable_think_scrubbing=False,
            enable_guardrails=False,
            enable_context_compression=False,
        ),
        provider_state=provider_state,
    )
    llm.name = "gemini"

    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-prev",
                    "type": "function",
                    "function": {"name": "portfolio_read_list", "arguments": {"market": "us"}},
                }
            ],
        }
    ]

    await loop.run(
        ChatRequest(
            user_id="local",
            session_id="s1",
            message="What next?",
            metadata={"history": history},
        )
    )

    sent_messages = llm.calls[0]["messages"]
    assistant_msg = next(message for message in sent_messages if message["role"] == "assistant")
    assert assistant_msg["tool_calls"][0]["metadata"]["native_model_content"]["parts"][0]["functionCall"]["thoughtSignature"] == "sig-prev"


@pytest.mark.anyio
@pytest.mark.parametrize("guardrails", [False, True])
async def test_tool_exception_continues_through_real_compaction_without_replaying_tools(monkeypatch, guardrails):
    from dojoagents.agent.token_policy import TokenCompressionPolicy

    class PairCheckingProvider(StaticLLMProvider):
        summary_calls = 0

        async def chat(self, messages, tools, **kwargs):
            if len(messages) == 1 and "You are a context compression assistant" in str(messages[0].get("content")):
                self.summary_calls += 1
                return LLMResult(content="History summary including the initial tool failure")
            pending = set()
            for message in messages:
                if message["role"] == "tool":
                    assert message["tool_call_id"] in pending
                    pending.remove(message["tool_call_id"])
                else:
                    assert not pending
                    pending.update(call["id"] for call in message.get("tool_calls", []))
            assert not pending
            return await super().chat(messages, tools, **kwargs)

    executed = []

    async def tool(arguments):
        executed.append(arguments["step"])
        if arguments["step"] == 0:
            raise ValueError("calculation input invalid; correct and continue")
        return {"content": "calculation succeeded"}

    registry = ToolRegistry()
    registry.register(ToolSpec(name="calculate", description="Calculate", parameters={"type": "object", "properties": {"step": {"type": "integer"}}}, handler=tool))
    llm = PairCheckingProvider(
        [
            *[LLMResult(content="", tool_calls=[ToolCall(id=f"call-{step}", name="calculate", arguments={"step": step})]) for step in range(8)],
            LLMResult(content="Research completed after correcting the tool error"),
        ]
    )
    loop = AgentLoop(
        llm_provider=llm,
        tool_executor=ToolExecutor(registry, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(model="test-model", enable_guardrails=guardrails, enable_context_compression=True, max_iterations=16),
    )
    loop.model_context_registry.resolve = AsyncMock(return_value=32768)
    loop.compressor.protect_first_n = 2
    loop.compressor.protect_last_n = 2
    monkeypatch.setattr(TokenCompressionPolicy, "should_compress", lambda *args, **kwargs: True)
    response = await loop.run(ChatRequest(user_id="local", session_id="failed-tool-compaction", message="Research and correct recoverable tool errors"))
    assert response.content == "Research completed after correcting the tool error"
    assert executed == list(range(8))
    assert llm.summary_calls > 0 and len(llm.calls) == 9
    first_error = next(message for message in llm.calls[1]["messages"] if message.get("tool_call_id") == "call-0")
    assert "calculation input invalid" in first_error["content"]
    assert response.metadata.get("stopped") != "guardrail_halt"


@pytest.mark.anyio
@pytest.mark.parametrize("content", ['{"success":true,"results":[{"error":null}]}', "error_rate: 0", "Error handling documentation"])
async def test_successful_tool_text_does_not_trigger_failure_guardrails(content):
    from dojoagents.utils.event_bus import event_bus

    failed_event = AsyncMock()
    event_bus.subscribe("ToolExecutionFailed", failed_event)
    registry = ToolRegistry()

    async def read(_args):
        return {"content": content}

    registry.register(ToolSpec(name="read_data", description="Read data", parameters={"type": "object"}, handler=read))
    provider = StaticLLMProvider(
        [
            *[LLMResult(content="", tool_calls=[ToolCall(id=f"read-{i}", name="read_data", arguments={"page": i})]) for i in range(8)],
            LLMResult(content="Completed analysis"),
        ]
    )
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(registry, SandboxPolicy()),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(model="test-model", enable_guardrails=True, enable_context_compression=False, max_iterations=12),
    )
    response = await loop.run(ChatRequest(user_id="local", session_id="successful-text", message="Analyze the data"))
    assert response.content == "Completed analysis"
    assert response.metadata.get("stopped") != "guardrail_halt"
    assert loop.guardrails._same_tool_failure_counts == {}
    assert len(provider.calls) == 9
    failed_event.assert_not_awaited()
