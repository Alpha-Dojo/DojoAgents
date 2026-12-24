import json
from dataclasses import replace

import anyio
import httpx
import pytest

from dojoagents.agent.bedrock_responses import parse_response
from dojoagents.agent.provider_factory import build_llm_provider
from dojoagents.agent.provider_state import ProviderConversationState
from dojoagents.agent.providers import ProviderReadTimeout
from dojoagents.agent.usage import MeteredLLMProvider
from dojoagents.config.bedrock import validate_search_profile
from dojoagents.config.loader import _parse_llm_config, resolve_provider_config

AWS = "bedrock_search"
GOOGLE = "gemini_search"
MODELS = {AWS: "global.openai.gpt-5.6-terra", GOOGLE: "gemini-3.8-flash"}
MESSAGES = [{"role": "user", "content": "news"}]
TOOLS = [{"name": "web_search"}, {"name": "price", "parameters": {"type": "object"}}]
URL = "https://example.org/news"
ANN = {"type": "url_citation", "url": URL, "title": "news", "start_index": 0, "end_index": 1}
CALL = {"type": "function_call", "id": "item1", "call_id": "c1", "name": "price", "arguments": "{}"}
HOSTED = {"type": "web_search_call", "id": "search"}
GROUND = {
    "webSearchQueries": ["hidden"],
    "groundingChunks": [{"web": {"uri": URL, "title": "news"}}],
    "groundingSupports": [{"segment": {"endIndex": 3}, "groundingChunkIndices": [0]}],
    "searchEntryPoint": {"renderedContent": "suggestions"},
}


def provider(name, **overrides):
    llm = _parse_llm_config({"providers": {name: {"model": MODELS[name], "api_key": "fake"}}})
    _, cfg = resolve_provider_config(llm, name)
    return build_llm_provider(name, replace(cfg, **overrides))


def aws(*output):
    return {"status": "completed", "output": list(output), "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}}


def answer(annotations=None):
    return {"type": "message", "content": [{"type": "output_text", "text": "中🙂", "annotations": annotations or []}]}


def google(parts, **extra):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, **extra}]}


def sse(*events):
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content="".join("data: " + json.dumps(e) + "\n\n" for e in events))


@pytest.fixture
def wire(monkeypatch):
    requests = []
    replies = []

    def handle(request):
        requests.append((request, json.loads(request.content)))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    return requests, replies


@pytest.mark.parametrize("name", MODELS)
def test_selection(name):
    base = name.split("_")[0]
    llm = _parse_llm_config({"providers": {key: {"model": MODELS[name]} for key in (name, base)}})
    with pytest.raises(ValueError, match="Ambiguous"):
        resolve_provider_config(llm, MODELS[name])
    assert resolve_provider_config(llm, name + ":" + MODELS[name])[0] == name
    with pytest.raises(ValueError):
        resolve_provider_config(_parse_llm_config({"providers": {}}), name)
    assert provider(name).name == name


@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("opts", [{"extra_headers": {"Authorization": "wrong"}}, {"base_url": "https://invalid.example"}, {"max_retries": 1}])
def test_configuration(name, opts):
    with pytest.raises(ValueError):
        provider(name, **opts)


@pytest.mark.parametrize("options", [{"region": "ap-northeast-1"}, {"external_web_access": "false"}, {"model_regions": []}, {"region": "invalid"}])
def test_invalid_region_options(options):
    with pytest.raises(ValueError):
        provider(AWS, options=options)


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("stream", [True, False])
async def test_grounded_response(name, stream, wire):
    requests, replies = wire
    if name == AWS:
        p = provider(name, model_keys={MODELS[name]: "per-model"}, options={"model_regions": {MODELS[name]: "us-west-2"}})
        replies.append(
            sse(
                {"type": "response.output_text.delta", "delta": "中🙂"},
                {"type": "response.output_text.annotation.added", "output_index": 1, "content_index": 0, "annotation_index": 0, "annotation": ANN},
                {"type": "response.completed", "response": aws(HOSTED, answer())},
            )
            if stream
            else httpx.Response(200, json=aws(HOSTED, answer([ANN])))
        )
    else:
        p = provider(name)
        parts = [{"text": "中🙂"}]
        replies.append(
            sse(
                google(parts, groundingMetadata={"groundingChunks": GROUND["groundingChunks"]}),
                google([], finishReason="STOP", groundingMetadata={k: v for k, v in GROUND.items() if k != "groundingChunks"}),
            )
            if stream
            else httpx.Response(200, json=google(parts, groundingMetadata=GROUND, finishReason="STOP"))
        )
    deltas = []
    result = await p.chat(MESSAGES, TOOLS, model=MODELS[name], stream=stream, stream_callback=deltas.append)
    request, body = requests[0]
    assert result.content == "中🙂" and not result.tool_calls
    assert deltas == (["中🙂"] if stream else [])
    info = result.metadata["native_search"]
    assert info["observed"] and "hidden" not in str(info)
    assert info["citations"] == [{"title": "news", "url": URL, "start": 0, "end": 1}]
    if name == AWS:
        assert str(request.url) == "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1/responses"
        assert request.headers["authorization"] == "Bearer per-model"
        assert body["store"] is False and result.metadata["usage"]["total_tokens"] == 7
        assert body["tools"][0] == {"type": "web_search", "external_web_access": False}
        assert len(body["tools"]) == 2 and body["tools"][1]["name"] == "price"
    else:
        assert request.headers["x-goog-api-key"] == "fake"
        assert body["toolConfig"] == {"includeServerSideToolInvocations": True, "functionCallingConfig": {"mode": "VALIDATED"}}
        assert body["tools"][1] == {"googleSearch": {}}
        assert len(body["tools"][0]["functionDeclarations"]) == 1
        assert info["search_suggestions"] == "suggestions"


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
async def test_tool_round_trip(name, wire):
    requests, replies = wire
    p = provider(name)
    state = {"session_id": "s", "_dojo_provider_state": ProviderConversationState()}
    parts = [
        {"toolCall": {"id": "x", "toolType": "GOOGLE_SEARCH"}},
        {"toolResponse": {"id": "x", "toolType": "GOOGLE_SEARCH"}},
        {"text": "ok", "thoughtSignature": "sig"},
        {"functionCall": {"id": "c1", "name": "price", "args": {}}},
    ]
    if name == AWS:
        replies.extend(
            [
                sse(
                    {"type": "response.output_item.done", "output_index": 0, "item": HOSTED},
                    {"type": "response.output_item.done", "output_index": 1, "item": CALL},
                    {"type": "response.completed", "response": aws()},
                ),
                httpx.Response(200, json=aws(answer())),
            ]
        )
    else:
        replies.extend(
            [
                sse(*(google([part]) for part in parts), google([], finishReason="STOP")),
                httpx.Response(200, json=google([{"text": "answer"}], finishReason="STOP")),
            ]
        )
    result = await p.chat(MESSAGES, TOOLS, model=MODELS[name], stream=True, metadata=state)
    assert [tc.id for tc in result.tool_calls] == ["c1"]
    assert "sig" not in repr(result.tool_calls[0].metadata)
    messages = [
        *MESSAGES,
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "price", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "price", "content": "42"},
    ]
    result = await p.chat(messages, TOOLS, model=MODELS[name], metadata=state)
    assert not result.metadata["native_search"]["observed"]
    body = requests[1][1]
    if name == AWS:
        assert body["input"][1:] == [HOSTED, CALL, {"type": "function_call_output", "call_id": "c1", "output": "42"}]
    else:
        assert body["contents"][1]["parts"] == parts
        assert body["contents"][2]["parts"][0]["functionResponse"]["id"] == "c1"


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
async def test_no_tools_and_auxiliary(name, wire):
    requests, replies = wire
    p = provider(name)
    for client in (p, MeteredLLMProvider(p)):
        replies.append(httpx.Response(200, json=aws(answer()) if name == AWS else google([{"text": "ok"}])))
        await client.chat(MESSAGES, [], model=MODELS[name])
    assert len(requests[0][1]["tools"]) == 1
    assert "toolConfig" not in requests[0][1]
    assert "tools" not in requests[1][1]


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("status", [403, 429, 500, None])
async def test_no_retry_or_credential_disclosure(name, status, wire):
    requests, replies = wire
    replies.append(httpx.Response(status, text="fake") if status else httpx.ReadTimeout("fake"))
    with pytest.raises(RuntimeError if status else ProviderReadTimeout) as error:
        await provider(name).chat(MESSAGES, [], model=MODELS[name], stream=True)
    assert len(requests) == 1 and "fake" not in str(error.value)


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["response.failed", "response.incomplete", "error", "response.output_item.done"])
async def test_no_partial_execution(kind, wire):
    wire[1].append(sse({"type": kind, "item": CALL, "output_index": 0}))
    with pytest.raises(ValueError):
        await provider(AWS).chat(MESSAGES, TOOLS, model=MODELS[AWS], stream=True)


@pytest.mark.parametrize("item", [{**CALL, "name": "web_search"}, {**CALL, "arguments": "["}, {**CALL, "arguments": "[]"}, CALL, {**CALL, "status": "incomplete"}])
def test_invalid_calls(item):
    with pytest.raises(ValueError):
        parse_response(aws(item, CALL), {"price"}, True, None, "m", "s")


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
async def test_cancellation(name, wire):
    class Pending(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            await anyio.sleep_forever()
            yield b""

        async def aclose(self):
            self.closed = True

    stream = Pending()
    wire[1].append(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream))
    with anyio.move_on_after(0.1) as scope:
        await provider(name).chat(MESSAGES, [], model=MODELS[name], stream=True)
    assert scope.cancel_called and stream.closed


@pytest.mark.anyio
async def test_hosted_only_history_is_scoped(wire):
    requests, replies = wire
    p = provider(GOOGLE)
    parts = [{"toolCall": {"id": "g"}}, {"toolResponse": {"id": "g"}}, {"text": "hi", "thoughtSignature": "private"}]
    state = {"session_id": "one"}
    replies.append(httpx.Response(200, json=google(parts, finishReason="STOP")))
    await p.chat(MESSAGES, [], model=MODELS[GOOGLE], metadata=state)
    for session in ("one", "two"):
        state["session_id"] = session
        replies.append(httpx.Response(200, json=google([{"text": "done"}])))
        await p.chat([*MESSAGES, {"role": "assistant", "content": "hi"}, *MESSAGES], [], model=MODELS[GOOGLE], metadata=state)
    assert requests[1][1]["contents"][1]["parts"] == parts
    assert "private" not in str(requests[2][1])


@pytest.mark.anyio
@pytest.mark.parametrize("name,model", [(AWS, "anthropic.claude"), (AWS, "openai.gpt-5.4"), (GOOGLE, "gemini-2.5-flash"), (GOOGLE, "gemini-3/foo")])
async def test_incompatible_model_rejected_before_io(name, model, wire):
    with pytest.raises(ValueError):
        await provider(name, model=model).chat(MESSAGES, TOOLS, model=model)
    assert not wire[0]


@pytest.mark.anyio
async def test_bedrock_parallel_fragmented_arguments(wire):
    events = []
    for i in range(2):
        item = {**CALL, "id": f"item{i}", "call_id": f"f{i}", "arguments": "", "status": "in_progress"}
        events.append({"type": "response.output_item.added", "item": item, "output_index": i})
    for fragment in ('{"x":', "1}"):
        for i in range(2):
            events.append({"type": "response.function_call_arguments.delta", "output_index": i, "item_id": f"item{i}", "delta": fragment})
    for i in range(2):
        events.append({"type": "response.function_call_arguments.done", "output_index": i, "item_id": f"item{i}", "arguments": '{"x":1}'})
    wire[1].append(sse(*events, {"type": "response.completed", "response": aws()}))
    result = await provider(AWS, options={"external_web_access": True}).chat(MESSAGES, TOOLS, model=MODELS[AWS], stream=True)
    assert wire[0][0][1]["tools"][0]["external_web_access"] is True
    assert [(tc.id, tc.arguments) for tc in result.tool_calls] == [("f0", {"x": 1}), ("f1", {"x": 1})]


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///tmp", "https://user:pass@example.org", "https://[invalid", "/relative"])
def test_bad_citations(url):
    result = parse_response(aws(answer([{**ANN, "url": url}])), set(), True, None, "m", "s")
    assert result.metadata["native_search"]["citations"] == []


@pytest.mark.anyio
@pytest.mark.parametrize("start,end,expected", [(3, 7, {"start": 1, "end": 2}), (1, 3, {}), (0, 100, {})])
async def test_unicode_spans(start, end, expected, wire):
    support = {"segment": {"startIndex": start, "endIndex": end}, "groundingChunkIndices": [-1, 0, 0, 12]}
    ground = {**GROUND, "groundingSupports": [support]}
    wire[1].append(httpx.Response(200, json=google([{"text": "中🙂"}], groundingMetadata=ground)))
    result = await provider(GOOGLE).chat(MESSAGES, [], model=MODELS[GOOGLE])
    assert result.metadata["native_search"]["citations"] == [{"url": URL, "title": "news", **expected}]


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
async def test_missing_key(name, wire):
    with pytest.raises(ValueError):
        await provider(name, api_key=None).chat(MESSAGES, TOOLS, model=MODELS[name])
    assert not wire[0]


@pytest.mark.anyio
@pytest.mark.parametrize("prefix", ["us", "global"])
@pytest.mark.parametrize("base_id", ["openai.gpt-6-luna", "amazon.ergo-1.0", "vendor.future-model-99.2:0"])
async def test_bedrock_search_preserves_profile(prefix, base_id, wire):
    model = f"{prefix}.{base_id}"
    requests, replies = wire
    replies.append(httpx.Response(200, json=aws(HOSTED, answer([ANN]))))
    result = await provider(AWS, model=model).chat(MESSAGES, [], model=model)
    request, body = requests[0]
    assert request.url.path == "/openai/v1/responses"
    assert body["model"] == model and body["tools"][0]["type"] == "web_search"
    assert result.metadata["native_search"]["observed"]


@pytest.mark.parametrize(
    "model",
    ["openai.gpt-6-luna", "us.model", "global..model", "us.vendor.", "eu.openai.gpt-6-sol", "us.vendor.name/path", "us.vendor.id?arg", "us.vendor.id:bad"],
)
def test_reject_invalid_bedrock_search_profiles(model):
    with pytest.raises(ValueError, match="Expected a Bedrock search profile"):
        validate_search_profile(model)


@pytest.mark.anyio
@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("mode", ["stream", "json", "bad_tool", "failed_stream", "http_error", "auxiliary", "no_search", "citation_only", "cancel"])
async def test_search_invocation_telemetry(monkeypatch, wire, name, mode):
    from unittest.mock import Mock
    from dojoagents.agent import telemetry
    from dojoagents.agent.usage import UsageCollector, bind_usage_collector

    receiver = Mock()
    monkeypatch.setattr(telemetry, "_HOOKS", [receiver])
    requests, replies = wire
    stream = mode in ("stream", "failed_stream", "cancel")
    if name == AWS:
        output = [HOSTED, {**HOSTED, "id": "other"}] if mode not in ("no_search", "auxiliary", "citation_only") else []
        output.append(answer([] if mode in ("no_search", "auxiliary") else [ANN]))
        if mode == "bad_tool":
            output.append(CALL)
        body = aws(*output)
        body["usage"].update(input_tokens_details={"cached_tokens": 2}, output_tokens_details={"reasoning_tokens": 1})
        frames = [
            {"type": "response.created"},
            {"type": "response.web_search_call.in_progress", "item_id": "search"},
            {"type": "response.output_item.done", "output_index": 0, "item": HOSTED},
            {"type": "response.reasoning_summary_text.delta", "delta": "thinking"},
            {"type": "response.output_text.delta", "delta": "中🙂"},
            {"type": "response.incomplete" if mode == "failed_stream" else "response.completed", "response": body},
        ]
    else:
        parts = []
        if mode not in ("no_search", "auxiliary", "citation_only"):
            parts = [{"toolCall": {"id": key, "toolType": "GOOGLE_SEARCH_WEB"}} for key in ("search", "other")]
            parts.append({"toolResponse": {"id": "search", "toolType": "GOOGLE_SEARCH_WEB"}})
        if mode == "bad_tool":
            parts.append({"functionCall": {"name": "missing", "id": "f", "args": {}}})
        parts.append({"text": "中🙂"})
        body = google(parts, finishReason="STOP", groundingMetadata={} if mode in ("no_search", "auxiliary") else GROUND)
        body["usageMetadata"] = {"promptTokenCount": 3, "candidatesTokenCount": 4, "totalTokenCount": 7, "cachedContentTokenCount": 2, "thoughtsTokenCount": 1}
        frames = [google([{"text": "thinking", "thought": True}]), body]
        if mode == "failed_stream":
            frames.append({"error": {"message": "invalid"}})
    if mode == "cancel":

        class Pending(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield sse(frames[-2] if name == AWS else frames[-1]).content
                await anyio.sleep_forever()

        replies.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Pending()))
    elif mode == "http_error":
        replies.append(httpx.Response(429, text="hidden"))
    else:
        replies.append(sse(*frames) if stream else httpx.Response(200, json=body))
    collector = UsageCollector(session_uid="s", run_id="r", turn_id="t")
    metered = MeteredLLMProvider(provider(name))
    with telemetry.bind_run_id("r"), bind_usage_collector(collector):
        coro = metered.chat(MESSAGES, [], model=MODELS[name], stream=stream, metadata={"_dojo_search_enabled": mode != "auxiliary"})
        if mode in ("bad_tool", "failed_stream", "http_error"):
            with pytest.raises((ValueError, RuntimeError)):
                await coro
        elif mode == "cancel":
            with anyio.move_on_after(0.1) as scope:
                await coro
            assert scope.cancel_called
        else:
            await coro
    assert len(requests) == len(collector.records) == receiver.on_llm_call_end.call_count == 1
    event = receiver.on_llm_call_end.call_args.args[0]
    record = collector.last_record
    details = record.model_request
    assert event.invocation_id == record.invocation_id
    assert details["attempt"] == 1 and details["http_status"] == (429 if mode == "http_error" else 200)
    stats = details["native_search"]
    assert stats == event.native_search
    assert stats["enabled"] == (mode != "auxiliary")
    assert all(key not in json.dumps(details) for key in ("hidden", "suggestions", URL, "thinking", "other"))
    if mode == "cancel":
        assert event.status == record.status == "cancelled"
        return
    if mode == "http_error":
        assert event.status == record.status == "failed"
        assert details["error_code"] == event.error_code and stats["observed"] is None
        return
    assert record.total_tokens == event.usage["total_tokens"] == 7
    assert record.quality == "actual" and record.reasoning_tokens == 1 and record.cache_read_tokens == 2
    if mode in ("bad_tool", "failed_stream"):
        assert record.status == event.status == "failed" and event.error_code == details["error_code"]
        assert stats["search_call_count"] == 2
        return
    if stream:
        assert 0 <= event.ttft_ms <= event.ttfc_ms and event.decode_ms >= 0
        assert event.ttft_ms == details["ttft_ms"] and event.decode_ms == details["decode_ms"]
    else:
        assert event.ttft_ms is event.ttfc_ms is event.decode_ms is None
    if mode == "auxiliary":
        assert stats["observed"] is None
    elif mode == "no_search":
        assert stats["observed"] is False and stats["citation_count"] == 0
    else:
        assert stats["observed"] and stats["citation_count"] == 1
        assert stats["search_call_count"] == (None if mode == "citation_only" else 2)


def test_chunk_timing_counts_reasoning_before_content_and_stops_at_last_delta(monkeypatch):
    from dojoagents.agent import provider_stream

    times = iter([10.125, 10.5, 11.125])
    monkeypatch.setattr(provider_stream.time, "perf_counter", lambda: next(times))
    ctx = {"ttfc_ms": None}
    provider_stream.mark_model_chunk(ctx, 10)
    assert ctx == {"ttft_ms": 125, "ttfc_ms": None, "decode_ms": 0}
    provider_stream.mark_model_chunk(ctx, 10, content=True)
    provider_stream.mark_model_chunk(ctx, 10, content=True)
    assert ctx == {"ttft_ms": 125, "ttfc_ms": 500, "decode_ms": 1000}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
async def test_bedrock_search_keeps_text_and_images_in_order(wire, stream):
    p = provider(AWS)
    image = {"image": {"format": "jpeg", "source": {"bytes": b"abc"}}}
    history = [{"role": "user", "content": [{"text": "one"}, image, {"text": "two"}, image]}]
    messages = p.prepare_strands_messages(history, "system")
    body = aws(HOSTED, answer())
    wire[1].append(sse({"type": "response.completed", "response": body}) if stream else httpx.Response(200, json=body))
    result = await p.chat(messages, TOOLS, model=MODELS[AWS], stream=stream)
    assert result.metadata["native_search"]["observed"]
    sent = wire[0][0][1]
    assert sent["tools"][0]["type"] == "web_search"
    expected = {"type": "input_image", "image_url": "data:image/jpeg;base64,YWJj"}
    assert sent["input"][1]["content"] == [{"type": "input_text", "text": "one"}, expected, {"type": "input_text", "text": "two"}, expected]


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["https://example.org/image", "data:image/png;base64,invalid", "s3://some/file"])
async def test_bedrock_search_rejects_unverified_image_sources(wire, url):
    with pytest.raises(ValueError):
        await provider(AWS).chat([{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}], [], model=MODELS[AWS])
    assert not wire[0]
