"""Bedrock Runtime Responses with AWS-hosted web search."""

import json
import re
import time

import httpx

from dojoagents.agent.bedrock_responses import ResponseStream, input_items, parse_response, response_usage
from dojoagents.agent.context_length import ContextLengthExceededError, parse_context_length_error
from dojoagents.agent.events import emit_stream_delta
from dojoagents.agent.provider_stream import bound_search_response, iter_sse_payloads, mark_model_chunk, read_stream_error
from dojoagents.agent.provider_state import ProviderConversationState
from dojoagents.agent.native_search import SearchUsage, search_tools
from dojoagents.agent.providers import ProviderReadTimeout, is_event_stream, model_request_log, log_model_request
from dojoagents.agent.telemetry import LLMCallEvent, emit
from dojoagents.config.bedrock import search_location, validate_bedrock_key, validate_search_profile


class BedrockSearchProvider:
    """Keep metadata local to a conversation to replay the original Responses items."""

    name = "bedrock_search"

    def __init__(self, config):
        self.config = config
        self.region, self.base_url = search_location(config)
        self.external = config.options.get("external_web_access", False)
        if type(self.external) is not bool or config.extra_headers or config.max_retries:
            raise ValueError("Invalid Bedrock search configuration")

    @staticmethod
    def prepare_strands_messages(history, system_prompt):
        from dojoagents.agent.loop import strands_to_dojo_messages
        from dojoagents.agent.multimodal import strands_image_block_to_openai_part

        messages = strands_to_dojo_messages([], system_prompt)
        for msg in history:
            blocks = msg.get("content", [])
            if not any("image" in b for b in blocks):
                messages.extend(strands_to_dojo_messages([msg], None))
                continue
            if msg["role"] != "user" or any("text" not in b and "image" not in b for b in blocks):
                raise ValueError("Images require a user message containing only text and images")
            parts = []
            for block in blocks:
                if "image" in block:
                    image = strands_image_block_to_openai_part(block)
                    if not image:
                        raise ValueError("Invalid Bedrock image")
                    parts.append(image)
                else:
                    parts.append({"type": "text", "text": block["text"]})
            messages.append({"role": "user", "content": parts})
        results = (b["toolResult"] for msg in history for b in msg.get("content", []) if "toolResult" in b)
        for message in messages:
            if message["role"] == "tool":
                result = next(results)
                blocks = result.get("content", [])
                if result.get("status") == "error" or any("text" not in b for b in blocks):
                    message["content"] = json.dumps({"status": result.get("status", "success"), "content": blocks}, ensure_ascii=False)
        return messages

    async def chat(self, messages, tools, *, model, stream=False, metadata=None, stream_callback=None):
        cfg = self.config
        validate_search_profile(model)
        if model != cfg.model:
            raise ValueError("Bedrock search requires the selected model")
        key = cfg.model_keys.get(model) or cfg.api_key
        validate_bedrock_key(key)
        metadata = metadata if metadata is not None else {}
        if "_dojo_provider_state" not in metadata:
            metadata["_dojo_provider_state"] = ProviderConversationState()
        state = metadata["_dojo_provider_state"]
        session_id = metadata.get("session_id", "")
        enabled, functions = search_tools(tools, metadata)
        specs = [{"type": "web_search", "external_web_access": self.external}] if enabled else []
        specs.extend(
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                "strict": False,
            }
            for t in functions
        )
        body = {"model": model, "stream": stream, "store": False, "input": input_items(messages, state, model, session_id)}
        if specs:
            body["tools"] = specs
        headers = {"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"}
        start = time.time()
        with model_request_log(self.name, model, metadata, requested=stream, effective=stream, tool_count=len(specs), max_attempts=1) as (
            ctx,
            started,
        ):
            search = SearchUsage(ctx, enabled, external=self.external)
            ctx.update(region=self.region, attempt=1, operation="Responses")
            log_model_request("llm_request_attempt", ctx)
            try:
                async with httpx.AsyncClient(
                    headers=headers,
                    timeout=httpx.Timeout(120, connect=cfg.connect_timeout or 5),
                    trust_env=False,
                    event_hooks={"response": [bound_search_response]},
                ) as client:
                    async with client.stream("POST", self.base_url + "/openai/v1/responses", json=body) as response:
                        ctx["http_status"] = response.status_code
                        request_id = response.headers.get("x-amzn-requestid", "")
                        if re.fullmatch(r"[a-zA-Z0-9-]{1,128}", request_id) and key not in request_id:
                            ctx["aws_request_id"] = request_id
                        if not response.is_success:
                            limit, requested = parse_context_length_error(await read_stream_error(response))
                            if response.status_code == 400 and (limit or requested):
                                raise ContextLengthExceededError("Bedrock context exceeded", max_context=limit, requested_tokens=requested)
                            raise RuntimeError(f"Bedrock Responses HTTP {response.status_code}")
                        log_model_request("llm_request_response", ctx)
                        if stream:
                            if not is_event_stream(response):
                                raise ValueError("Expected Bedrock event stream")
                            ctx["stream_opened"] = True
                            collector = ResponseStream()
                            async for event in iter_sse_payloads(response):
                                if event is None:
                                    break
                                kind = event.get("type", "")
                                if event.get("response"):
                                    if usage := response_usage(event["response"]):
                                        ctx["_received_usage"] = usage
                                    search.bedrock_items(event["response"].get("output") or [])
                                if kind.startswith("response.web_search_call."):
                                    search.observe(event.get("item_id"))
                                if kind in ("response.output_item.added", "response.output_item.done"):
                                    search.bedrock_items([event.get("item")])
                                if event.get("delta") and kind in (
                                    "response.output_text.delta",
                                    "response.reasoning_summary_text.delta",
                                    "response.reasoning_text.delta",
                                    "response.function_call_arguments.delta",
                                    "response.refusal.delta",
                                ):
                                    mark_model_chunk(ctx, started, content=kind == "response.output_text.delta")
                                delta = collector.feed(event)
                                if delta and stream_callback:
                                    await emit_stream_delta(stream_callback, delta)
                                if collector.completed:
                                    break
                            if not collector.completed:
                                raise ValueError("Incomplete Bedrock stream")
                            payload = collector.completed
                        else:
                            await response.aread()
                            payload = response.json()
                            ctx["_received_usage"] = response_usage(payload)
                            search.bedrock_items(payload.get("output") or [])
                result = parse_response(payload, {t["name"] for t in functions}, enabled, state, model, session_id, collector.text if stream else "")
                search.finish(result.metadata)
                if stream and not collector.text and result.content and stream_callback:
                    await emit_stream_delta(stream_callback, result.content)
            except httpx.ReadTimeout:
                raise ProviderReadTimeout(self.name, "Bedrock response timed out") from None
            except httpx.HTTPError:
                raise RuntimeError("Bedrock transport failed") from None
        emit(
            LLMCallEvent(
                run_id=ctx["run_id"],
                invocation_id=ctx["invocation_id"],
                provider=self.name,
                model=model,
                started_at=start,
                request_ms=int((time.perf_counter() - started) * 1000),
                ttfc_ms=ctx["ttfc_ms"],
                ttft_ms=ctx.get("ttft_ms"),
                decode_ms=ctx.get("decode_ms"),
                native_search=ctx.get("native_search"),
                usage=result.metadata.get("usage"),
            )
        )
        return result
