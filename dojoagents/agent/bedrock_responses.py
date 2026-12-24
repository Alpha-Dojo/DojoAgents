"""Stateless Bedrock Responses wire format and SSE reduction."""

import json
from dojoagents.agent.models import LLMResult, ToolCall
from dojoagents.agent.native_search import citation
from dojoagents.agent.multimodal import parse_data_image_url


def _user_parts(parts):
    content = []
    for part in parts:
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            content.append({"type": "input_text", "text": part["text"]})
        elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
            url = part["image_url"].get("url")
            if not isinstance(url, str) or not parse_data_image_url(url):
                raise ValueError("Bedrock Responses expects an inline image")
            content.append({"type": "input_image", "image_url": url})
        else:
            raise ValueError("Unsupported Bedrock Responses user content")
    return content


def input_items(messages, state, model, session_id):
    items = []
    pending = set()
    for message in messages:
        role = message["role"]
        content = message.get("content") or ""
        if role == "tool":
            cid = message["tool_call_id"]
            if cid not in pending:
                raise ValueError("Unmatched tool result")
            pending.remove(cid)
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": cid,
                    "output": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                }
            )
            continue
        if role == "user" and isinstance(content, list) and not pending:
            items.append({"role": "user", "content": _user_parts(content)})
            continue
        if pending or role not in ("assistant", "user", "system") or not isinstance(content, str):
            raise ValueError("Expected complete text history")
        calls = message.get("tool_calls") or []
        pending = {tc["id"] for tc in calls}
        if len(pending) != len(calls):
            raise ValueError("Duplicate call id")
        if calls and state:
            saved = state.get_tool_call(provider="bedrock_search", model=model, session_id=session_id, tool_call_id=calls[0]["id"])
            if saved:
                native = saved.native_model_content["output"]
                if {i["call_id"] for i in native if i["type"] == "function_call"} != pending:
                    raise ValueError("Incomplete parallel calls")
                items.extend(native)
                continue
        if content:
            items.append({"role": role, "content": content})
        for tc in calls:
            fn = tc["function"]
            args = fn["arguments"]
            items.append({"type": "function_call", "name": fn["name"], "arguments": args if isinstance(args, str) else json.dumps(args), "call_id": tc["id"]})
    if pending:
        raise ValueError("Missing tool result")
    return items


def response_usage(payload):
    """Extract billable tokens before validating the output or executing tools."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
    if type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0:
        return None
    result = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": usage.get("total_tokens", prompt + completion)}
    for source, key, target in (("input_tokens_details", "cached_tokens", "cache_read_tokens"), ("output_tokens_details", "reasoning_tokens", "reasoning_tokens")):
        details = usage.get(source)
        result[target] = details[key] if isinstance(details, dict) and type(details.get(key)) is int and details[key] >= 0 else 0
    if type(result["total_tokens"]) is not int or result["total_tokens"] < 0:
        result["total_tokens"] = prompt + completion
    return result


def parse_response(payload, names, enabled, state, model, session_id, streamed_text=""):
    if payload.get("status") != "completed" or payload.get("error") or payload.get("incomplete_details"):
        raise ValueError("Incomplete Bedrock response")
    text = ""
    links = []
    calls = []
    ids = set()
    observed = False
    for item in payload["output"]:
        kind = item["type"]
        if kind == "web_search_call":
            observed = True
        elif kind == "message":
            for part in item["content"]:
                if part["type"] != "output_text":
                    continue
                value = part["text"]
                for ann in part.get("annotations") or []:
                    if ann.get("type") != "url_citation":
                        continue
                    a, b = ann.get("start_index"), ann.get("end_index")
                    span = None
                    if type(a) is int and type(b) is int and 0 <= a < b <= len(value):
                        span = (len(text) + a, len(text) + b)
                    link = citation(ann.get("url"), ann.get("title"), span)
                    if link and link not in links:
                        links.append(link)
                text += value
        elif kind == "function_call":
            cid, name = item.get("call_id"), item.get("name")
            if not isinstance(cid, str) or not cid or cid in ids or name not in names or item.get("status", "completed") != "completed":
                raise ValueError("Invalid Bedrock function call")
            ids.add(cid)
            args = json.loads(item["arguments"])
            if not isinstance(args, dict):
                raise ValueError("Invalid function arguments")
            calls.append(ToolCall(id=cid, name=name, arguments=args))
    if streamed_text and streamed_text != text:
        raise ValueError("Inconsistent streamed text")
    if not text and not calls:
        raise ValueError("Empty Bedrock response")
    metadata = {"provider": "bedrock_search"}
    if enabled:
        metadata["native_search"] = {"provider": "bedrock_search", "enabled": True, "observed": bool(observed or links), "citations": links}
    usage = response_usage(payload)
    if usage is not None:
        metadata["usage"] = usage
    else:
        metadata["usage_available"] = False
    if state:
        for call in calls:
            state.record_tool_call(
                provider="bedrock_search",
                model=model,
                session_id=session_id,
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                native_model_content={"output": payload["output"]},
            )
    return LLMResult(text, calls, metadata)


class ResponseStream:
    """Only the completed response can authorize tool execution."""

    def __init__(self):
        self.items = {}
        self.functions = {}
        self.annotations = {}
        self.text = ""
        self.completed = None

    def feed(self, event):
        kind = event["type"]
        if kind in ("error", "response.failed", "response.incomplete"):
            raise ValueError("Bedrock stream failed")
        if kind == "response.output_text.delta":
            self.text += event["delta"]
            return event["delta"]
        if kind == "response.output_item.added" and event["item"]["type"] == "function_call":
            self.functions[event["output_index"]] = dict(event["item"])
        if kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
            index = event["output_index"]
            item = self.functions.get(index)
            if item is not None:
                if item.get("id") != event.get("item_id"):
                    raise ValueError("Mismatched Bedrock function id")
                if kind.endswith(".delta"):
                    item["arguments"] = item.get("arguments", "") + event["delta"]
                else:
                    if item.get("arguments") and item["arguments"] != event["arguments"]:
                        raise ValueError("Inconsistent Bedrock function arguments")
                    self.items[index] = {**item, "arguments": event["arguments"], "status": "completed"}
        if kind == "response.output_item.done":
            self.items[event["output_index"]] = event["item"]
        if kind == "response.output_text.annotation.added":
            self.annotations[event["output_index"], event["content_index"], event["annotation_index"]] = event["annotation"]
        if kind == "response.completed":
            self.completed = event["response"]
            output = self.completed.get("output") or [self.items[i] for i in sorted(self.items)]
            self.completed["output"] = output
            for (i, j, k), ann in sorted(self.annotations.items()):
                annotations = output[i]["content"][j].setdefault("annotations", [])
                if k >= len(annotations) and ann not in annotations:
                    annotations.append(ann)
        return None
