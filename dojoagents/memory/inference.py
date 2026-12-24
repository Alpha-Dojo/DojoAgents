"""A separate, bounded provider call for a committed local memory job."""

from __future__ import annotations

import json
from typing import Callable, TYPE_CHECKING

from dojoagents.utils.async_runtime import operation_timeout
from .telemetry import memory_call, skill_call

if TYPE_CHECKING:
    from dojoagents.agent.providers import LLMProvider


class ExtractionError(RuntimeError):
    """Retryable extraction failure. Never include provider bodies or source text."""


class RuntimeExtractionModel:
    def __init__(self, resolve: Callable[[], tuple[LLMProvider, str]], *, timeout_seconds: float = 20, skill: bool = False):
        self.skill = skill
        self.resolve = resolve
        self.timeout_seconds = timeout_seconds

    async def generate(self, instruction: str, source_text: str) -> dict:
        with (skill_call if self.skill else memory_call)("inference") as metric:
            return await self._generate(instruction, source_text, metric)

    async def _generate(self, instruction, source_text, metric):
        provider, model = self.resolve()
        metric.update(provider=provider.name, model=model)
        if provider.name == "unconfigured" or not model:
            raise ExtractionError("memory model unavailable")
        messages = [
            {"role": "system", "content": instruction},
            {"role": "user", "content": json.dumps({"source_text": source_text}, ensure_ascii=False)},
        ]
        # The chat Turn and its usage ledger are already closed. Do not recurse
        # through the chat loop or reuse the completed Turn's invocation state.
        try:
            with operation_timeout(self.timeout_seconds, operation="memory extraction"):
                result = await provider.chat(messages, [], model=model, stream=False, metadata={"usage_category": "memory_extraction"})
            usage = (result.metadata or {}).get("usage")
            if isinstance(usage, dict):
                for key, field in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                    if type(usage.get(key)) is int:
                        metric[field] = usage[key]
            if result.tool_calls or (result.metadata or {}).get("error") or len(result.content) > 8192:
                raise ExtractionError("unexpected memory model response")
            payload = json.loads(result.content)
            if not isinstance(payload, dict):
                raise ExtractionError("expected JSON object")
            return payload
        except Exception as exc:
            raise ExtractionError(f"memory extraction failed ({type(exc).__name__})") from None
