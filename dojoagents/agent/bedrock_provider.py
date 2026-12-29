"""Bedrock Converse adapter for text, inline user images and client-side tools."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextlib import closing
from contextvars import ContextVar
from copy import deepcopy

import anyio
import boto3
from botocore.config import Config
from botocore.credentials import CredentialResolver
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError
from botocore.session import Session
from botocore.tokens import ScopedEnvTokenProvider
from botocore.response import URLLib3ReadTimeoutError as StreamReadTimeout

from dojoagents.agent.context_length import ContextLengthExceededError, parse_context_length_error
from dojoagents.agent.events import emit_stream_delta
from dojoagents.agent.multimodal import parse_data_image_url
from dojoagents.agent.models import LLMResult, ToolCall
from dojoagents.agent.provider_stream import mark_model_chunk
from dojoagents.agent.providers import ProviderReadTimeout, log_model_request, model_request_log
from dojoagents.agent.telemetry import LLMCallEvent, emit
from dojoagents.config.bedrock import CONVERSE_MAX_IMAGES, CONVERSE_MAX_IMAGE_BYTES, bedrock_location, validate_bedrock_key, validate_bedrock_model
from dojoagents.config.models import LLMProviderConfig
from dojoagents.utils.async_runtime import run_sync_bounded, sdk_io_limiter

# botocore logs the signed request before before-send. Filter only our SDK calls.
_sdk_active = ContextVar("bedrock_sdk_active", default=False)


def _outside_bedrock(record):
    return not _sdk_active.get()


for _logger in ("botocore.endpoint", "botocore.auth", "botocore.parsers", "botocore.httpsession", "botocore.retryhandler", "urllib3.connectionpool"):
    logging.getLogger(_logger).addFilter(_outside_bedrock)


class BedrockError(RuntimeError):
    """Only safe diagnostics may cross the adapter boundary."""

    provider_usage = None


def _client(key, connect_timeout, region):
    region, endpoint = bedrock_location(region=region)
    sdk = Session()
    sdk.get_component("config_store").set_config_variable("profile", None)
    sdk.set_config_variable("config_file", os.devnull)
    sdk.set_config_variable("credentials_file", os.devnull)
    sdk.register_component("credential_provider", CredentialResolver([]))
    sdk.register_component("token_provider", ScopedEnvTokenProvider(sdk, {"AWS_BEARER_TOKEN_BEDROCK": key}))
    client = boto3.Session(botocore_session=sdk).client(
        "bedrock-runtime",
        region_name=region,
        endpoint_url=endpoint,
        config=Config(signature_version="bearer", connect_timeout=connect_timeout, read_timeout=120, defaults_mode="standard", retries={"total_max_attempts": 1}),
    )

    def check_request(request, **kwargs):
        if not request.url.startswith(endpoint + "/model/") or request.headers.get("Authorization") != ("Bearer " + key).encode():
            raise BedrockError("Bedrock endpoint or authentication mismatch")

    client.meta.events.register("before-send.bedrock-runtime", check_request)
    return client


def _tool_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise BedrockError("Invalid Bedrock tool ID")
    return value


def _tool_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise BedrockError("Invalid Bedrock tool name")
    return value


def _arguments(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise BedrockError("Invalid Bedrock tool JSON") from None
    if not isinstance(value, dict):
        raise BedrockError("Expected Bedrock tool arguments to be an object")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        raise BedrockError("Invalid Bedrock tool arguments") from None
    return value


def _is_haiku_55(model):
    return model == "anthropic.claude-haiku-5-5" or model.split(".", 1)[-1] == "anthropic.claude-haiku-5-5"


def _haiku_no_arg_tools(body):
    if not _is_haiku_55(body["modelId"]):
        return set()
    names = set()
    for entry in body.get("toolConfig", {}).get("tools", []):
        spec = entry["toolSpec"]
        schema = spec["inputSchema"]["json"]
        # Bare object schemas can be placeholders. Exclude unknown constraints on {}.
        if (
            isinstance(schema, dict)
            and schema.get("type") == "object"
            and schema.get("properties") == {}
            and schema.get("required", []) == []
            and schema.get("additionalProperties", False) is False
            and schema.keys() <= {"type", "properties", "required", "additionalProperties", "title", "description"}
        ):
            names.add(spec["name"])
    return names


def _user_image(part):
    if "image" in part:
        image = part["image"]
        if not isinstance(image, dict) or not isinstance(image.get("source"), dict):
            raise BedrockError("Invalid Bedrock image")
        fmt, data = image.get("format"), image["source"].get("bytes")
    else:
        source = part.get("image_url")
        parsed = parse_data_image_url(source.get("url", "")) if isinstance(source, dict) else None
        if not parsed:
            raise BedrockError("Bedrock expects an inline image")
        fmt, data = parsed
    if fmt not in ("png", "jpeg", "gif", "webp") or not isinstance(data, bytes) or not data or len(data) > CONVERSE_MAX_IMAGE_BYTES:
        raise BedrockError("Invalid Bedrock image format or size (maximum 3.75 MB)")
    return {"image": {"format": fmt, "source": {"bytes": data}}}


def _request(messages, tools, model):
    body = {"modelId": model, "messages": []}
    if _is_haiku_55(model):
        body["additionalModelRequestFields"] = {"thinking": {"type": "disabled"}}
    if tools:
        specs = []
        names = set()
        for tool in tools:
            name = _tool_name(tool["name"])
            if name in names:
                raise BedrockError("Duplicate Bedrock tool name")
            names.add(name)
            spec = {"name": name, "inputSchema": {"json": tool["parameters"]}}
            if tool.get("description"):
                spec["description"] = tool["description"]
            specs.append({"toolSpec": spec})
        body["toolConfig"] = {"tools": specs}

    pending = set()
    image_count = 0
    for msg in messages:
        role = msg["role"]
        content = msg.get("content")
        if role == "system":
            if not isinstance(content, str):
                raise BedrockError("Unsupported Bedrock system content")
            if content.strip():
                body.setdefault("system", []).append({"text": content})
            continue
        if role == "tool":
            result = {"toolUseId": msg["tool_call_id"], "content": [{"text": content}], "status": msg.get("status", "success")}
            role, content = "user", [{"toolResult": result}]
        if role not in ("assistant", "user"):
            raise BedrockError("Unsupported Bedrock message role")
        if role == "assistant" and pending:
            raise BedrockError("Missing Bedrock tool results")
        blocks = []
        parts = list(content) if isinstance(content, list) else [{"text": content or ""}]
        for tc in msg.get("tool_calls") or ():
            fn = tc["function"]
            parts.append({"toolUse": {"toolUseId": tc["id"], "name": fn["name"], "input": fn["arguments"]}})
        for part in parts:
            if "image" in part or part.get("type") == "image_url":
                if role != "user" or pending:
                    raise BedrockError("Images are only supported in user messages")
                image_count += 1
                if image_count > CONVERSE_MAX_IMAGES:
                    raise BedrockError("Bedrock supports at most 20 images")
                blocks.append(_user_image(part))
            elif "text" in part:
                if part["text"].strip():
                    blocks.append({"text": part["text"]})
            elif "toolUse" in part and role == "assistant":
                call = part["toolUse"]
                ident = _tool_id(call["toolUseId"])
                if ident in pending:
                    raise BedrockError("Duplicate Bedrock tool request")
                pending.add(ident)
                blocks.append({"toolUse": {"toolUseId": ident, "name": _tool_name(call["name"]), "input": _arguments(call["input"])}})
            elif "toolResult" in part and role == "user":
                result = part["toolResult"]
                ident = _tool_id(result["toolUseId"])
                if ident not in pending:
                    raise BedrockError("Unmatched Bedrock tool result")
                pending.remove(ident)
                values = result["content"]
                if not values or any(set(b) not in ({"text"}, {"json"}) for b in values):
                    raise BedrockError("Unsupported Bedrock tool result")
                blocks.append({"toolResult": {"toolUseId": ident, "content": values, "status": result.get("status") or "success"}})
            elif "reasoningContent" in part:
                # Historical reasoning from other providers must never be replayed.
                continue
            else:
                raise BedrockError("Unsupported Bedrock content block")
        if blocks:
            history = body["messages"]
            if history and history[-1]["role"] == role:
                history[-1]["content"].extend(blocks)
            else:
                history.append({"role": role, "content": blocks})
        if pending and role == "user" and not any("toolResult" in b for b in blocks):
            raise BedrockError("Missing Bedrock tool results")
    if pending or not body["messages"]:
        raise BedrockError("Incomplete Bedrock history")
    return body


def _usage(raw):
    if not isinstance(raw, dict):
        return None
    read, write = raw.get("cacheReadInputTokens", 0), raw.get("cacheWriteInputTokens", 0)
    values = (raw.get("inputTokens"), raw.get("outputTokens"), read, write)
    if not all(type(v) is int and v >= 0 for v in values):
        return None
    prompt = raw["inputTokens"] + read + write
    return dict(prompt_tokens=prompt, completion_tokens=raw["outputTokens"], total_tokens=prompt + raw["outputTokens"], cache_read_tokens=read, cache_write_tokens=write)


class _ReasoningDelta:
    """Assemble a single Converse union block, never a visible text delta."""

    def __init__(self):
        self.redacted = bytearray()
        self.text = []
        self.signature = []

    def add(self, delta):
        if isinstance(delta, dict) and len(delta) == 1:
            key, value = next(iter(delta.items()))
            if key == "redactedContent" and isinstance(value, bytes) and value and not self.text:
                self.redacted.extend(value)
                return
            if not self.redacted and isinstance(value, str):
                if key == "text" and not self.signature:
                    self.text.append(value)
                    return
                if key == "signature" and self.text and value:
                    self.signature.append(value)
                    return
        raise BedrockError("Unsupported Bedrock stream delta")

    def finish(self):
        if self.redacted:
            return {"reasoningContent": {"redactedContent": bytes(self.redacted)}}
        value = {"text": "".join(self.text)}
        if self.signature:
            value["signature"] = "".join(self.signature)
        return {"reasoningContent": {"reasoningText": value}}


def _valid_reasoning(value):
    if not isinstance(value, dict) or len(value) != 1:
        return False
    if "redactedContent" in value:
        return isinstance(value["redactedContent"], bytes) and bool(value["redactedContent"])
    text = value.get("reasoningText")
    return (
        isinstance(text, dict)
        and set(text) <= {"text", "signature"}
        and isinstance(text.get("text"), str)
        and ("signature" not in text or (isinstance(text["signature"], str) and bool(text["signature"])))
    )


_CONTINUATION = "_dojo_bedrock_continuation"


class _Continuation:
    """Private to one invocation_state. Never put native blocks on a result, tool or Strands message."""

    __slots__ = ("scope", "_system", "_visible", "_turns")

    def __init__(self, scope):
        self.scope = scope
        self._turns = {}

    def remember(self, system, visible, blocks, result):
        self._system = system
        # Strands merges text, then emits tools. Keep the wire ordering separately.
        projected = [{"text": result.content}] if result.content.strip() else []
        projected.extend({"toolUse": {"toolUseId": t.id, "name": t.name, "input": t.arguments}} for t in result.tool_calls)
        self._visible = deepcopy([*visible, {"role": "assistant", "content": projected}])
        # Streaming tool input arrives as JSON fragments. Replay validated objects.
        native = deepcopy(blocks)
        calls = iter(result.tool_calls)
        for block in native:
            if "toolUse" in block:
                block["toolUse"]["input"] = deepcopy(next(calls).arguments)
        self._turns[len(visible)] = native

    def restore(self, body):
        history = body["messages"]
        size = len(self._visible)
        if self._system != body.get("system") or len(history) <= size or history[:size] != self._visible:
            raise BedrockError("Bedrock tool continuation history changed")
        # Patch only the outbound request, never the public transcript or the tool results.
        body["messages"] = list(history)
        for index, blocks in self._turns.items():
            body["messages"][index] = {"role": "assistant", "content": blocks}


def _result(blocks, stop, usage, names):
    calls, text, ids = [], [], set()
    for block in blocks:
        if set(block) == {"reasoningContent"} and _valid_reasoning(block["reasoningContent"]):
            continue
        if set(block) == {"text"}:
            text.append(block["text"])
        elif set(block) == {"toolUse"}:
            tool = block["toolUse"]
            ident = _tool_id(tool["toolUseId"])
            if tool["name"] not in names or ident in ids:
                raise BedrockError("Unexpected or duplicate Bedrock tool call")
            ids.add(ident)
            calls.append(ToolCall(ident, tool["name"], _arguments(tool["input"])))
        else:
            raise BedrockError("Unexpected Bedrock output block")
    content = "".join(text)
    if stop != ("tool_use" if calls else "end_turn") or (not calls and not content.strip()):
        reason = stop if stop in {"max_tokens", "content_filtered", "guardrail_intervened", "model_context_window_exceeded"} else "invalid_response"
        raise BedrockError(f"Bedrock incomplete response ({reason})")
    return LLMResult(content, calls, {"provider": "bedrock", "stop_reason": stop, **({"usage": usage} if usage else {"usage_available": False})})


def _receipt(response, ctx):
    metadata = response.get("ResponseMetadata", {})
    status = metadata.get("HTTPStatusCode")
    if type(status) is int:
        ctx["http_status"] = status
    request_id = metadata.get("RequestId")
    if isinstance(request_id, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", request_id):
        ctx["aws_request_id"] = request_id


def _read_stream(events, ctx, started, callback, response, *, no_arg_tools=()):
    opened = False
    saw_tool_delta = False
    blocks = []
    current = None
    stop = None
    iterator = iter(events)
    while True:
        anyio.from_thread.check_cancelled()
        event = next(iterator, None)
        if event is None:
            break
        anyio.from_thread.check_cancelled()
        if not opened:
            if event.get("messageStart", {}).get("role") != "assistant":
                raise BedrockError("Invalid Bedrock stream start")
            opened = ctx["stream_opened"] = True
            continue
        if "metadata" in event and stop is not None:
            response["usage"] = event["metadata"].get("usage")
            continue
        if stop is not None:
            raise BedrockError("Unexpected event after Bedrock stop")
        if "messageStop" in event:
            if current is not None:
                raise BedrockError("Incomplete Bedrock stream block")
            stop = event["messageStop"]["stopReason"]
            continue
        if len(event) != 1:
            raise BedrockError("Invalid Bedrock stream event")
        kind, data = next(iter(event.items()))
        if data.get("contentBlockIndex") != len(blocks):
            raise BedrockError("Unexpected Bedrock stream block index")
        if kind == "contentBlockStart" and current is None:
            start = data["start"]
            if not start:
                current = {}
            elif set(start) == {"toolUse"}:
                current = {"toolUse": {**start["toolUse"], "input": ""}}
            elif set(start) == {"text"}:
                current = {"text": ""}
            else:
                raise BedrockError("Unsupported Bedrock stream block")
        elif kind == "contentBlockDelta":
            delta = data["delta"]
            if delta.get("text") or delta.get("reasoningContent") or (delta.get("toolUse") or {}).get("input"):
                mark_model_chunk(ctx, started, content=bool(delta.get("text", "").strip()))
            if set(delta) == {"reasoningContent"} and (not current or isinstance(current, _ReasoningDelta)):
                current = current or _ReasoningDelta()
                current.add(delta["reasoningContent"])
            elif isinstance(current, _ReasoningDelta):
                raise BedrockError("Unsupported Bedrock stream delta")
            elif set(delta) == {"text"} and (not current or "text" in current):
                if not current:
                    current = {"text": ""}
                value = delta["text"]
                current["text"] += value
                if value and callback:
                    anyio.from_thread.run(emit_stream_delta, callback, value)
            elif set(delta) == {"toolUse"} and current and "toolUse" in current:
                current["toolUse"]["input"] += delta["toolUse"]["input"]
                saw_tool_delta = True
            else:
                raise BedrockError("Unsupported Bedrock stream delta")
        elif kind == "contentBlockStop" and current is not None:
            # Haiku may send an empty input delta. Wait for all chunks and reject missing deltas.
            if isinstance(current, _ReasoningDelta):
                current = current.finish()
            elif saw_tool_delta:
                tool = current["toolUse"]
                if tool["input"] == "" and tool["name"] in no_arg_tools:
                    tool["input"] = {}
                saw_tool_delta = False
            blocks.append(current or {"text": ""})
            current = None
        else:
            raise BedrockError("Unexpected Bedrock stream event")
    if not stop:
        raise BedrockError("Missing Bedrock stream stop")
    return blocks, stop


def _invoke(key, timeout, body, stream, ctx, started, callback, response):
    token = _sdk_active.set(True)
    try:
        with closing(_client(key, timeout, ctx["region"])) as client:
            anyio.from_thread.check_cancelled()
            method = client.converse_stream if stream else client.converse
            response.update(method(**body))
            _receipt(response, ctx)
            if stream:
                with closing(response["stream"]) as events:
                    return _read_stream(events, ctx, started, callback, response, no_arg_tools=_haiku_no_arg_tools(body))
            return response["output"]["message"]["content"], response["stopReason"]
    finally:
        _sdk_active.reset(token)


async def _invoke_bounded(*args):
    limiter = sdk_io_limiter()
    borrower = object()
    await limiter.acquire_on_behalf_of(borrower)
    lock = threading.Lock()
    state = {"started": False, "abandoned": False}

    def invoke():
        with lock:
            if state["abandoned"]:
                return None
            state["started"] = True
        try:
            return _invoke(*args)
        finally:
            anyio.from_thread.run_sync(limiter.release_on_behalf_of, borrower)

    try:
        # The shared SDK permit stays with the worker until the blocking call exits.
        return await run_sync_bounded(invoke, limiter=anyio.CapacityLimiter(1), abandon_on_cancel=True)
    finally:
        with lock:
            if not state["started"]:
                state["abandoned"] = True
                limiter.release_on_behalf_of(borrower)


class BedrockNativeProvider:
    name = "bedrock"

    def __init__(self, config: LLMProviderConfig):
        self.config = config
        self._continuation_owner = object()
        # The service may overlay several independently scoped credentials before model selection.
        regions = config.options.get("model_regions", {})
        if not isinstance(regions, dict):
            raise ValueError("Invalid Bedrock model region mapping")
        if config.model in regions:
            self.region, self.base_url = bedrock_location(region=regions[config.model])
        else:
            self.region, self.base_url = bedrock_location(config.base_url, config.options.get("region"))

    @property
    def cache_base_url(self) -> str:
        # A model credential can override the provider-wide endpoint.
        return self.base_url

    @staticmethod
    def prepare_strands_messages(history, system_prompt):
        # Preserve native tool result JSON, status and block ordering.
        system = [{"role": "system", "content": system_prompt}] if system_prompt else []
        return [*system, *history]

    async def chat(self, messages, tools, *, model, stream=False, metadata=None, stream_callback=None) -> LLMResult:
        """Direct tool callers must reuse a private metadata dict per run, then discard it."""
        cfg = self.config
        started_at = time.time()
        response = {}
        prior = metadata.pop(_CONTINUATION, None) if metadata is not None else None
        with model_request_log(self.name, model, metadata, requested=stream, effective=stream, tool_count=len(tools), max_attempts=1) as (ctx, started):
            ctx.update(region=self.region, operation="ConverseStream" if stream else "Converse")
            validate_bedrock_model(model)
            if cfg.model != model or cfg.extra_headers or cfg.max_retries:
                raise BedrockError("Bedrock requires the selected model, no custom headers and zero retries")
            key = cfg.model_keys.get(model) or cfg.api_key
            validate_bedrock_key(key)
            scope = (self._continuation_owner, model, self.region, ctx["session_id"], ctx["run_id"], (metadata or {}).get("run_id"))
            state = prior if isinstance(prior, _Continuation) and prior.scope == scope else None
            try:
                body = _request(messages, tools, model)
                visible = body["messages"]
                if state is not None:
                    state.restore(body)
                ctx["attempt"] = 1
                log_model_request("llm_request_attempt", ctx)
                blocks, stop = await _invoke_bounded(
                    key,
                    cfg.connect_timeout or 5,
                    body,
                    stream,
                    ctx,
                    started,
                    stream_callback,
                    response,
                )
                await anyio.lowlevel.checkpoint()
                raw_usage = response.get("usage")
                usage = _usage(raw_usage)
                if usage and type(raw_usage.get("totalTokens")) is int and raw_usage["totalTokens"] != usage["total_tokens"]:
                    ctx["aws_total_token_difference"] = raw_usage["totalTokens"] - usage["total_tokens"]
                result = _result(blocks, stop, usage, {t["name"] for t in tools})
                if result.tool_calls:
                    reasoning = [b["reasoningContent"] for b in blocks if "reasoningContent" in b]
                    if reasoning and metadata is None:
                        # Preserve the legacy stateless Luna API for redacted-only output.
                        if not (model == "openai.gpt-6-luna" or model.endswith(".openai.gpt-6-luna")) or any("reasoningText" in b for b in reasoning):
                            raise BedrockError("Bedrock tool continuation requires a shared per-run metadata dict")
                    elif reasoning:
                        state = state or _Continuation(scope)
                        state.remember(body.get("system"), visible, blocks, result)
                    if state is not None:
                        metadata[_CONTINUATION] = state
            except anyio.get_cancelled_exc_class():
                raise
            except Exception as exc:
                if isinstance(exc, BedrockError):
                    error = exc
                elif isinstance(exc, ClientError):
                    _receipt(exc.response, ctx)
                    detail = exc.response.get("Error", {})
                    code = detail.get("Code", "")
                    if not re.fullmatch(r"[A-Za-z]{1,64}Exception", code) or key in code:
                        code = "ServiceError"
                    ctx["aws_code"] = code
                    if code == "ValidationException" and not ctx["stream_opened"]:
                        limit, requested = parse_context_length_error(detail.get("Message", ""))
                        if limit or requested:
                            # The bridge may retry after compaction. Recheck the original prefix on that attempt.
                            if state is not None:
                                metadata[_CONTINUATION] = state
                            raise ContextLengthExceededError("Bedrock context length exceeded", max_context=limit, requested_tokens=requested) from None
                    error = BedrockError(f"Bedrock {code} (HTTP {ctx.get('http_status', 'unknown')}, Request ID {ctx.get('aws_request_id', 'unknown')})")
                elif isinstance(exc, (ReadTimeoutError, StreamReadTimeout)):
                    error = ProviderReadTimeout(self.name, "Bedrock 响应超时")
                elif isinstance(exc, ConnectTimeoutError):
                    error = BedrockError("Bedrock connection timed out")
                else:
                    error = BedrockError("Bedrock request or response validation failed")
                error.provider_usage = _usage(response.get("usage"))
                error.status_code = ctx.get("http_status")
                raise error from None
        emit(
            LLMCallEvent(
                run_id=ctx["run_id"],
                invocation_id=ctx["invocation_id"],
                provider=self.name,
                model=model,
                started_at=started_at,
                request_ms=int((time.perf_counter() - started) * 1000),
                ttfc_ms=ctx["ttfc_ms"],
                ttft_ms=ctx.get("ttft_ms"),
                decode_ms=ctx.get("decode_ms"),
                usage=result.metadata.get("usage"),
            )
        )
        return result
