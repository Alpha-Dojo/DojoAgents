"""No AWS access. The transport below never opens a connection."""

import json
import logging
import threading
from unittest.mock import Mock

import anyio
import pytest
from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session

from dojoagents.agent import bedrock_provider as br
from dojoagents.agent.provider_factory import build_llm_provider
from dojoagents.config.bedrock import ENDPOINT, REGION, bedrock_location
from dojoagents.config.loader import _provider_config

LUNA = "us.openai.gpt-6-luna"
ASTRA = "global.openai.gpt-6.3-astra"
SOL = "us.openai.gpt-6.2-sol"
HAIKU = "us.anthropic.claude-haiku-5-5"
USER = [{"role": "user", "content": "hello"}]
TOOLS = [{"name": "echo", "parameters": {"type": "object"}}]
USAGE = {"inputTokens": 100, "cacheReadInputTokens": 20, "cacheWriteInputTokens": 10, "outputTokens": 5, "totalTokens": 135}
START = {"messageStart": {"role": "assistant"}}
END = {"contentBlockStop": {"contentBlockIndex": 0}}
TEXT = {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "ok"}}}
REDACTED = {"reasoningContent": {"redactedContent": b"private-reasoning"}}
HIDDEN = {"contentBlockDelta": {"contentBlockIndex": 0, "delta": REDACTED}}
NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}


def provider(model=LUNA, **kwargs):
    cfg = _provider_config("bedrock", {"model": model, "api_key": "fake-key", "base_url": ENDPOINT, **kwargs})
    return build_llm_provider("bedrock", cfg)


@pytest.mark.anyio
async def test_sdk_bearer_isolation(monkeypatch, caplog):
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.setenv(name, "wrong-identity")
    caplog.set_level(logging.DEBUG, logger="botocore")
    sent = {}
    regions = {"first": REGION, "second": "us-east-2"}

    def intercept(self, request):
        sent[json.loads(request.body)["messages"][0]["content"][0]["text"]] = (request.url, request.headers["Authorization"])
        raw = Mock()
        raw.stream.return_value = [json.dumps({"output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}}, "stopReason": "end_turn", "usage": USAGE}).encode()]
        return AWSResponse(request.url, 200, {}, raw)

    monkeypatch.setattr(URLLib3Session, "send", intercept)

    async def call(label):
        result = await provider(model_keys={LUNA: "secret-" + label}, base_url=None, options={"region": regions[label]}).chat(
            [{"role": "user", "content": label}], TOOLS, model=LUNA
        )
        assert result.content == "ok"
        assert result.metadata["usage"]["total_tokens"] == 135

    async with anyio.create_task_group() as group:
        for label in ("first", "second"):
            group.start_soon(call, label)
    for label in ("first", "second"):
        assert sent[label] == (bedrock_location(region=regions[label])[1] + "/model/" + LUNA + "/converse", ("Bearer secret-" + label).encode())
        assert "secret-" + label not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False])
async def test_redacted_reasoning_before_answer(monkeypatch, caplog, stream):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    chunks = []
    # Luna can send both blocks without contentBlockStart.
    frames = [
        START,
        HIDDEN,
        END,
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "o"}}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "k"}}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": USAGE}},
    ]
    client.converse_stream.return_value = {"stream": (event for event in frames)}
    client.converse.return_value = {"output": {"message": {"content": [REDACTED, {"text": "ok"}]}}, "stopReason": "end_turn", "usage": USAGE}
    result = await provider().chat(USER, TOOLS, model=LUNA, stream=stream, stream_callback=chunks.append)
    assert result.content == "ok" and not result.tool_calls
    assert chunks == (["o", "k"] if stream else [])
    assert result.metadata["usage"]["total_tokens"] == 135
    assert "private-reasoning" not in repr(result) + caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "blocks, error",
    [
        ([HIDDEN, END], "incomplete response"),
        ([HIDDEN], "Incomplete Bedrock stream block"),
        ([HIDDEN, END, TEXT, END], "block index"),
        ([HIDDEN, TEXT, END], "stream delta"),
        ([TEXT, HIDDEN, END], "stream delta"),
        ([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"unknown": "private"}}}}], "stream delta"),
        ([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "private"}}}}], "stream delta"),
        ([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {**REDACTED, "text": "private"}}}], "stream delta"),
    ],
)
async def test_invalid_reasoning_stream(monkeypatch, blocks, error):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    frames = [START, *blocks, {"messageStop": {"stopReason": "end_turn"}}]
    client.converse_stream.return_value = {"stream": (event for event in frames)}
    chunks = []
    with pytest.raises(br.BedrockError, match=error) as caught:
        await provider().chat(USER, [], model=LUNA, stream=True, stream_callback=chunks.append)
    assert "private" not in str(caught.value) + repr(chunks)
    client.converse_stream.assert_called_once()


@pytest.mark.anyio
async def test_stateless_client_cannot_lose_required_reasoning(monkeypatch):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    call = {"toolUse": {"toolUseId": "tc", "name": "echo", "input": {}}}
    client.converse.return_value = {"output": {"message": {"content": [REDACTED, call]}}, "stopReason": "tool_use"}
    with pytest.raises(br.BedrockError, match="metadata"):
        await provider(ASTRA).chat(USER, TOOLS, model=ASTRA)


@pytest.mark.anyio
@pytest.mark.parametrize("model", [ASTRA, SOL, LUNA])
async def test_private_reasoning_roundtrip_across_two_tool_turns(monkeypatch, caplog, model):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    first = [
        START,
        HIDDEN,
        HIDDEN,
        END,
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "progress"}}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        *tool_block(2, "echo", '{"x":1}'),
        *tool_block(3, "echo", '{"x":2}'),
        {"messageStop": {"stopReason": "tool_use"}},
    ]
    second = [START]
    for key, value in [("text", "private-"), ("text", "thought"), ("signature", "private-sig")]:
        second.append({"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {key: value}}}})
    second.extend([END, *tool_block(1, "echo", '{"x":3}'), {"messageStop": {"stopReason": "tool_use"}}])
    final = [START, TEXT, END, {"messageStop": {"stopReason": "end_turn"}}]
    client.converse_stream.side_effect = [{"stream": (v for v in events)} for events in (first, second, final)]
    metadata = {"session_id": "s"}
    messages = list(USER)
    chunks = []
    chat = provider(model).chat
    for expected in ([1, 2], [3], []):
        answer = await chat(messages, TOOLS, model=model, metadata=metadata, stream=True, stream_callback=chunks.append)
        assert [c.arguments["x"] for c in answer.tool_calls] == expected
        assert "private-" not in repr((answer, messages, metadata, chunks)) + caplog.text
        if expected:
            blocks = [{"text": answer.content}] if answer.content else []
            blocks.extend({"toolUse": {"toolUseId": c.id, "name": c.name, "input": c.arguments}} for c in answer.tool_calls)
            messages.append({"role": "assistant", "content": blocks})
            messages.append({"role": "user", "content": [{"toolResult": {"toolUseId": c.id, "content": [{"text": "42"}]}} for c in reversed(answer.tool_calls)]})
    assert chunks == ["progress", "ok"]
    wire = client.converse_stream.call_args.kwargs["messages"]
    assert wire[1]["content"] == [{"reasoningContent": {"redactedContent": b"private-reasoning" * 2}}, *messages[1]["content"]]
    assert wire[3]["content"] == [{"reasoningContent": {"reasoningText": {"text": "private-thought", "signature": "private-sig"}}}, *messages[3]["content"]]
    assert [t["toolResult"]["toolUseId"] for t in wire[2]["content"]] == ["call_3", "call_2"]
    assert "reasoningContent" not in str(messages)


@pytest.mark.anyio
async def test_nonstream_replay_is_bound_to_original_history_and_run(monkeypatch):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    call = {"toolUse": {"toolUseId": "tc", "name": "echo", "input": {"a": 1}}}
    native = [{"text": "a"}, REDACTED, {"text": "b"}, call]
    client.converse.return_value = {"output": {"message": {"content": native}}, "stopReason": "tool_use"}
    metadata = {"session_id": "s", "run_id": "r"}
    chat = provider(ASTRA).chat
    result = await chat(USER, TOOLS, model=ASTRA, metadata=metadata)
    assert result.content == "ab" and "private-" not in repr(result)
    history = [*USER, {"role": "assistant", "content": [{"text": "ab"}, call]}, {"role": "tool", "tool_call_id": "tc", "content": "42"}]
    client.converse.return_value = {"output": {"message": {"content": [{"text": "done"}]}}, "stopReason": "end_turn"}
    for other in ({}, {**metadata, "session_id": "other"}, {**metadata, "run_id": "other"}):
        await chat(history, TOOLS, model=ASTRA, metadata=other)
        assert "private-" not in str(client.converse.call_args)
    await provider(SOL).chat(history, TOOLS, model=SOL, metadata=dict(metadata))
    assert "private-" not in str(client.converse.call_args)
    with pytest.raises(br.BedrockError, match="history"):
        await chat([{"role": "user", "content": "different"}, *history[1:]], TOOLS, model=ASTRA, metadata=dict(metadata))
    await chat(history, TOOLS, model=ASTRA, metadata=metadata)
    assert client.converse.call_args.kwargs["messages"][1]["content"] == native
    await chat(history, TOOLS, model=ASTRA, metadata=metadata)
    assert "private-" not in str(client.converse.call_args)


@pytest.mark.anyio
async def test_concurrent_bedrock_runs_with_identical_tool_ids_are_isolated(monkeypatch):
    chat = provider(ASTRA).chat
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    call = {"toolUse": {"toolUseId": "same", "name": "echo", "input": {}}}
    first = anyio.Event()
    second = anyio.Event()
    seen = {}

    def invoke(messages, **kwargs):
        label = messages[0]["content"][0]["text"]
        if len(messages) == 1:
            content = [{"reasoningContent": {"redactedContent": label.encode()}}, call]
            return {"output": {"message": {"content": content}}, "stopReason": "tool_use"}
        seen[label] = messages[1]["content"][0]["reasoningContent"]["redactedContent"]
        return {"output": {"message": {"content": [{"text": "done"}]}}, "stopReason": "end_turn"}

    async def run(label, ready, other):
        state = {"session_id": "same-session"}
        messages = [{"role": "user", "content": label}]
        await chat(messages, TOOLS, model=ASTRA, metadata=state)
        ready.set()
        await other.wait()
        messages.extend([{"role": "assistant", "content": [call]}, {"role": "tool", "tool_call_id": "same", "content": "42"}])
        await chat(messages, TOOLS, model=ASTRA, metadata=state)

    client.converse.side_effect = invoke
    async with anyio.create_task_group() as group:
        group.start_soon(run, "a", first, second)
        group.start_soon(run, "b", second, first)
    assert seen == {"a": b"a", "b": b"b"}


@pytest.mark.anyio
async def test_context_retry_cannot_send_a_modified_signed_history(monkeypatch):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    tool = {"toolUse": {"toolUseId": "one", "name": "echo", "input": {}}}
    signed = {"reasoningContent": {"reasoningText": {"text": "private", "signature": "sig"}}}
    client.converse.return_value = {"output": {"message": {"content": [signed, tool]}}, "stopReason": "tool_use"}
    chat = provider(ASTRA).chat
    state = {}
    await chat(USER, TOOLS, model=ASTRA, metadata=state)
    turns = [{"role": "assistant", "content": [tool]}, {"role": "tool", "tool_call_id": "one", "content": "42"}]
    client.converse.side_effect = br.ClientError({"Error": {"Code": "ValidationException", "Message": "maximum context length is 1024"}}, "Converse")
    with pytest.raises(br.ContextLengthExceededError):
        await chat([*USER, *turns], TOOLS, model=ASTRA, metadata=state)
    with pytest.raises(br.BedrockError, match="history changed"):
        await chat([{"role": "user", "content": "summary"}, *turns], TOOLS, model=ASTRA, metadata=state)
    assert client.converse.call_count == 2


@pytest.mark.anyio
async def test_invalid_tool_history_does_not_leave_private_blocks_for_later_use(monkeypatch):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    call = {"toolUse": {"toolUseId": "one", "name": "echo", "input": {}}}
    client.converse.return_value = {"output": {"message": {"content": [REDACTED, call]}}, "stopReason": "tool_use"}
    chat = provider(ASTRA).chat
    metadata = {}
    await chat(USER, TOOLS, model=ASTRA, metadata=metadata)
    history = [*USER, {"role": "assistant", "content": [call]}]
    with pytest.raises(br.BedrockError, match="Missing Bedrock tool results|Incomplete Bedrock history"):
        await chat(history, TOOLS, model=ASTRA, metadata=metadata)
    assert client.converse.call_count == 1
    client.converse.return_value = {"output": {"message": {"content": [{"text": "done"}]}}, "stopReason": "end_turn"}
    await chat([*history, {"role": "tool", "tool_call_id": "one", "content": "later"}], TOOLS, model=ASTRA, metadata=metadata)
    assert "private-reasoning" not in repr(client.converse.call_args)


@pytest.mark.anyio
@pytest.mark.parametrize("model, hidden", [(LUNA, False), (HAIKU, False), (LUNA, True)])
async def test_stream_tools_and_history(monkeypatch, model, hidden):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    events = []
    monkeypatch.setattr(br, "emit", events.append)
    tool = {"toolUseId": "call_1", "name": "echo"}
    stream = [START, {"contentBlockStart": {"contentBlockIndex": 0, "start": {}}}, HIDDEN, HIDDEN, END] if hidden else [START]
    index = 1 if hidden else 0
    stream.append({"contentBlockStart": {"contentBlockIndex": index, "start": {"toolUse": tool}}})
    for chunk in ('{"word":', '"你好"}'):
        stream.append({"contentBlockDelta": {"contentBlockIndex": index, "delta": {"toolUse": {"input": chunk}}}})
    stream.extend([{"contentBlockStop": {"contentBlockIndex": index}}, {"messageStop": {"stopReason": "tool_use"}}, {"metadata": {"usage": USAGE}}])
    final = [START, TEXT, END, {"messageStop": {"stopReason": "end_turn"}}, {"metadata": {"usage": USAGE}}]
    client.converse_stream.side_effect = [{"stream": (e for e in seq)} for seq in (stream, final)]
    deltas = []
    chat = provider(model).chat
    first = await chat(USER, TOOLS, model=model, stream=True, stream_callback=deltas.append)
    assert not deltas and events[0].ttfc_ms is None
    assert first.tool_calls[0].arguments == {"word": "你好"}
    result = {"toolUseId": "call_1", "status": "error", "content": [{"json": {"reason": "test"}}]}
    history = [
        *USER,
        {"role": "assistant", "content": [{"toolUse": {**tool, "input": first.tool_calls[0].arguments}}]},
        {"role": "user", "content": [{"toolResult": result}, {"text": "continue"}]},
    ]
    answer = await chat(history, TOOLS, model=model, stream=True, stream_callback=deltas.append)
    assert answer.content == "".join(deltas) == "ok"
    assert len(events) == 2 and events[1].ttfc_ms is not None
    body = client.converse_stream.call_args.kwargs
    assert body["modelId"] == model and body["messages"][-1] == history[-1]
    assert ("additionalModelRequestFields" in body) == (model == HAIKU)
    assert body["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"] == {"json": {"type": "object"}}
    assert not client.converse.called and client.close.call_count == 2


def tool_block(index, name, *chunks):
    tool = {"toolUseId": f"call_{index}", "name": name}
    yield {"contentBlockStart": {"contentBlockIndex": index, "start": {"toolUse": tool}}}
    for chunk in chunks:
        yield {"contentBlockDelta": {"contentBlockIndex": index, "delta": {"toolUse": {"input": chunk}}}}
    yield {"contentBlockStop": {"contentBlockIndex": index}}


@pytest.mark.anyio
@pytest.mark.parametrize("model", [HAIKU, "jp.anthropic.claude-haiku-5-5", "anthropic.claude-haiku-5-5"])
async def test_haiku_empty_input_is_scoped_to_the_declared_tool(monkeypatch, model):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    tools = [
        {"name": "echo", "parameters": NO_ARGS},
        {"name": "lookup", "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
        {"name": "list", "parameters": {"type": "object", "properties": {}, "required": []}},
    ]
    frames = [
        START,
        *tool_block(0, "echo", ""),
        *tool_block(1, "lookup", "", '{"id":', "42}"),
        *tool_block(2, "list", ""),
        {"messageStop": {"stopReason": "tool_use"}},
        {"metadata": {"usage": USAGE}},
    ]
    client.converse_stream.return_value = {"stream": (e for e in frames)}
    result = await provider(model).chat(USER, tools, model=model, stream=True)
    assert [(t.id, t.name, t.arguments) for t in result.tool_calls] == [("call_0", "echo", {}), ("call_1", "lookup", {"id": 42}), ("call_2", "list", {})]
    assert result.metadata["usage"]["total_tokens"] == 135
    client.converse_stream.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("model", [LUNA, "qwen.qwen3-32b-v1:0", "deepseek.v3.2", "us.anthropic.claude-sonnet-5-5"])
async def test_other_bedrock_models_keep_strict_tool_json(monkeypatch, model):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    tools = [{"name": "echo", "parameters": NO_ARGS}]
    for chunk in ("{}", ""):
        frames = [START, *tool_block(0, "echo", chunk), {"messageStop": {"stopReason": "tool_use"}}]
        client.converse_stream.return_value = {"stream": (e for e in frames)}
        if chunk:
            result = await provider(model).chat(USER, tools, model=model, stream=True)
            assert result.tool_calls[0].arguments == {}
        else:
            with pytest.raises(br.BedrockError, match="Invalid Bedrock tool JSON"):
                await provider(model).chat(USER, tools, model=model, stream=True)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "schema, chunks",
    [
        ({"type": "object"}, [""]),
        ({"type": "object", "properties": {"optional": {"type": "string"}}}, [""]),
        ({**NO_ARGS, "required": ["id"]}, [""]),
        ({**NO_ARGS, "minProperties": 1}, [""]),
        ({**NO_ARGS, "allOf": [{"required": ["id"]}]}, [""]),
        (NO_ARGS, []),
        (NO_ARGS, [" "]),
        (NO_ARGS, ["", "{"]),
    ],
)
async def test_haiku_does_not_repair_ambiguous_or_broken_inputs(monkeypatch, schema, chunks):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    tools = [{"name": "first", "parameters": NO_ARGS}, {"name": "echo", "parameters": schema}]
    frames = [START, *tool_block(0, "first", "{}"), *tool_block(1, "echo", *chunks), {"messageStop": {"stopReason": "tool_use"}}]
    client.converse_stream.return_value = {"stream": (e for e in frames)}
    with pytest.raises(br.BedrockError, match="Invalid Bedrock tool JSON"):
        await provider(HAIKU).chat(USER, tools, model=HAIKU, stream=True)
    client.converse_stream.assert_called_once()


@pytest.mark.anyio
async def test_haiku_empty_input_rejected_outside_completed_stream(monkeypatch):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    tools = [{"name": "echo", "parameters": NO_ARGS}]
    chat = provider(HAIKU).chat
    frames = [START, *tool_block(0, "echo", "")]
    for events in [frames, frames[:-1] + [{"messageStop": {"stopReason": "tool_use"}}], frames + [{"messageStop": {"stopReason": "max_tokens"}}]]:
        client.converse_stream.return_value = {"stream": (e for e in events)}
        with pytest.raises(br.BedrockError):
            await chat(USER, tools, model=HAIKU, stream=True)
    block = {"toolUse": {"toolUseId": "call_0", "name": "echo", "input": ""}}
    client.converse.return_value = {"output": {"message": {"content": [block]}}, "stopReason": "tool_use"}
    with pytest.raises(br.BedrockError, match="Invalid Bedrock tool JSON"):
        await chat(USER, tools, model=HAIKU)
    with pytest.raises(br.BedrockError, match="Invalid Bedrock tool JSON"):
        br._request([*USER, {"role": "assistant", "content": [block]}], tools, HAIKU)


@pytest.mark.anyio
@pytest.mark.parametrize("stop", ["max_tokens", None, "tool_use"])
async def test_incomplete_response(monkeypatch, stop):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    frames = [START, TEXT, END]
    if stop:
        frames.extend([{"messageStop": {"stopReason": stop}}, {"metadata": {"usage": USAGE}}])
    client.converse_stream.return_value = {"stream": (event for event in frames)}
    with pytest.raises(br.BedrockError) as caught:
        await provider().chat(USER, [], model=LUNA, stream=True)
    if stop:
        assert caught.value.provider_usage["prompt_tokens"] == 130
    client.close.assert_called_once()
    client.converse_stream.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("status,code", [(400, "ValidationException"), (403, "AccessDeniedException"), (429, "ThrottlingException"), (503, "ServiceUnavailableException")])
async def test_service_failure(monkeypatch, caplog, status, code):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    client.converse.side_effect = br.ClientError({"Error": {"Code": code, "Message": "fake-key"}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Converse")
    with pytest.raises(br.BedrockError, match=code) as caught:
        await provider().chat(USER, [], model=LUNA)
    assert caught.value.status_code == status
    assert "fake-key" not in str(caught.value) + caplog.text
    client.converse.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("cfg", [{"base_url": ENDPOINT + "/v1"}, {"base_url": ENDPOINT + ".invalid"}, {"api_key": None}, {"extra_headers": {"X-Key": "fake"}}, {"max_retries": 1}])
async def test_invalid_configuration(monkeypatch, cfg):
    monkeypatch.setattr(br, "_client", lambda *_: pytest.fail("must not open a client"))
    with pytest.raises((br.BedrockError, ValueError)):
        await provider(**cfg).chat(USER, [], model=LUNA)


@pytest.mark.anyio
@pytest.mark.parametrize("when", ["before_start", "after_text", "during_tool"])
async def test_stream_cancel_closes_reader(monkeypatch, when):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    deltas, closed, calls = [], [], []
    monkeypatch.setattr(br, "emit", calls.append)
    with anyio.CancelScope() as scope:

        def frames():
            try:
                if when != "before_start":
                    yield START
                    if when == "after_text":
                        yield TEXT
                    else:
                        yield {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "call", "name": "echo"}}}}
                        yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": "{"}}}}
                anyio.from_thread.run_sync(scope.cancel)
                yield TEXT
            finally:
                closed.append(True)

        client.converse_stream.return_value = {"stream": frames()}
        await provider().chat(USER, TOOLS, model=LUNA, stream=True, stream_callback=deltas.append)
    assert scope.cancelled_caught and closed and not calls
    assert deltas == (["ok"] if when == "after_text" else [])
    client.close.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["converse", "stream_open", "stream_read"])
async def test_cancel_during_blocking_sdk_read_returns_promptly(monkeypatch, phase):
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    client.close.side_effect = closed.set

    def blocked_call(**kwargs):
        started.set()
        release.wait(5)
        return {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn"}

    client.converse.side_effect = blocked_call
    client.converse_stream.side_effect = blocked_call
    if phase == "stream_read":

        def frames():
            yield START
            started.set()
            release.wait(5)
            yield TEXT

        client.converse_stream.side_effect = None
        client.converse_stream.return_value = {"stream": frames()}
    try:
        with anyio.fail_after(2):
            async with anyio.create_task_group() as group:
                group.start_soon(lambda: provider().chat(USER, [], model=LUNA, stream=phase != "converse"))
                while not started.is_set():
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()
        assert not closed.is_set()
    finally:
        release.set()
    with anyio.fail_after(2):
        while not closed.is_set():
            await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_cancelled_blocking_calls_keep_sdk_capacity(monkeypatch):
    from dojoagents.utils.async_runtime import SDK_IO_LIMIT, sdk_io_limiter

    release = threading.Event()
    lock = threading.Lock()
    started = []
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)

    def blocked_call(**kwargs):
        with lock:
            started.append(True)
        release.wait(10)
        return {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn"}

    client.converse.side_effect = blocked_call
    limiter = sdk_io_limiter()
    try:
        with anyio.fail_after(5):
            for expected in range(1, SDK_IO_LIMIT + 1):
                async with anyio.create_task_group() as group:
                    group.start_soon(lambda: provider().chat(USER, [], model=LUNA))
                    while len(started) < expected:
                        await anyio.sleep(0.01)
                    group.cancel_scope.cancel()
                assert limiter.borrowed_tokens == expected

            with anyio.move_on_after(0.1) as scope:
                await provider().chat(USER, [], model=LUNA)
            assert scope.cancelled_caught
            assert len(started) == SDK_IO_LIMIT
            assert limiter.borrowed_tokens == SDK_IO_LIMIT
    finally:
        release.set()
    with anyio.fail_after(2):
        while limiter.borrowed_tokens:
            await anyio.sleep(0.01)


@pytest.mark.anyio
@pytest.mark.parametrize("selection", ["bedrock", " bedrock ", "bedrock:" + LUNA, " bedrock:" + LUNA + " ", LUNA, "default"])
async def test_dashboard_resolves_bedrock_selection_before_chat(monkeypatch, selection):
    from types import SimpleNamespace

    from dojoagents.config.loader import _parse_llm_config
    from dojoagents.config.models import AgentConfig, AgentsConfig
    from dojoagents.dashboard.server import _completion_request, _prepare_chat_model

    config = AgentsConfig(llm_provider=_parse_llm_config({"default": "bedrock", "providers": {"bedrock": {"model": LUNA, "api_key": "fake-key"}}}))
    agent = SimpleNamespace(config=AgentConfig(), llm_provider=None, provider_config=None)
    runtime = SimpleNamespace(config_store=SimpleNamespace(snapshot=lambda: config), agent=agent)
    request, _ = _completion_request({"model": selection, "messages": [{"role": "user", "content": "hello"}]})
    _prepare_chat_model(runtime, request, selection)
    client = Mock()
    client.converse.return_value = {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn"}
    monkeypatch.setattr(br, "_client", lambda *_: client)
    result = await agent.llm_provider.chat(USER, [], model=request.metadata.get("model_override", agent.config.model))
    assert result.content == "ok"
    assert client.converse.call_args.kwargs["modelId"] == LUNA


@pytest.mark.anyio
@pytest.mark.parametrize("timeout,expected", [(br.ReadTimeoutError, br.ProviderReadTimeout), (br.ConnectTimeoutError, br.BedrockError)])
async def test_sdk_timeout(monkeypatch, timeout, expected):
    client = Mock()
    monkeypatch.setattr(br, "_client", lambda *_: client)
    client.converse_stream.side_effect = timeout(endpoint_url="mock")
    with pytest.raises(expected):
        await provider().chat(USER, [], model=LUNA, stream=True)
    client.converse_stream.assert_called_once()
    client.close.assert_called_once()


def test_parallel_tools_reverse_order_and_invalid_json():
    calls = [{"toolUse": {"name": "echo", "toolUseId": tid, "input": "{}"}} for tid in ("a", "b")]
    results = [{"toolResult": {"toolUseId": tid, "content": [{"text": tid}]}} for tid in ("b", "a")]
    history = [*USER, {"role": "assistant", "content": calls}, {"role": "user", "content": results}]
    assert [block["toolResult"]["toolUseId"] for block in br._request(history, TOOLS, LUNA)["messages"][-1]["content"]] == ["b", "a"]
    with pytest.raises(br.BedrockError):
        br._request(history[:-1], TOOLS, LUNA)
    calls[1]["toolUse"]["input"] = "{"
    with pytest.raises(br.BedrockError):
        br._result(calls, "tool_use", None, {"echo"})


def test_region_defaults_legacy_url_and_rejections():
    assert bedrock_location() == (REGION, ENDPOINT)
    tokyo = "https://bedrock-runtime.ap-northeast-1.amazonaws.com"
    assert bedrock_location(tokyo + "/") == ("ap-northeast-1", tokyo)
    assert provider(base_url=tokyo).region == "ap-northeast-1"
    for url, region in [
        (tokyo, REGION),
        (None, "us-missing-1"),
        (tokyo + ":443", ""),
        (tokyo + "?x", ""),
        (tokyo + ".other", ""),
        ("http://bedrock-runtime.us-east-1.amazonaws.com", ""),
    ]:
        with pytest.raises(ValueError):
            bedrock_location(url, region)


@pytest.mark.parametrize("selection", ["bedrock", " bedrock ", "bedrock:" + LUNA])
@pytest.mark.parametrize("providers", [{}, {"openai": {"model": "ordinary"}}])
def test_missing_strict_provider_never_builds_a_fallback(monkeypatch, selection, providers):
    from dojoagents.config.loader import _parse_llm_config
    from dojoagents.dashboard import server

    runtime = Mock()
    runtime.config_store.snapshot.return_value.llm_provider = _parse_llm_config({"providers": providers})
    build = Mock()
    monkeypatch.setattr(server, "build_llm_provider", build)
    with pytest.raises(ValueError, match="Bedrock provider is not configured"):
        server._prepare_chat_model(runtime, Mock(), selection)
    build.assert_not_called()


def test_strict_selection_uses_provider_defaults(monkeypatch):
    from dojoagents import config
    from dojoagents.config.loader import _parse_llm_config, resolve_provider_config
    from dojoagents.config.models import ProviderDefaults

    llm = _parse_llm_config({"providers": {"custom": {"models": ["ordinary", "other"]}}})
    assert resolve_provider_config(llm, "other")[1].model == "other"
    monkeypatch.setitem(config._PROVIDER_DEFAULTS, "other", ProviderDefaults(strict_selection=True))
    with pytest.raises(ValueError, match="Other provider is not configured"):
        resolve_provider_config(llm, "other")
    assert resolve_provider_config(llm, "custom:other")[1].model == "other"


def test_bedrock_explicit_selection_does_not_fall_back():
    from dojoagents.config.loader import _parse_llm_config, resolve_provider_config

    llm = _parse_llm_config({"providers": {"openai": {"model": "default"}}})
    with pytest.raises(ValueError, match="Bedrock provider"):
        resolve_provider_config(llm, "bedrock:" + LUNA)
    llm = _parse_llm_config({"providers": {"bedrock": {"model": LUNA, "model_keys": {LUNA: "selected"}, "api_key": "wrong"}}})
    for selected in ("default", "bedrock", "bedrock:" + LUNA):
        assert resolve_provider_config(llm, selected)[1].api_key == "selected"


@pytest.mark.anyio
async def test_bridge_uses_adapter_for_native_tool_blocks(monkeypatch):
    from unittest.mock import AsyncMock

    from dojoagents.agent.loop import DojoStrandsModelBridge
    from dojoagents.agent.models import LLMResult

    adapter = provider(options={"model_regions": {LUNA: "us-east-2"}})
    assert adapter.cache_base_url == bedrock_location(region="us-east-2")[1]
    adapter.name = "test-alias"
    chat = AsyncMock(return_value=LLMResult(content="ok"))
    monkeypatch.setattr(adapter, "chat", chat)
    history = [{"role": "user", "content": [{"toolResult": {"toolUseId": "one", "status": "error", "content": [{"json": {"reason": "test"}}]}}]}]
    bridge = DojoStrandsModelBridge(adapter, LUNA)
    async with anyio.create_task_group() as group:
        async for _ in bridge.stream(history, system_prompt="instructions", invocation_state={"_dojo_task_group": group}):
            pass
    assert chat.await_args.args[0] == [{"role": "system", "content": "instructions"}, *history]


def test_provider_defaults_are_isolated():
    from dojoagents.config import get_provider_defaults
    from dojoagents.config.bedrock import DEFAULTS

    assert get_provider_defaults("bedrock") is DEFAULTS
    assert (DEFAULTS.max_retries, DEFAULTS.strict_selection, DEFAULTS.local_context_window, DEFAULTS.input_modalities) == (0, True, 128000, ())
    for name in ("openai", "gemini", "custom"):
        defaults = get_provider_defaults(name)
        assert (defaults.max_retries, defaults.strict_selection, defaults.local_context_window, defaults.input_modalities) == (5, False, None, ())


def test_default_resolution_keeps_compatible_provider_defaults():
    from dojoagents.config.loader import _parse_llm_config, resolve_provider_config

    llm = _parse_llm_config({"providers": {"custom": {"model": "one", "api_key": "wide", "model_keys": {"one": "scoped"}}}})
    for selected in ("default", "custom", "unknown", "unknown:one"):
        name, cfg = resolve_provider_config(llm, selected)
        assert (name, cfg.api_key, cfg.max_retries) == ("custom", "wide", 5)
    assert resolve_provider_config(llm, "custom:one")[1].api_key == "scoped"


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
async def test_converse_inline_image_and_text_order(monkeypatch, stream):
    from dojoagents.agent.multimodal import openai_content_to_strands_blocks

    model = provider()
    content = [{"type": "text", "text": "before"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}, {"type": "text", "text": "after"}]
    blocks = openai_content_to_strands_blocks(content)
    history = model.prepare_strands_messages([{"role": "user", "content": blocks}], "system")
    client = Mock()
    client.converse_stream.return_value = {"stream": (event for event in [START, TEXT, END, {"messageStop": {"stopReason": "end_turn"}}, {"metadata": {"usage": USAGE}}])}
    client.converse.return_value = {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn", "usage": USAGE}
    monkeypatch.setattr(br, "_client", lambda *_: client)
    result = await model.chat(history, TOOLS, model=LUNA, stream=stream)
    assert result.content == "ok"
    request = (client.converse_stream if stream else client.converse).call_args.kwargs
    assert request["messages"] == [{"role": "user", "content": [{"text": "before"}, {"image": {"format": "png", "source": {"bytes": b"abc"}}}, {"text": "after"}]}]
    assert br._request([{"role": "user", "content": content}], [], LUNA)["messages"] == request["messages"]


@pytest.mark.parametrize(
    "role,block",
    [
        ("assistant", {"image": {"format": "jpeg", "source": {"bytes": b"abc"}}}),
        ("user", {"image": {"format": "png", "source": {"location": {"type": "https://example.org/a"}}}}),
        ("user", {"image": {"format": "svg", "source": {"bytes": b"abc"}}}),
        ("user", {"type": "image_url", "image_url": {"url": "data:image/png;base64,!invalid!"}}),
    ],
)
def test_converse_invalid_image_rejected(role, block):
    with pytest.raises(br.BedrockError):
        br._request([{"role": role, "content": [block]}], [], LUNA)


def test_converse_image_limits():
    image = {"image": {"format": "png", "source": {"bytes": b"x"}}}
    with pytest.raises(br.BedrockError):
        br._request([{"role": "user", "content": [image] * 21}], [], LUNA)
    image["image"]["source"]["bytes"] *= br.CONVERSE_MAX_IMAGE_BYTES + 1
    with pytest.raises(br.BedrockError):
        br._request([{"role": "user", "content": [image]}], [], LUNA)
