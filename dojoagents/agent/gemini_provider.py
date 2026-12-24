from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from dojoagents.agent.multimodal import openai_content_to_gemini_parts
from dojoagents.agent.native_search import SearchUsage, google_search_result, search_tools
from dojoagents.agent.models import LLMResult, ToolCall
from dojoagents.agent.events import emit_stream_delta
from dojoagents.agent.telemetry import LLMCallEvent, emit
from dojoagents.agent.provider_stream import bound_search_response, iter_sse_payloads, mark_model_chunk, read_stream_error
from dojoagents.agent.provider_state import ProviderConversationState
from dojoagents.agent.providers import ProviderReadTimeout, is_event_stream, log_model_request, model_request_log
from dojoagents.agent.context_length import ContextLengthExceededError, parse_context_length_error
from dojoagents.logging import LOGGER

_GEMINI_API_HOST = "generativelanguage.googleapis.com"
_VERTEX_AI_API_HOST = "aiplatform.googleapis.com"
_DEFAULT_GEMINI_BASE_URL = f"https://{_GEMINI_API_HOST}/v1beta"
_STREAM_ERROR_MAX_BYTES = 16 * 1024
_STREAM_ERROR_TIMEOUT = 1.0


class GeminiHTTPError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"Gemini API request failed (HTTP {status_code})")
        self.status_code = status_code


def _normalize_base_url(base_url: str | None) -> str:
    normalized = (base_url or _DEFAULT_GEMINI_BASE_URL).rstrip("/")
    if normalized.endswith("/openai"):
        normalized = normalized[: -len("/openai")]
    return normalized


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(exclude_none=True)
        return dict(dumped) if isinstance(dumped, dict) else {}
    return {}


def _json_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _replay_part(part: dict[str, Any]) -> dict[str, Any]:
    call = part.get("functionCall")
    if isinstance(call, dict) and isinstance(call.get("args"), str):
        # Older histories can contain the original gateway string.
        return {**part, "functionCall": {**call, "args": _json_payload(call["args"])}}
    return dict(part)


def _tool_response_payload(message: dict[str, Any]) -> dict[str, Any]:
    content = message.get("content")
    if isinstance(content, str):
        parsed = _json_payload(content)
        if parsed:
            return parsed
        return {"content": content}
    if isinstance(content, dict):
        return dict(content)
    return {"content": "" if content is None else str(content)}


def _build_function_declarations(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        schema = dict(tool.get("parameters") or {"type": "object", "properties": {}})
        schema.setdefault("type", "object")
        declarations.append(
            {
                "name": tool.get("name") or "tool",
                "description": tool.get("description") or "",
                "parametersJsonSchema": schema,
            }
        )
    if not declarations:
        return []
    return [{"functionDeclarations": declarations}]


def _assistant_parts_from_message(
    message: dict[str, Any],
    *,
    provider_state: ProviderConversationState | None,
    provider_name: str,
    model: str,
    session_id: str,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        parts.append({"text": content})

    tool_calls = message.get("tool_calls") or []
    if not tool_calls:
        return parts

    native_contents: list[dict[str, Any]] = []
    for tool_call in tool_calls:
        metadata = dict(tool_call.get("metadata") or {})
        if provider_name == "gemini_search":
            metadata = {}
        native_content = metadata.get("native_model_content")
        if not native_content and provider_state is not None:
            tool_call_id = str(tool_call.get("id") or "")
            if tool_call_id:
                native_content = provider_state.metadata_for_tool_call(
                    provider=provider_name,
                    model=model,
                    session_id=session_id,
                    tool_call_id=tool_call_id,
                ).get("native_model_content")
        if isinstance(native_content, dict):
            native_contents.append(native_content)

    if provider_name == "gemini_search" and len(native_contents) != len(tool_calls):
        raise ValueError("Missing Gemini search function history")
    if native_contents:
        first = native_contents[0]
        if all(candidate == first for candidate in native_contents[1:]):
            stored_parts = first.get("parts")
            if isinstance(stored_parts, list):
                if provider_name == "gemini_search":
                    expected = [part["functionCall"]["id"] for part in stored_parts if isinstance(part.get("functionCall"), dict)]
                    if expected != [tc["id"] for tc in tool_calls]:
                        raise ValueError("Incomplete Gemini search history")
                return [_replay_part(part) for part in stored_parts if isinstance(part, dict)]

    if provider_name == "gemini_search":
        raise ValueError("Inconsistent Gemini search history")
    for tool_call in tool_calls:
        function = tool_call.get("function") or {}
        function_call = {
            "name": function.get("name") or "tool",
            "args": _json_payload(function.get("arguments")),
        }
        metadata = dict(tool_call.get("metadata") or {})
        raw_function_call = metadata.get("raw_function_call")
        if isinstance(raw_function_call, dict):
            function_call.update(raw_function_call)
        elif metadata.get("thought_signature"):
            function_call["thoughtSignature"] = metadata["thought_signature"]
        elif metadata.get("thoughtSignature"):
            function_call["thoughtSignature"] = metadata["thoughtSignature"]
        parts.append(_replay_part({"functionCall": function_call}))
    return parts


def _messages_to_gemini_request(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]],
    model: str,
    session_id: str,
    provider_state: ProviderConversationState | None,
    provider_name: str,
) -> dict[str, Any]:
    system_blocks: list[str] = []
    contents: list[dict[str, Any]] = []
    native_call_ids: set[str] = set()
    assistant_index = 0

    for message in messages:
        role = str(message.get("role") or "")
        if role == "system":
            content = message.get("content")
            if isinstance(content, str) and content:
                system_blocks.append(content)
            continue

        if role == "user":
            parts = openai_content_to_gemini_parts(message.get("content"))
            if parts:
                contents.append({"role": "user", "parts": parts})
            continue

        if role == "assistant":
            parts = _assistant_parts_from_message(
                message,
                provider_state=provider_state,
                provider_name=provider_name,
                model=model,
                session_id=session_id,
            )
            if provider_name == "gemini_search" and provider_state and not message.get("tool_calls"):
                parts = provider_state.hosted_parts(provider_name, model, session_id, assistant_index, message.get("content")) or parts
            assistant_index += 1
            if parts:
                contents.append({"role": "model", "parts": parts})
                native_call_ids = {call["id"] for part in parts if isinstance(call := part.get("functionCall"), dict) and call.get("id")}
            continue

        if role == "tool":
            tool_name = str(message.get("name") or "tool")
            response = {"name": tool_name, "response": _tool_response_payload(message)}
            if message.get("tool_call_id") in native_call_ids:
                response["id"] = message["tool_call_id"]
            part = {"functionResponse": response}
            if contents and "functionResponse" in contents[-1]["parts"][-1]:
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})

    body: dict[str, Any] = {"contents": contents}
    if system_blocks:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_blocks)}]}
    gemini_tools = _build_function_declarations(tools)
    if gemini_tools:
        body["tools"] = gemini_tools
        body["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
    return body


def _extract_usage(payload: dict[str, Any]) -> dict[str, int] | None:
    usage = payload.get("usageMetadata")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("promptTokenCount")
    completion = usage.get("candidatesTokenCount")
    total = usage.get("totalTokenCount")
    if not isinstance(prompt, int) and not isinstance(completion, int):
        return None
    prompt_i = int(prompt or 0)
    completion_i = int(completion or 0)
    result = {
        "prompt_tokens": prompt_i,
        "completion_tokens": completion_i,
        "total_tokens": int(total if isinstance(total, int) else prompt_i + completion_i),
    }
    cached = usage.get("cachedContentTokenCount")
    if isinstance(cached, int):
        result["cache_read_tokens"] = cached
    reasoning = usage.get("thoughtsTokenCount")
    if isinstance(reasoning, int):
        result["reasoning_tokens"] = reasoning
    return result


def _iter_candidate_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = payload.get("candidates")
    candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
    content = candidate.get("content") if isinstance(candidate, dict) else {}
    content_dict = dict(content) if isinstance(content, dict) else {}
    parts = content_dict.get("parts")
    return [dict(part) for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []


def _merge_text_value(existing: Any, new_value: Any, *, allow_snapshots: bool) -> str | None:
    if not isinstance(new_value, str):
        return existing if isinstance(existing, str) else None
    if not isinstance(existing, str) or not existing:
        return new_value
    if allow_snapshots:
        if new_value.startswith(existing):
            return new_value
        if existing.startswith(new_value):
            return existing
    return existing + new_value


def _merge_args_value(existing: Any, new_value: Any, *, allow_snapshots: bool, named_call: bool) -> Any:
    if isinstance(existing, dict) and isinstance(new_value, dict):
        if allow_snapshots:
            return new_value
        merged = dict(existing)
        merged.update(new_value)
        return merged
    if isinstance(new_value, str):
        if allow_snapshots and isinstance(existing, str) and new_value.lstrip().startswith("{"):
            with suppress(json.JSONDecodeError):
                if isinstance(json.loads(existing), dict) and isinstance(json.loads(new_value), dict):
                    return new_value
        # An args-only frame continues the open JSON, even if its nested value
        # parses on its own or shares a prefix with its parent.
        return _merge_text_value(existing, new_value, allow_snapshots=allow_snapshots and named_call)
    return new_value


def _thought_signature(part: dict[str, Any]) -> Any:
    return part.get("thoughtSignature") or part.get("thought_signature")


def _present_fields(message: dict[str, Any]) -> dict[str, Any]:
    # ProtoJSON null leaves a message field unset. The contents of args are ordinary JSON.
    return {key: value for key, value in message.items() if value is not None}


def _stream_part(part: Any) -> dict[str, Any]:
    if not isinstance(part, dict):
        return {}
    fields = _present_fields(part)
    function_call = fields.get("functionCall")
    if isinstance(function_call, dict):
        call_fields = _present_fields(function_call)
        if call_fields:
            fields["functionCall"] = call_fields
        else:
            fields.pop("functionCall")
    return fields


def _merge_stream_payload(
    aggregate: dict[str, Any], payload: dict[str, Any], active_parts: dict[tuple[int, int], dict[str, Any]], *, allow_snapshots: bool
) -> list[tuple[bool, str]]:
    """Merge native parts and return (is_thought, new_text) in delivery order."""
    deltas: list[tuple[bool, str]] = []
    payload_candidates = payload.get("candidates")
    if isinstance(payload_candidates, list) and payload_candidates:
        merged_candidates = aggregate.setdefault("candidates", [])
        if not isinstance(merged_candidates, list):
            merged_candidates = []
            aggregate["candidates"] = merged_candidates
        for idx, candidate in enumerate(payload_candidates):
            if not isinstance(candidate, dict):
                continue
            while len(merged_candidates) <= idx:
                merged_candidates.append({})
            target_candidate = merged_candidates[idx]
            if not isinstance(target_candidate, dict):
                target_candidate = {}
                merged_candidates[idx] = target_candidate
            for key, value in _present_fields(candidate).items():
                if key == "groundingMetadata" and isinstance(value, dict):
                    grounding = target_candidate.setdefault(key, {})
                    for field, data in _present_fields(value).items():
                        if isinstance(data, list) and isinstance(grounding.get(field), list):
                            previous = grounding[field]
                            if data[: len(previous)] == previous:
                                grounding[field] = data
                            elif previous[: len(data)] != data:
                                previous.extend(data)
                        else:
                            grounding[field] = data
                    continue
                if key != "content":
                    target_candidate[key] = value
                    continue
                if not isinstance(value, dict):
                    target_candidate[key] = value
                    continue
                target_content = target_candidate.setdefault("content", {})
                if not isinstance(target_content, dict):
                    target_content = {}
                    target_candidate["content"] = target_content
                for content_key, content_value in _present_fields(value).items():
                    if content_key != "parts":
                        target_content[content_key] = content_value
                        continue
                    if not isinstance(content_value, list):
                        target_content[content_key] = content_value
                        continue
                    target_parts = target_content.setdefault("parts", [])
                    if not isinstance(target_parts, list):
                        target_parts = []
                        target_content["parts"] = target_parts
                    incoming_parts = [_stream_part(part) for part in content_value]
                    snapshot_parts = None
                    if allow_snapshots and any("functionCall" in part for part in incoming_parts):
                        # Tool-only snapshots omit earlier text and reasoning parts.
                        snapshot_parts = [part for part in target_parts if "functionCall" in part] if all("functionCall" in part for part in incoming_parts) else list(target_parts)
                    for part_idx, part in enumerate(incoming_parts):
                        if not part:
                            continue
                        slot = (idx, part_idx)
                        target_part = active_parts.get(slot)
                        if snapshot_parts is not None:
                            target_part = snapshot_parts[part_idx] if part_idx < len(snapshot_parts) else None
                        hosted = next((key for key in ("toolCall", "toolResponse") if key in part), None)
                        if hosted:
                            native_id = part[hosted].get("id")
                            target_part = next((p for p in target_parts if native_id and p.get(hosted, {}).get("id") == native_id), None)
                        elif target_part and ("toolCall" in target_part or "toolResponse" in target_part):
                            target_part = None
                        incoming_call = part.get("functionCall")
                        if isinstance(incoming_call, dict):
                            # Chunk-local part positions can be reused for successive parallel calls.
                            call_id = incoming_call.get("id")
                            if call_id:
                                previous_call = (target_part or {}).get("functionCall")
                                identified_part = next(
                                    (p for p in target_parts if isinstance(fc := p.get("functionCall"), dict) and fc.get("id") == call_id),
                                    None,
                                )
                                if identified_part is not None:
                                    target_part = identified_part
                                elif not allow_snapshots or not isinstance(previous_call, dict) or previous_call.get("id"):
                                    target_part = None
                            elif not allow_snapshots and incoming_call.get("name") and target_part is not None and "functionCall" in target_part:
                                target_part = None
                        text = part.get("text")
                        is_thought = bool(part.get("thought"))
                        previous_text = target_part.get("text") if target_part is not None else None
                        if not allow_snapshots and not isinstance(incoming_call, dict) and _thought_signature(part):
                            # A signature belongs to its original part, including an empty text part.
                            target_part = None
                        elif isinstance(text, str) and not allow_snapshots:
                            # Append in wire order without extending a signed part.
                            if not target_parts or target_part is not target_parts[-1] or (target_part and _thought_signature(target_part)):
                                target_part = None
                        elif isinstance(text, str) and isinstance(previous_text, str) and not (text.startswith(previous_text) or previous_text.startswith(text)):
                            # A new fragment follows any intervening parts. A cumulative update stays in its slot.
                            last_channel_part = next(
                                (item for item in reversed(target_parts) if isinstance(item.get("text"), str) and bool(item.get("thought")) == is_thought),
                                None,
                            )
                            if last_channel_part is not target_part:
                                target_part = None
                        # A chunk-local position can switch from thinking to text (or to a tool).
                        # Start a native part so flags and signatures stay with their original content.
                        if (
                            target_part is None
                            or (isinstance(text, str) and ("functionCall" in target_part or is_thought != bool(target_part.get("thought"))))
                            or ("functionCall" in part and "text" in target_part)
                        ):
                            target_part = {}
                            target_parts.append(target_part)
                        active_parts[slot] = target_part
                        for part_key, part_value in part.items():
                            if part_key == "text":
                                previous = target_part.get("text", "")
                                merged_text = _merge_text_value(previous, part_value, allow_snapshots=allow_snapshots)
                                if merged_text is not None:
                                    target_part["text"] = merged_text
                                    if idx == 0 and len(merged_text) > len(previous):
                                        deltas.append((is_thought, merged_text[len(previous) :]))
                                continue
                            if part_key == "functionCall" and isinstance(part_value, dict):
                                target_fc = target_part.setdefault("functionCall", {})
                                if not isinstance(target_fc, dict):
                                    target_fc = {}
                                    target_part["functionCall"] = target_fc
                                for fc_key, fc_value in part_value.items():
                                    if fc_key == "args":
                                        target_fc["args"] = _merge_args_value(
                                            target_fc.get("args"),
                                            fc_value,
                                            allow_snapshots=allow_snapshots,
                                            named_call=bool(part_value.get("name")),
                                        )
                                    else:
                                        target_fc[fc_key] = fc_value
                                continue
                            target_part[part_key] = part_value

    for top_key, top_value in _present_fields(payload).items():
        if top_key == "candidates":
            continue
        aggregate[top_key] = top_value
    return deltas


async def _emit_stream_deltas(
    deltas: list[tuple[bool, str]],
    *,
    stream_callback: Callable[[str], None] | None,
    event_sink: Any,
    reasoning_started: bool,
) -> bool:
    for is_reasoning, delta in deltas:
        if event_sink is not None:
            await event_sink.wait_for_capacity()
        if is_reasoning:
            if event_sink is None:
                continue
            if not reasoning_started:
                event_sink.thinking_start()
                reasoning_started = True
            event_sink.thinking_delta(delta)
            continue
        if stream_callback is not None:
            await emit_stream_delta(stream_callback, delta)
    return reasoning_started


def _parse_response_payload(
    payload: dict[str, Any],
    *,
    provider_state: ProviderConversationState | None,
    session_id: str,
    model: str,
    provider_name: str = "gemini",
    search_enabled: bool = False,
    declared_names: set[str] | None = None,
    assistant_index: int = 0,
) -> LLMResult:
    candidates = payload.get("candidates")
    candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
    content = candidate.get("content") if isinstance(candidate, dict) else {}
    content_dict = dict(content) if isinstance(content, dict) else {}
    parts = content_dict.get("parts")
    parts_list = list(parts) if isinstance(parts, list) else []
    if isinstance(parts, list):
        content_dict["parts"] = parts_list

    text_parts: list[tuple[bool, str]] = []
    tool_calls: list[ToolCall] = []

    for idx, part in enumerate(parts_list):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            is_thought = bool(part.get("thought"))
            text_parts.append((is_thought, part["text"]))
            if is_thought:
                continue
        function_call = part.get("functionCall")
        if not isinstance(function_call, dict):
            continue
        if function_call.get("willContinue") is True:
            raise ValueError("Gemini returned an incomplete tool call")
        tool_call_id = str(function_call.get("id") or f"gemini-call-{idx + 1}")
        if provider_name == "gemini_search":
            if candidate.get("finishReason") != "STOP" or function_call.get("name") not in (declared_names or set()):
                raise ValueError("Invalid Gemini search function")
            if not isinstance(function_call.get("id"), str) or not function_call["id"] or any(tc.id == tool_call_id for tc in tool_calls):
                raise ValueError("Missing or duplicate Gemini call id")
        arguments = function_call.get("args")
        if isinstance(arguments, dict):
            args_dict = dict(arguments)
        elif isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                raise ValueError("Gemini returned invalid tool arguments") from None
            if not isinstance(parsed, dict):
                raise ValueError("Gemini returned invalid tool arguments")
            args_dict = parsed
            function_call = {**function_call, "args": args_dict}
            parts_list[idx] = {**part, "functionCall": function_call}
        elif arguments is None and "partialArgs" not in function_call:
            args_dict = {}
        else:
            raise ValueError("Gemini returned invalid tool arguments")
        metadata = {
            "provider": provider_name,
            "native_state_key": tool_call_id,
            "native_model_content": dict(content_dict),
            "raw_function_call": dict(function_call),
        }
        if provider_name == "gemini_search":
            metadata = {"provider": provider_name, "native_state_key": tool_call_id}
        thought_signature = _thought_signature(function_call) if provider_name != "gemini_search" else None
        if thought_signature is not None:
            metadata["thought_signature"] = thought_signature
        call = ToolCall(
            id=tool_call_id,
            name=str(function_call.get("name") or "tool"),
            arguments=args_dict,
            metadata=metadata,
        )
        tool_calls.append(call)
    if provider_state is not None:
        for call in tool_calls:
            provider_state.record_tool_call(
                provider=provider_name,
                model=model,
                session_id=session_id,
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                native_model_content=content_dict,
            )

    result_text = "".join(text for thought, text in text_parts if not thought)

    result_metadata: dict[str, Any] = {
        "provider": provider_name,
        "reasoning_content": "".join(text for thought, text in text_parts if thought),
    }
    if search_enabled:
        result_metadata["native_search"] = google_search_result(candidate, parts_list)
        if provider_state and not tool_calls and any("toolCall" in part or "toolResponse" in part for part in parts_list):
            provider_state.remember_hosted_turn(provider_name, model, session_id, assistant_index, result_text, parts_list)
    usage = _extract_usage(payload)
    if usage is not None:
        result_metadata["usage"] = usage
    else:
        result_metadata["usage_available"] = False
    return LLMResult(content=result_text, tool_calls=tool_calls, metadata=result_metadata)


class GeminiNativeProvider:
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_key_env: str | None = None,
        base_url: str | None = None,
        extra_headers: dict[str, str] | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> None:
        self.api_key = api_key or (os.getenv(api_key_env) if api_key_env else None)
        self.base_url = _normalize_base_url(base_url)
        self.extra_headers = dict(extra_headers or {})
        stream_format = (options or {}).get("stream_format")
        if stream_format not in (None, "delta", "snapshot"):
            raise ValueError("Gemini options.stream_format must be delta or snapshot")
        host = (urlsplit(self.base_url).hostname or "").rstrip(".")
        google_endpoint = host in {_GEMINI_API_HOST, _VERTEX_AI_API_HOST} or host.endswith(f"-{_VERTEX_AI_API_HOST}")
        self._stream_format = "delta" if google_endpoint else stream_format

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        model: str,
        stream: bool = False,
        metadata: dict | None = None,
        stream_callback: Callable[[str], None] | None = None,
    ) -> LLMResult:
        search_enabled = False
        if self.name == "gemini_search":
            if not self.api_key:
                raise ValueError("Gemini search requires an API key")
            search_enabled, tools = search_tools(tools, metadata)
            if not model.startswith("gemini-") or not all(c.isalnum() or c in "-._" for c in model):
                raise ValueError("Invalid Gemini search model")
            if search_enabled and tools and not model.startswith(("gemini-3.", "gemini-3-", "gemini-4.", "gemini-4-", "gemini-helium")):
                raise ValueError("Unsupported Gemini mixed tools model")
        if not self.api_key:
            return LLMResult(
                content=("Gemini provider is configured without an API key. " "Set the configured api_key_env before making live calls."),
                metadata={"provider": self.name, "live": False},
            )

        invocation_state = metadata if metadata is not None else {}
        if self.name == "gemini_search" and "_dojo_provider_state" not in invocation_state:
            invocation_state["_dojo_provider_state"] = ProviderConversationState()
        session_id = str(invocation_state.get("session_id") or "")
        provider_state = invocation_state.get("_dojo_provider_state")
        if not isinstance(provider_state, ProviderConversationState):
            provider_state = None
        body = _messages_to_gemini_request(
            messages,
            tools=tools,
            model=model,
            session_id=session_id,
            provider_state=provider_state,
            provider_name=self.name,
        )
        if search_enabled:
            declarations = body.setdefault("tools", [])
            if declarations:
                body["toolConfig"] = {"includeServerSideToolInvocations": True, "functionCallingConfig": {"mode": "VALIDATED"}}
            declarations.append({"googleSearch": {}})
        parse_options = {
            "provider_name": self.name,
            "search_enabled": search_enabled,
            "declared_names": {t["name"] for t in tools} if search_enabled else None,
            "assistant_index": sum(m.get("role") == "assistant" for m in messages) if search_enabled else 0,
        }
        event_sink = invocation_state.get("_dojo_event_sink")
        use_stream = stream and self._stream_format is not None

        started_at = time.time()
        with model_request_log(self.name, model, metadata, requested=stream, effective=use_stream, tool_count=len(tools) + int(search_enabled), max_attempts=1) as (
            context,
            started,
        ):
            search = SearchUsage(context, search_enabled) if self.name == "gemini_search" else None
            stream_error = ""
            try:
                headers = httpx.Headers(self.extra_headers)
                headers["x-goog-api-key"] = self.api_key
                client_options = {}
                if self.name == "gemini_search":
                    client_options = {"event_hooks": {"response": [bound_search_response]}, "trust_env": False}
                if use_stream or client_options:
                    headers.setdefault("accept-encoding", "identity")
                async with httpx.AsyncClient(timeout=120.0, headers=headers, **client_options) as client:
                    context["attempt"] = 1
                    log_model_request("llm_request_attempt", context)
                    if use_stream:
                        stream_url = f"{self.base_url}/models/{model}:streamGenerateContent"
                        allow_snapshots = self._stream_format == "snapshot"
                        aggregate_payload: dict[str, Any] = {}
                        active_parts: dict[tuple[int, int], dict[str, Any]] = {}
                        emitted_chars = {False: 0, True: 0}
                        buffered_channels: set[bool] = set()
                        text_chars = reasoning_chars = 0
                        reasoning_started = False
                        chunk_count = 0
                        text_delta_count = 0
                        reasoning_delta_count = 0
                        function_call_chunks = 0
                        stream_done = False
                        async with client.stream("POST", stream_url, params={"alt": "sse"}, json=body) as response:
                            context["http_status"] = response.status_code
                            if response.status_code >= 400:
                                stream_error = await read_stream_error(response, _STREAM_ERROR_MAX_BYTES, _STREAM_ERROR_TIMEOUT)
                            response.raise_for_status()
                            if not is_event_stream(response):
                                raise ValueError("stream_invalid_content_type")
                            log_model_request("llm_request_response", context)
                            async for payload in iter_sse_payloads(response):
                                context["stream_opened"] = True
                                if payload is None:
                                    stream_done = True
                                    break
                                if usage := _extract_usage(payload):
                                    context["_received_usage"] = usage
                                if "error" in payload:
                                    raise RuntimeError("Gemini returned an error in the stream")
                                chunk_count += 1
                                parts = _iter_candidate_parts(payload)
                                deltas = _merge_stream_payload(aggregate_payload, payload, active_parts, allow_snapshots=allow_snapshots)
                                new_text = sum(len(text) for thought, text in deltas if not thought)
                                new_reasoning = sum(len(text) for thought, text in deltas if thought)
                                if search:
                                    search.gemini_parts(parts)
                                if new_text or new_reasoning or any(part.get("functionCall") for part in parts):
                                    mark_model_chunk(context, started, content=bool(new_text))
                                chunk_function_calls = sum(1 for part in parts if isinstance(part.get("functionCall"), dict))
                                if chunk_function_calls:
                                    function_call_chunks += 1
                                if allow_snapshots and len(buffered_channels) < 2:
                                    channels = [bool(part.get("thought")) for (candidate, _), part in active_parts.items() if candidate == 0 and "functionCall" not in part]
                                    # ponytail: Buffer each channel's multipart tail until EOF. Earlier-part updates would need replacement events.
                                    buffered_channels.update(channel for channel in (False, True) if channels.count(channel) > 1)
                                if True in buffered_channels and new_reasoning and event_sink is not None and not reasoning_started:
                                    # Open the reasoning block before emitting the answer, even if its text is buffered.
                                    await event_sink.wait_for_capacity()
                                    event_sink.thinking_start()
                                    reasoning_started = True
                                live_deltas = [(thought, text) for thought, text in deltas if thought not in buffered_channels]
                                reasoning_started = await _emit_stream_deltas(
                                    live_deltas,
                                    stream_callback=stream_callback,
                                    event_sink=event_sink,
                                    reasoning_started=reasoning_started,
                                )
                                for thought, text in live_deltas:
                                    emitted_chars[thought] += len(text)
                                text_chars += new_text
                                reasoning_chars += new_reasoning
                                if new_text:
                                    text_delta_count += 1
                                if new_reasoning:
                                    reasoning_delta_count += 1
                                if chunk_count <= 3 or new_text or new_reasoning:
                                    LOGGER.debug(
                                        "Gemini streaming chunk: model=%s session_id=%s chunk=%d text_chars=%d reasoning_chars=%d function_calls=%d has_candidates=%s",
                                        model,
                                        session_id,
                                        chunk_count,
                                        text_chars,
                                        reasoning_chars,
                                        chunk_function_calls,
                                        bool(payload.get("candidates")),
                                    )
                        if not chunk_count:
                            raise RuntimeError("Gemini returned an empty streaming response")
                        candidate = next(iter(aggregate_payload.get("candidates") or []), {})
                        finish = candidate.get("finishReason")
                        if finish in {"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"}:
                            raise RuntimeError("Gemini returned an invalid tool call")
                        if function_call_chunks and finish != "STOP":
                            raise RuntimeError("Gemini tool call stream ended without a complete response")
                        if finish in (None, "", "FINISH_REASON_UNSPECIFIED") and not (stream_done and candidate):
                            prompt_feedback = aggregate_payload.get("promptFeedback")
                            block_reason = prompt_feedback.get("blockReason") if isinstance(prompt_feedback, dict) else None
                            if candidate or block_reason in (None, "", "BLOCK_REASON_UNSPECIFIED"):
                                raise RuntimeError("Gemini stream ended without a complete response")
                        if buffered_channels:
                            remaining = []
                            for part in _iter_candidate_parts(aggregate_payload):
                                text = part.get("text")
                                thought = bool(part.get("thought"))
                                if thought in buffered_channels and isinstance(text, str):
                                    sent = emitted_chars[thought]
                                    emitted_chars[thought] = max(0, sent - len(text))
                                    if sent < len(text):
                                        remaining.append((thought, text[sent:]))
                            reasoning_started = await _emit_stream_deltas(
                                remaining,
                                stream_callback=stream_callback,
                                event_sink=event_sink,
                                reasoning_started=reasoning_started,
                            )
                        result = _parse_response_payload(
                            aggregate_payload,
                            provider_state=provider_state,
                            session_id=session_id,
                            model=model,
                            **parse_options,
                        )
                        if reasoning_started:
                            if event_sink is not None:
                                await event_sink.wait_for_capacity()
                                event_sink.thinking_end()
                            result.metadata["reasoning_streamed"] = True
                        LOGGER.info(
                            "GeminiNativeProvider streaming response complete: model=%s session_id=%s chunks=%d text_delta_chunks=%d reasoning_delta_chunks=%d final_content_len=%d tool_calls=%d reasoning_len=%d",  # noqa
                            model,
                            session_id,
                            chunk_count,
                            text_delta_count,
                            reasoning_delta_count,
                            len(result.content or ""),
                            len(result.tool_calls),
                            len(str(result.metadata.get("reasoning_content") or "")),
                        )
                        if function_call_chunks:
                            LOGGER.info(
                                "GeminiNativeProvider observed function calls in streaming response: model=%s session_id=%s chunks_with_function_calls=%d aggregated_tool_calls=%d",
                                model,
                                session_id,
                                function_call_chunks,
                                len(result.tool_calls),
                            )
                    else:
                        url = f"{self.base_url}/models/{model}:generateContent"
                        response = await client.post(url, json=body)
                        context["http_status"] = response.status_code
                        response.raise_for_status()
                        log_model_request("llm_request_response", context)
            except httpx.ReadTimeout:
                error = ProviderReadTimeout(self.name, "Gemini 响应超时")
                LOGGER.warning("%s: model=%s session_id=%s", error, model, session_id)
                raise error from None
            except httpx.HTTPStatusError as exc:
                # Provider bodies and HTTP exceptions can echo credentials. Only retain safe fields.
                with suppress(httpx.ResponseNotRead, ValueError):
                    max_context, requested = parse_context_length_error(stream_error if use_stream else exc.response.text)
                    if max_context is not None or requested is not None:
                        raise ContextLengthExceededError("Gemini API context length exceeded", max_context=max_context, requested_tokens=requested) from None
                error = GeminiHTTPError(exc.response.status_code)
                LOGGER.warning("%s", error)
                raise error from None
            except Exception as exc:
                if self.api_key in str(exc):
                    LOGGER.warning("Gemini API request failed (%s)", type(exc).__name__)
                    raise RuntimeError("Gemini API request failed") from None
                LOGGER.exception("Error calling Gemini API")
                raise

            if not use_stream:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise RuntimeError("Gemini returned a non-object response")
                context["_received_usage"] = _extract_usage(payload)
                if search:
                    search.gemini_parts(_iter_candidate_parts(payload))
                result = _parse_response_payload(
                    payload,
                    provider_state=provider_state,
                    session_id=session_id,
                    model=model,
                    **parse_options,
                )
                LOGGER.info(
                    "GeminiNativeProvider non-stream response complete: model=%s session_id=%s content_len=%d tool_calls=%d reasoning_len=%d usage_available=%s",
                    model,
                    session_id,
                    len(result.content or ""),
                    len(result.tool_calls),
                    len(str(result.metadata.get("reasoning_content") or "")),
                    "usage" in result.metadata,
                )

            if search:
                search.finish(result.metadata)

        emit(
            LLMCallEvent(
                run_id=context["run_id"],
                invocation_id=context["invocation_id"],
                provider=self.name,
                model=model,
                started_at=started_at,
                request_ms=int((time.perf_counter() - started) * 1000),
                ttfc_ms=context["ttfc_ms"],
                ttft_ms=context.get("ttft_ms"),
                decode_ms=context.get("decode_ms"),
                native_search=context.get("native_search"),
                usage=result.metadata.get("usage"),
            )
        )
        return result


class GeminiSearchProvider(GeminiNativeProvider):
    """Use one private metadata dict per conversation to replay signed native parts."""

    name = "gemini_search"

    def __init__(self, **kwargs):
        if (kwargs.get("base_url") or _DEFAULT_GEMINI_BASE_URL).rstrip("/") != _DEFAULT_GEMINI_BASE_URL or kwargs.get("extra_headers"):
            raise ValueError("Gemini search requires the official endpoint and no custom headers")
        super().__init__(**kwargs)
