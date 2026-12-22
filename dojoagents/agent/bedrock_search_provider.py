"""Bedrock Runtime Responses with AWS-hosted web search."""

import json
import time

import httpx

from dojoagents.agent.bedrock_responses import ResponseStream, input_items, parse_response
from dojoagents.agent.context_length import ContextLengthExceededError, parse_context_length_error
from dojoagents.agent.events import emit_stream_delta
from dojoagents.agent.provider_stream import bound_search_response, iter_sse_payloads, read_stream_error
from dojoagents.agent.provider_state import ProviderConversationState
from dojoagents.agent.native_search import search_tools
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

        messages = strands_to_dojo_messages(history, system_prompt)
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
                        if not response.is_success:
                            limit, requested = parse_context_length_error(await read_stream_error(response))
                            if response.status_code == 400 and (limit or requested):
                                raise ContextLengthExceededError("Bedrock context exceeded", max_context=limit, requested_tokens=requested)
                            raise RuntimeError(f"Bedrock Responses HTTP {response.status_code}")
                        if stream:
                            if not is_event_stream(response):
                                raise ValueError("Expected Bedrock event stream")
                            ctx["stream_opened"] = True
                            collector = ResponseStream()
                            async for event in iter_sse_payloads(response):
                                if event is None:
                                    break
                                delta = collector.feed(event)
                                if delta:
                                    if ctx["ttfc_ms"] is None:
                                        ctx["ttfc_ms"] = int((time.perf_counter() - started) * 1000)
                                    if stream_callback:
                                        await emit_stream_delta(stream_callback, delta)
                                if collector.completed:
                                    break
                            if not collector.completed:
                                raise ValueError("Incomplete Bedrock stream")
                            payload = collector.completed
                        else:
                            await response.aread()
                            payload = response.json()
                result = parse_response(payload, {t["name"] for t in functions}, enabled, state, model, session_id, collector.text if stream else "")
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
                usage=result.metadata.get("usage"),
            )
        )
        return result
