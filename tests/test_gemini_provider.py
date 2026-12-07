from __future__ import annotations

import json
from unittest.mock import patch

import anyio
import pytest

from dojoagents.agent.context_length import ContextLengthExceededError
from dojoagents.agent.gemini_provider import GeminiHTTPError, GeminiNativeProvider
from dojoagents.agent.provider_state import ProviderConversationState


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("POST", "https://example.com")
            raise httpx.HTTPStatusError("error", request=request, response=httpx.Response(self.status_code, request=request, text=self.text))

    def json(self) -> dict:
        return dict(self._payload)


class _FakeAsyncClient:
    last_url: str | None = None
    last_params: dict | None = None
    last_json: dict | None = None
    last_headers: dict | None = None

    def __init__(self, *args, **kwargs) -> None:
        type(self).last_headers = kwargs.get("headers")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def post(self, url: str, *, params: dict | None = None, json: dict | None = None):
        type(self).last_url = url
        type(self).last_params = params
        type(self).last_json = json
        return _FakeResponse(
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"thought": True, "text": "thinking"},
                                {
                                    "functionCall": {
                                        "name": "portfolio_read_list",
                                        "args": {"market": "us"},
                                        "thoughtSignature": "sig-123",
                                    }
                                },
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 11,
                    "candidatesTokenCount": 7,
                    "totalTokenCount": 18,
                },
            }
        )


class _FakeStreamResponse:
    headers = {"content-type": "text/event-stream"}

    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self._lines = list(lines)
        self.status_code = status_code
        self.text = "\n".join(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("POST", "https://example.com")
            raise httpx.HTTPStatusError("error", request=request, response=httpx.Response(self.status_code, request=request, text=self.text))

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamingAsyncClient(_FakeAsyncClient):
    stream_url: str | None = None
    stream_params: dict | None = None
    stream_json: dict | None = None

    def stream(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None):
        assert method == "POST"
        type(self).stream_url = url
        type(self).stream_params = params
        type(self).stream_json = json
        return _FakeStreamResponse(
            [
                'data: {"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"think "},{"text":"Hel"}]}}]}',
                "",
                'data: {"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"more"},{"text":"lo"}]},"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2,"totalTokenCount":5}}',
                "",
            ]
        )


class _FakeStreamingAggregateAsyncClient(_FakeAsyncClient):
    stream_url: str | None = None
    stream_params: dict | None = None
    stream_json: dict | None = None

    def stream(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None):
        assert method == "POST"
        type(self).stream_url = url
        type(self).stream_params = params
        type(self).stream_json = json
        return _FakeStreamResponse(
            [
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Hel"}]}}]}',
                "",
                'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"MAX_TOKENS"}],'
                '"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2,"totalTokenCount":5}}',
                "",
            ]
        )


class _FakeEventSink:
    async def wait_for_capacity(self) -> None:
        pass

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def thinking_start(self, summary: str = "") -> None:
        self.events.append(("think_start", summary))

    def thinking_delta(self, text: str) -> None:
        self.events.append(("think_delta", text))

    def thinking_end(self, summary: str = "") -> None:
        self.events.append(("think_end", summary))


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_args", [{"market": "cn"}, '{"market":"cn"}'])
async def test_gemini_native_provider_reuses_native_history_and_records_state(stored_args) -> None:
    provider_state = ProviderConversationState()
    native_content = {
        "role": "model",
        "parts": [
            {
                "functionCall": {
                    "name": "portfolio_read_list",
                    "args": stored_args,
                    "thoughtSignature": "prior-sig",
                }
            }
        ],
    }
    provider_state.record_tool_call(
        provider="gemini",
        model="gemini-2.5-pro",
        session_id="s1",
        tool_call_id="call-prev",
        tool_name="portfolio_read_list",
        arguments={"market": "cn"},
        native_model_content=native_content,
    )
    provider = GeminiNativeProvider(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        extra_headers={"X-Tenant-ID": "tenant-42"},
    )

    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeAsyncClient):
        result = await provider.chat(
            [
                {"role": "system", "content": "System prompt"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-prev",
                            "type": "function",
                            "function": {"name": "portfolio_read_list", "arguments": '{"market":"cn"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call-prev", "name": "portfolio_read_list", "content": "[]"},
            ],
            [{"name": "portfolio_read_list", "description": "List portfolios", "parameters": {"type": "object"}}],
            model="gemini-2.5-pro",
            metadata={"session_id": "s1", "_dojo_provider_state": provider_state},
        )

    assert _FakeAsyncClient.last_url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    assert _FakeAsyncClient.last_params is None
    assert _FakeAsyncClient.last_headers["X-Tenant-ID"] == "tenant-42"
    assert _FakeAsyncClient.last_headers["x-goog-api-key"] == "test-key"
    assert _FakeAsyncClient.last_json["systemInstruction"]["parts"][0]["text"] == "System prompt"
    replayed_call = _FakeAsyncClient.last_json["contents"][0]["parts"][0]["functionCall"]
    assert replayed_call == {"name": "portfolio_read_list", "args": {"market": "cn"}, "thoughtSignature": "prior-sig"}
    assert native_content["parts"][0]["functionCall"]["args"] == stored_args
    assert _FakeAsyncClient.last_json["contents"][1]["parts"][0]["functionResponse"]["name"] == "portfolio_read_list"
    assert result.content == ""
    assert result.metadata["reasoning_content"] == "thinking"
    assert result.metadata["usage"]["total_tokens"] == 18
    assert result.tool_calls[0].name == "portfolio_read_list"
    assert result.tool_calls[0].arguments == {"market": "us"}
    assert result.tool_calls[0].metadata["thought_signature"] == "sig-123"
    stored = provider_state.get_tool_call(
        provider="gemini",
        model="gemini-2.5-pro",
        session_id="s1",
        tool_call_id=result.tool_calls[0].id,
    )
    assert stored is not None
    assert stored.native_model_content["parts"][1]["functionCall"]["thoughtSignature"] == "sig-123"


@pytest.mark.asyncio
async def test_gemini_gateway_without_stream_format_uses_complete_response():
    provider = GeminiNativeProvider(api_key="test-key", base_url="https://mock.test/v1beta")
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeAsyncClient):
        result = await provider.chat([], [{"name": "portfolio_read_list"}], model="test", stream=True)

    assert _FakeAsyncClient.last_url == "https://mock.test/v1beta/models/test:generateContent"
    assert [call.name for call in result.tool_calls] == ["portfolio_read_list"]


def test_gemini_adapter_validates_its_stream_format():
    from dojoagents.agent.provider_factory import build_llm_provider
    from dojoagents.config.loader import _to_config

    cfg = _to_config({"llm_provider": {"providers": {"gemini": {"options": {"stream_format": "cumulative"}}}}})
    with pytest.raises(ValueError, match=r"options\.stream_format must be delta or snapshot"):
        build_llm_provider("gemini", cfg.llm_provider.providers["gemini"])


@pytest.mark.asyncio
async def test_gemini_native_provider_streams_text_and_thinking_deltas() -> None:
    provider = GeminiNativeProvider(api_key="test-key", base_url="https://generativelanguage.googleapis.com/v1beta")
    deltas: list[str] = []
    event_sink = _FakeEventSink()

    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient):
        result = await provider.chat(
            [{"role": "user", "content": "Say hello"}],
            [],
            model="gemini-2.5-pro",
            stream=True,
            stream_callback=deltas.append,
            metadata={"session_id": "s1", "_dojo_event_sink": event_sink},
        )

    assert _FakeStreamingAsyncClient.stream_url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:streamGenerateContent"
    assert _FakeStreamingAsyncClient.stream_params == {"alt": "sse"}
    assert _FakeStreamingAsyncClient.last_headers["x-goog-api-key"] == "test-key"
    assert _FakeStreamingAsyncClient.stream_json["contents"][0]["parts"][0]["text"] == "Say hello"
    assert deltas == ["Hel", "lo"]
    assert event_sink.events == [
        ("think_start", ""),
        ("think_delta", "think "),
        ("think_delta", "more"),
        ("think_end", ""),
    ]
    assert result.content == "Hello"
    assert result.metadata["reasoning_content"] == "think more"
    assert result.metadata["reasoning_streamed"] is True
    assert result.metadata["usage"]["total_tokens"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url, stream_format",
    [
        (None, None),
        (None, "snapshot"),
        ("https://aiplatform.googleapis.com/v1/publishers/google", None),
        ("https://aiplatform.googleapis.com/v1/publishers/google", "snapshot"),
        ("https://us-central1-aiplatform.googleapis.com/v1/projects/test/locations/us-central1/publishers/google", None),
        ("https://relay.test/v1beta", "delta"),
    ],
    ids=["developer-api", "developer-api-stale-snapshot", "vertex-express", "vertex-stale-snapshot", "vertex-regional", "delta-relay"],
)
@pytest.mark.parametrize(
    "frames, expected_text",
    [
        ((("1",), ("1",), (".5%",)), "11.5%"),
        ((("1",), ("12",), (".5%",)), "112.5%"),
        ((("1", "2"), ("1", ".5%")), "121.5%"),
    ],
)
async def test_native_stream_appends_repeated_text_deltas_with_tools(base_url, stream_format, frames, expected_text):
    lines = []
    for frame in frames:
        parts = [{"text": text} for text in frame]
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}]}', ""])
    deltas = []
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url=base_url, options={"stream_format": stream_format}).chat(
            [], [{"name": "lookup"}], model="test", stream=True, stream_callback=deltas.append
        )
    assert deltas == [text for frame in frames for text in frame]
    assert result.content == expected_text


@pytest.mark.asyncio
@pytest.mark.parametrize("with_callbacks", [True, False])
async def test_stream_reused_part_position_keeps_thought_and_text_separate(with_callbacks):
    # The same wire position changes channel, followed by both cumulative and incremental text.
    chunks = [
        [{"thought": True, "text": "先"}],
        [{"thought": True, "text": "先分析"}],
        [{"text": "答"}],
        [{"text": "答案"}],
        [{"text": "答案"}],
        [{"text": "如下"}, {"text": "。"}],
        [{"text": "完毕"}],
    ]
    lines = []
    for parts in chunks:
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":2,"totalTokenCount":3}}', ""])

    sink = _FakeEventSink()
    deltas = []
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"}).chat(
            [], [], model="mock-model", stream=True,
            stream_callback=deltas.append if with_callbacks else None,
            metadata={"_dojo_event_sink": sink} if with_callbacks else None,
        )

    assert result.content == "答案如下。完毕"
    assert result.metadata["reasoning_content"] == "先分析"
    assert result.metadata["usage"]["total_tokens"] == 3
    if with_callbacks:
        assert "".join(deltas) == result.content
        assert sink.events == [("think_start", ""), ("think_delta", "先"), ("think_delta", "分析"), ("think_end", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("thought", [False, True], ids=["answer", "reasoning"])
async def test_cumulative_parts_preserve_part_order_in_result_and_stream(thought):
    lines = []
    for snapshot in [("甲",), ("甲", "乙"), ("甲一", "乙二")]:
        parts = [{"text": text, "thought": thought} for text in snapshot]
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}]}', ""])

    sink = _FakeEventSink()
    deltas = []
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"}).chat(
            [], [], model="mock-model", stream=True, stream_callback=deltas.append, metadata={"_dojo_event_sink": sink}
        )

    if thought:
        assert result.content == ""
        assert deltas == []
        assert result.metadata["reasoning_content"] == "甲一乙二"
        assert "".join(text for name, text in sink.events if name == "think_delta") == "甲一乙二"
    else:
        assert result.content == "甲一乙二"
        assert "".join(deltas) == "甲一乙二"


@pytest.mark.asyncio
async def test_multipart_reasoning_does_not_buffer_answer_deltas():
    opening = "```python\n"
    closing = "print(1)\n```"
    chunks = [
        [{"text": "先核对", "thought": True}, {"text": "再检查", "thought": True}],
        [{"text": opening}],
        [{"text": opening + closing}],
    ]
    lines = []
    for index, parts in enumerate(chunks):
        candidate = {"content": {"parts": parts}}
        if index == len(chunks) - 1:
            candidate["finishReason"] = "STOP"
        lines.extend(["data: " + json.dumps({"candidates": [candidate]}), ""])

    deltas = []
    answer_before_next_frame = []
    thinking_before_next_frame = []
    sink = _FakeEventSink()

    class ObservedResponse(_FakeStreamResponse):
        async def aiter_lines(self):
            async for line in super().aiter_lines():
                yield line
                if not line:
                    answer_before_next_frame.append(tuple(deltas))
                    thinking_before_next_frame.append(tuple(sink.events))

    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=ObservedResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"}).chat(
            [], [], model="mock-model", stream=True, stream_callback=deltas.append, metadata={"_dojo_event_sink": sink}
        )

    assert answer_before_next_frame == [(), (opening,), (opening, closing)]
    assert thinking_before_next_frame == [(("think_start", ""),)] * len(chunks)
    assert "".join(deltas) == result.content == opening + closing
    assert sink.events == [("think_start", ""), ("think_delta", "先核对"), ("think_delta", "再检查"), ("think_end", "")]
    assert result.metadata["reasoning_content"] == "先核对再检查"


@pytest.mark.asyncio
async def test_gemini_native_provider_aggregates_stream_chunks_before_final_parse() -> None:
    provider = GeminiNativeProvider(api_key="test-key", base_url="https://generativelanguage.googleapis.com/v1beta")
    deltas: list[str] = []

    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAggregateAsyncClient):
        result = await provider.chat(
            [{"role": "user", "content": "Say hello"}],
            [],
            model="gemini-2.5-pro",
            stream=True,
            stream_callback=deltas.append,
            metadata={"session_id": "s1"},
        )

    assert deltas == ["Hel"]
    assert result.content == "Hel"
    assert result.metadata["usage"]["total_tokens"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame_style, with_ids",
    [
        ("delta", False),
        ("delta", True),
        ("identical-delta", False),
        ("native-multipart-delta", False),
        ("relay-multipart-delta", False),
        ("tool-snapshot", False),
        ("tool-snapshot-after-deltas", False),
        ("tool-snapshot-with-new-identical-call", False),
        ("full-snapshot", False),
    ],
)
async def test_stream_with_declared_tools_preserves_parallel_calls_and_streams_followup(frame_style, with_ids):
    import httpx

    tools = [{"name": "lookup", "description": "Look up a symbol", "parameters": {"type": "object"}}]
    history = [{"role": "user", "content": "Compare the symbols"}]
    options = {"model": "test-model", "stream": True, "metadata": {"session_id": "s1", "_dojo_provider_state": ProviderConversationState()}}
    symbols = ["A", "A" if frame_style == "identical-delta" else "B"]
    if frame_style in {"native-multipart-delta", "relay-multipart-delta"}:
        symbols = ["A", "A", "B"]
    elif frame_style == "tool-snapshot-with-new-identical-call":
        symbols.append("B")
    native_parts = [
        {"text": "Checking."},
        {"thoughtSignature": "signature", "functionCall": {"name": "lookup", "args": {"symbol": "A"}}},
        *({"functionCall": {"name": "lookup", "args": {"symbol": symbol}}} for symbol in symbols[1:]),
    ]
    if with_ids:
        for index, part in enumerate(native_parts[1:]):
            part["functionCall"]["id"] = f"lookup-{index}"
    frames = [native_parts[:1], native_parts[1:2]]
    if frame_style in {"delta", "identical-delta", "native-multipart-delta", "relay-multipart-delta"}:
        frames.append(native_parts[2:])
    else:
        if frame_style == "tool-snapshot-after-deltas":
            frames.append(native_parts[2:])
        elif frame_style == "tool-snapshot-with-new-identical-call":
            frames.append(native_parts[:3])
        snapshot = native_parts if frame_style == "full-snapshot" else native_parts[1:]
        frames.extend([snapshot, snapshot])
    answer = []
    requests = []

    class Frames(httpx.AsyncByteStream):
        async def __aiter__(self):
            for parts in frames:
                candidate = {"content": {"role": "model", "parts": parts}}
                yield ("data: " + json.dumps({"candidates": [candidate]}) + "\n\n").encode()
                if parts == [{"text": "Result "}]:
                    assert answer == ["Result "]
            yield b'data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":2}}\n\n'

    def respond(request):
        assert request.url.path.endswith(":streamGenerateContent") and request.url.params["alt"] == "sse"
        body = json.loads(request.content)
        assert body["tools"][0]["functionDeclarations"][0]["name"] == "lookup"
        requests.append(body)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Frames())

    client_type = httpx.AsyncClient
    with patch.object(httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)):
        base_url = None if frame_style == "native-multipart-delta" else "https://mock.test"
        stream_format = "snapshot" if "snapshot" in frame_style else "delta"
        provider = GeminiNativeProvider(api_key="test-key", base_url=base_url, options={"stream_format": stream_format})
        planning = await provider.chat(history, tools, **options, stream_callback=answer.append)
        assert planning.content == "".join(answer) == "Checking."
        calls = planning.tool_calls
        assert [c.arguments for c in calls] == [{"symbol": symbol} for symbol in symbols]
        assert len({c.id for c in calls}) == len(symbols)
        history.append({"role": "assistant", "content": planning.content, "tool_calls": [
            {"id": c.id, "function": {"name": c.name, "arguments": json.dumps(c.arguments)}} for c in calls
        ]})
        history.extend({"role": "tool", "name": c.name, "tool_call_id": c.id, "content": c.arguments["symbol"]} for c in calls)
        frames = [[{"text": "Result "}], [{"text": "ready"}]]
        answer.clear()
        summary = await provider.chat(history, tools, **options, stream_callback=answer.append)
    assert len(requests) == 2
    assert requests[1]["contents"][1]["parts"] == native_parts
    responses = requests[1]["contents"][2]["parts"]
    assert [p["functionResponse"]["name"] for p in responses] == ["lookup"] * len(symbols)
    expected_ids = [f"lookup-{index}" if with_ids else None for index in range(len(symbols))]
    assert [p["functionResponse"].get("id") for p in responses] == expected_ids
    assert len(requests[1]["contents"]) == 3
    assert summary.content == "".join(answer) == "Result ready"
    assert not summary.tool_calls
    assert planning.metadata["usage"]["total_tokens"] == summary.metadata["usage"]["total_tokens"] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frames, expected_args, final_id",
    [
        ([{"symbol": "A"}, {"symbol": "A"}], {"symbol": "A"}, None),
        ([{"symbol": "A", "old": True}, {"symbol": "AB"}], {"symbol": "AB"}, None),
        (['{"symbol":"A"}', '{"symbol":"AB"}'], {"symbol": "AB"}, None),
        (['{"symbol":', '{"symbol":"AB"}'], {"symbol": "AB"}, None),
        ([{"symbol": "A"}, {"symbol": "AB"}], {"symbol": "AB"}, "lookup-1"),
    ],
)
async def test_snapshot_updates_single_tool_by_position(frames, expected_args, final_id):
    lines = []
    for index, args in enumerate(frames):
        call = {"name": "lookup", "args": args}
        if final_id and index == len(frames) - 1:
            call["id"] = final_id
        parts = [{"functionCall": call}]
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}]}', ""])
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"}).chat(
            [], [{"name": "lookup"}], model="test", stream=True
        )
    assert [(call.name, call.arguments) for call in result.tool_calls] == [("lookup", expected_args)]
    assert result.tool_calls[0].id == (final_id or "gemini-call-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["filter", "symbol"])
@pytest.mark.parametrize("complete", [True, False], ids=["complete", "truncated"])
async def test_snapshot_keeps_nested_argument_fragments_in_their_parent(field, complete):
    calls = [
        {"id": "lookup-1", "name": "lookup", "args": f'{{{json.dumps(field)}:'},
        {"id": "lookup-1", "args": '{"symbol":"A"}'},
    ]
    if complete:
        calls.append({"id": "lookup-1", "args": "}"})
    lines = []
    for call in calls:
        parts = [{"functionCall": call}]
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}]}', ""])
    provider = GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"})
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        if not complete:
            with pytest.raises(ValueError, match="invalid tool arguments"):
                await provider.chat([], [{"name": "lookup"}], model="test", stream=True)
            return
        result = await provider.chat([], [{"name": "lookup"}], model="test", stream=True)

    assert [(call.id, call.arguments) for call in result.tool_calls] == [("lookup-1", {field: {"symbol": "A"}})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, message, expected_error",
    [
        (400, "This model's maximum context length is 8 tokens, but you requested 10 tokens", ContextLengthExceededError),
        (400, "Request rejected for credential test-key", GeminiHTTPError),
        (429, None, GeminiHTTPError),
    ],
)
async def test_stream_http_error_preserves_status_and_uses_available_error_details(status, message, expected_error):
    import httpx

    class ErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            if message is None:
                yield b'{"error":'
                raise httpx.RemoteProtocolError("truncated HTTP error body")
            yield json.dumps({"error": {"message": message}}).encode()

    def respond(request):
        assert request.url.path.endswith(":streamGenerateContent")
        return httpx.Response(status, headers={"content-type": "application/json"}, stream=ErrorBody())

    client_type = httpx.AsyncClient
    with patch.object(httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)):
        with pytest.raises(expected_error) as error:
            await GeminiNativeProvider(api_key="test-key").chat([], [{"name": "lookup"}], model="test", stream=True)

    if expected_error is ContextLengthExceededError:
        assert error.value.max_context == 8
        assert error.value.requested_tokens == 10
    else:
        assert error.value.status_code == status
    assert "test-key" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("body_kind", ["oversized", "stalled", "encoded"])
async def test_stream_http_error_diagnostic_read_is_bounded(monkeypatch, body_kind):
    import httpx

    from dojoagents.agent import gemini_provider

    monkeypatch.setattr(gemini_provider, "_STREAM_ERROR_MAX_BYTES", 32)
    monkeypatch.setattr(gemini_provider, "_STREAM_ERROR_TIMEOUT", 0.05)
    chunks = []
    closed = []

    class ErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunks.append("first")
            if body_kind == "stalled":
                yield b"partial"
                await anyio.sleep_forever()
            else:
                yield b"x" * 32
                pytest.fail("the adapter read past the diagnostic limit")

        async def aclose(self):
            closed.append(True)

    def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        headers = {"content-encoding": "gzip"} if body_kind == "encoded" else {}
        return httpx.Response(503, headers=headers, stream=ErrorBody())

    client_type = httpx.AsyncClient
    with patch.object(httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)):
        with anyio.fail_after(2), pytest.raises(GeminiHTTPError) as error:
            await GeminiNativeProvider(api_key="test-key").chat([], [], model="test", stream=True)
    assert error.value.status_code == 503
    assert chunks == ([] if body_kind == "encoded" else ["first"])
    assert closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_frame, expected_error",
    [
        (None, "stream ended without a complete response"),
        ({"candidates": [{"finishReason": "FINISH_REASON_UNSPECIFIED"}]}, "stream ended without a complete response"),
        ({"error": {"status": "UNAVAILABLE", "message": "upstream error for test-key"}}, "returned an error in the stream"),
    ],
)
async def test_incomplete_text_stream_does_not_complete_tool_followup(last_frame, expected_error):
    history = [
        {"role": "user", "content": "Find A"},
        {"role": "assistant", "tool_calls": [{"id": "lookup-1", "function": {"name": "lookup", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "lookup-1", "name": "lookup", "content": "Found A"},
    ]
    lines = ['data: {"candidates":[{"content":{"parts":[{"text":"The result is "}]}}]}', ""]
    if last_frame is not None:
        lines.extend(["data: " + json.dumps(last_frame), ""])
    deltas = []
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ), pytest.raises(RuntimeError, match=expected_error) as error:
        await GeminiNativeProvider(api_key="test-key").chat(history, [{"name": "lookup"}], model="test", stream=True, stream_callback=deltas.append)
    assert deltas == ["The result is "]
    assert "test-key" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines, expected_text",
    [
        (['data: {"candidates":[{"content":{"parts":[{"text":"Found A"}]}}]}', "", "data: [DONE]", ""], "Found A"),
        (['data: {"promptFeedback":{"blockReason":"SAFETY"}}', ""], ""),
    ],
)
async def test_text_stream_accepts_done_marker_and_prompt_block(lines, expected_text):
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key").chat([], [{"name": "lookup"}], model="test", stream=True)
    assert result.content == expected_text


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_text", ["", " Which details matter?"])
async def test_native_tool_followup_preserves_signed_text_part(signed_text):
    native_parts = [
        {"text": "Checking."},
        {"text": signed_text, "thoughtSignature": "text-signature"},
        {"text": " Continuing."},
        {"functionCall": {"id": "lookup-1", "name": "lookup", "args": {}}, "thoughtSignature": "tool-signature"},
    ]
    lines = []
    for part in native_parts:
        lines.extend(["data: " + json.dumps({"candidates": [{"content": {"role": "model", "parts": [part]}}]}), ""])
    lines.extend(['data: {"candidates":[{"finishReason":"STOP"}]}', ""])

    provider = GeminiNativeProvider(api_key="test-key")
    options = {"model": "test", "stream": True, "metadata": {"session_id": "s1", "_dojo_provider_state": ProviderConversationState()}}
    history = [{"role": "user", "content": "Use lookup"}]
    tools = [{"name": "lookup"}]
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient):
        with patch.object(_FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)):
            planning = await provider.chat(history, tools, **options)
        assert planning.content == "Checking." + signed_text + " Continuing."
        call = planning.tool_calls[0]
        history.extend([
            {"role": "assistant", "content": planning.content, "tool_calls": [
                {"id": call.id, "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}
            ]},
            {"role": "tool", "name": call.name, "tool_call_id": call.id, "content": "result"},
        ])
        await provider.chat(history, tools, **options)

    assert _FakeStreamingAsyncClient.stream_json["contents"][1]["parts"] == native_parts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_candidates",
    [
        [{"finishReason": "STOP", "content": None}],
        [{"finishReason": "STOP", "content": {"parts": None}}],
        [{"finishReason": "STOP"}, {"finishReason": None}],
    ],
)
async def test_null_terminal_fields_preserve_completed_tool_call(terminal_candidates):
    tool = {"functionCall": {"id": "lookup-1", "name": "lookup", "args": {"symbol": "A"}}}
    lines = []
    for candidate in [{"content": {"parts": [tool]}}, *terminal_candidates]:
        lines.extend(["data: " + json.dumps({"candidates": [candidate]}), ""])
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ):
        result = await GeminiNativeProvider(api_key="test-key", base_url="https://mock.test", options={"stream_format": "snapshot"}).chat(
            [], [{"name": "lookup"}], model="test", stream=True
        )
    assert [(call.id, call.name, call.arguments) for call in result.tool_calls] == [("lookup-1", "lookup", {"symbol": "A"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", [None, "MAX_TOKENS"])
async def test_incomplete_stream_does_not_return_executable_tools(finish_reason):
    candidate = {"content": {"parts": [{"functionCall": {"name": "lookup", "args": {"symbol": "A"}}}]}}
    if finish_reason:
        candidate["finishReason"] = finish_reason
    lines = ["data: " + json.dumps({"candidates": [candidate]}), ""]
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ), pytest.raises(RuntimeError, match="tool call stream ended"):
        await GeminiNativeProvider(api_key="test-key").chat([], [{"name": "lookup"}], model="test", stream=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [None, {"symbol": "A"}])
async def test_stop_does_not_make_an_unfinished_tool_call_executable(arguments):
    call = {"name": "lookup", "willContinue": True}
    if arguments is not None:
        call["args"] = arguments
    chunk = {"content": {"parts": [{"functionCall": call}]}}
    lines = ["data: " + json.dumps({"candidates": [chunk]}), "", 'data: {"candidates":[{"finishReason":"STOP"}]}', ""]
    with patch("dojoagents.agent.gemini_provider.httpx.AsyncClient", _FakeStreamingAsyncClient), patch.object(
        _FakeStreamingAsyncClient, "stream", return_value=_FakeStreamResponse(lines)
    ), pytest.raises(ValueError, match="incomplete tool call"):
        await GeminiNativeProvider(api_key="test-key").chat([], [{"name": "lookup"}], model="test", stream=True)
