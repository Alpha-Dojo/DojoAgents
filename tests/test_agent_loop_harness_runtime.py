from unittest.mock import AsyncMock

import pytest
from dojoagents.agent.empty_assistant import empty_assistant_user_message
from dojoagents.agent.events import AgentEventSink
from dojoagents.agent.loop import AgentLoop
from dojoagents.agent.models import ChatRequest, LLMResult, ToolCall
from dojoagents.agent.providers import StaticLLMProvider
from dojoagents.config.models import AgentConfig
from dojoagents.dojo_extensions.registry import DojoExtensionRegistry
from dojoagents.harnesses.decisions import CompletionDecision, ToolControlDecision
from dojoagents.harnesses.registries.prompts import PromptBlock
from dojoagents.memory.manager import MemoryManager
from dojoagents.sessions.models import SessionPrincipal
from dojoagents.skills.manager import SkillManager
from dojoagents.tools.executor import ToolExecutor
from dojoagents.tools.registry import ToolRegistry, ToolSpec
from dojoagents.tools.sandbox import SandboxPolicy


def test_chat_request_supports_principal_context_without_quant_core_dependency():
    principal = SessionPrincipal("alice", "tenant-a")
    request = ChatRequest(
        message="hello",
        session_id="s1",
        principal=principal,
        channel="api",
        context={"financial": {"market": "us"}},
    )
    legacy = ChatRequest(message="legacy", user_id="bob", session_id="s2")

    assert request.principal is principal
    assert request.user_id == "alice"
    assert request.context["financial"]["market"] == "us"
    assert legacy.principal == SessionPrincipal("bob")


class RecordingProvider(StaticLLMProvider):
    def __init__(self, results, events):
        super().__init__(results)
        self.events = events

    async def chat(self, *args, **kwargs):
        self.events.append("model")
        return await super().chat(*args, **kwargs)


class RecordingHarnessRuntime:
    def __init__(self, events):
        self.events = events

    async def before_turn(self, context):
        self.events.extend(("before_turn", "prompt"))
        return (PromptBlock("core.safety", "core", "safe", "core"),)

    async def transform_calls(self, calls, context):
        self.events.extend(("transform", "revalidate"))
        return tuple(calls)

    async def authorize(self, call, context):
        self.events.extend(("core_safety", "authorize"))
        return ToolControlDecision("allow", "allowed")

    async def present_results(self, results, context):
        self.events.extend(("normalize", "present"))
        return tuple(results)

    async def evaluate_completion(self, context):
        self.events.append("completion")
        return CompletionDecision("complete", "complete")

    async def after_turn(self, context):
        self.events.append("after_turn")


class PoisonLegacyHarness:
    def matches(self, request, state):
        raise AssertionError("legacy harness must not run for a HarnessRuntime turn")


class BlockingHarnessRuntime(RecordingHarnessRuntime):
    async def authorize(self, call, context):
        self.events.extend(("core_safety", "authorize"))
        return ToolControlDecision(
            "block",
            "test_policy_block",
            "Blocked by test Harness policy",
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("final_action", "initial_hits_limit", "recovery_hits_limit"),
    [
        ("continue", True, False),
        ("complete", True, False),
        ("recover", True, False),
        ("blocked", True, False),
        ("needs_user_input", True, False),
        ("no_recovery", True, False),
        pytest.param("complete", True, True, id="both-invocations-hit-limit"),
        pytest.param("complete", False, True, id="only-recovery-hits-limit"),
    ],
)
async def test_iteration_limit_is_cleared_only_after_successful_harness_recovery(final_action, initial_hits_limit, recovery_hits_limit, tmp_path):
    events = []
    echo = AsyncMock(return_value={"content": "written"})
    verify = AsyncMock(return_value={"content": "verified"})
    tools = ToolRegistry()
    tools.register(ToolSpec("echo", "echo", {"type": "object", "properties": {}}, echo))
    tools.register(ToolSpec("verify", "verify", {"type": "object", "properties": {}}, verify))
    initial_result = LLMResult("", [ToolCall("call-1", "echo", {})]) if initial_hits_limit else LLMResult("initial response")
    recovery_result = LLMResult("", [ToolCall("call-2", "verify", {})]) if recovery_hits_limit else LLMResult("verified")
    provider = RecordingProvider([initial_result, recovery_result], events)
    harness = RecordingHarnessRuntime(events)
    recover = CompletionDecision("recover", "result_required", recovery_prompt="Verify the written result.", max_extra_turns=1)
    final = CompletionDecision(
        "complete" if final_action == "no_recovery" else final_action,
        "final_check",
        issues=() if final_action in {"continue", "complete", "no_recovery"} else ("Result is not verified.",),
        max_extra_turns=1,
    )
    harness.evaluate_completion = AsyncMock(side_effect=[final] if final_action == "no_recovery" else [recover, final])
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(tools, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(model="test-model", max_iterations=1, enable_guardrails=False, enable_context_compression=False),
        harness_runtime=harness,
    )
    loop.model_context_registry.cache_path = tmp_path / "model_limits.json"

    response = await loop.run(ChatRequest(message="write and verify", session_id="recovery", principal=SessionPrincipal("alice")))

    assert echo.await_count == int(initial_hits_limit)
    assert verify.await_count == int(recovery_hits_limit)
    assert events.count("model") == (1 if final_action == "no_recovery" else 2)
    if recovery_hits_limit:
        assert response.content == ""
        assert response.metadata["stopped"] == "iteration_limit"
        assert not response.metadata.get("harness_recovery_exhausted")
    elif final_action in {"continue", "complete"}:
        assert response.content == "verified"
        assert "stopped" not in response.metadata
        assert not response.metadata.get("harness_recovery_exhausted")
    elif final_action == "no_recovery":
        assert response.metadata["stopped"] == "iteration_limit"
    else:
        assert response.metadata["stopped"] == "final_check"
        assert response.metadata["harness_issues"] == ["Result is not verified."]
        assert bool(response.metadata.get("harness_recovery_exhausted")) == (final_action == "recover")


@pytest.mark.anyio
@pytest.mark.parametrize("recovery_text", ["", "<think>private reasoning</think>"], ids=["empty", "reasoning-only"])
async def test_harness_recovery_without_visible_reply_keeps_iteration_limit(recovery_text, tmp_path):
    events = []
    lookup = AsyncMock(return_value={"content": "data"})
    tools = ToolRegistry()
    tools.register(ToolSpec("lookup", "lookup", {"type": "object", "properties": {}}, lookup))
    results = [LLMResult("", [ToolCall(call_id, "lookup", {})]) for call_id in ("fetch", "parse", "verify")]
    provider = RecordingProvider([*results, LLMResult(recovery_text)], events)
    harness = RecordingHarnessRuntime(events)
    harness.evaluate_completion = AsyncMock(
        side_effect=[
            CompletionDecision("recover", "verification_required", recovery_prompt="Verify the data and summarize it.", max_extra_turns=1),
            CompletionDecision("complete", "verified"),
        ]
    )
    harness.after_turn = AsyncMock()
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(tools, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(model="test-model", max_iterations=2, enable_guardrails=False, enable_context_compression=False),
        harness_runtime=harness,
    )
    loop.model_context_registry.cache_path = tmp_path / "model_limits.json"
    sink = AgentEventSink(run_id="run-empty-recovery", session_id="recovery")

    response = await loop.run(ChatRequest(message="Fetch, verify, and summarize the data", session_id="recovery", principal=SessionPrincipal("alice")), event_sink=sink)

    assert lookup.await_count == 3
    assert events.count("model") == 4
    assert response.metadata.get("stopped") == "iteration_limit"
    assert response.content == empty_assistant_user_message("en")
    assert harness.after_turn.await_args.args[0].final_response == response.content
    assert [event["text"] for event in sink.events if event["type"] == "delta"] == [response.content]
    assert sink.events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_agent_loop_runs_domain_neutral_harness_pipeline_in_order(tmp_path):
    events = []

    async def echo(arguments):
        events.append("execute")
        return {"content": arguments["text"]}

    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "echo",
            "echo",
            {"type": "object", "properties": {"text": {"type": "string"}}},
            echo,
        )
    )
    provider = RecordingProvider(
        [
            LLMResult("", [ToolCall("call-1", "echo", {"text": "ok"})]),
            LLMResult("done"),
        ],
        events,
    )
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(tools, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(model="test-model", enable_guardrails=False, enable_context_compression=False),
        harness_runtime=RecordingHarnessRuntime(events),
        task_harnesses=[PoisonLegacyHarness()],
    )
    loop.model_context_registry.cache_path = tmp_path / "model_limits.json"

    response = await loop.run(ChatRequest(message="echo", session_id="s1", principal=SessionPrincipal("alice")))

    assert response.content == "done"
    assert events == [
        "before_turn",
        "prompt",
        "model",
        "transform",
        "revalidate",
        "core_safety",
        "authorize",
        "execute",
        "normalize",
        "present",
        "model",
        "completion",
        "after_turn",
    ]


@pytest.mark.asyncio
async def test_harness_block_emits_matching_terminal_tool_result(tmp_path):
    events = []
    executed = False

    async def echo(arguments):
        nonlocal executed
        executed = True
        return {"content": arguments["text"]}

    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "echo",
            "echo",
            {"type": "object", "properties": {"text": {"type": "string"}}},
            echo,
        )
    )
    provider = RecordingProvider(
        [
            LLMResult("", [ToolCall("call-blocked", "echo", {"text": "no"})]),
            LLMResult("handled"),
        ],
        events,
    )
    loop = AgentLoop(
        llm_provider=provider,
        tool_executor=ToolExecutor(tools, SandboxPolicy(timeout_seconds=2)),
        skill_manager=SkillManager([]),
        memory_manager=MemoryManager(),
        extension_registry=DojoExtensionRegistry(),
        config=AgentConfig(
            model="test-model",
            enable_guardrails=False,
            enable_context_compression=False,
        ),
        harness_runtime=BlockingHarnessRuntime(events),
    )
    loop.model_context_registry.cache_path = tmp_path / "model_limits.json"
    sink = AgentEventSink(run_id="run-blocked", session_id="s1")

    response = await loop.run(
        ChatRequest(
            message="echo",
            session_id="s1",
            principal=SessionPrincipal("alice"),
        ),
        event_sink=sink,
    )

    tool_events = [event for event in sink.events if event["type"] in {"tool_start", "tool_result"}]
    assert response.content == "handled"
    assert executed is False
    assert [event["type"] for event in tool_events] == [
        "tool_start",
        "tool_result",
    ]
    assert tool_events[0]["call_id"] == tool_events[1]["call_id"] == "call-blocked"
    assert tool_events[1]["ok"] is False
    assert tool_events[1]["error"] == "Blocked by test Harness policy"
