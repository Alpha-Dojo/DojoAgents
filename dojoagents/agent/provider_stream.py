"""Shared SSE framing and bounded reads for native API adapters."""

import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from typing import Any

import anyio
import httpx

from dojoagents.agent.providers import _BoundedResponseStream


async def bound_search_response(response: httpx.Response) -> None:
    limit = 16 * 1024 * 1024
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError("Search requires identity encoding")
    if response.is_stream_consumed and len(response.content) > limit:
        raise ValueError("Search response too large")
    response.stream = _BoundedResponseStream(response.stream, limit)


async def read_stream_error(response: httpx.Response, limit: int = 16384, timeout: float = 1.0) -> str:
    if response.is_stream_consumed:
        with suppress(httpx.ResponseNotRead):
            return response.content[:limit].decode("utf-8", errors="replace")
        return ""
    # Skip encoded errors to keep the diagnostic read bounded before decompression.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return ""
    prefix = bytearray()
    with anyio.move_on_after(timeout), suppress(httpx.RequestError, httpx.StreamError):
        async with aclosing(response.aiter_raw()) as chunks:
            async for chunk in chunks:
                prefix.extend(chunk[: limit - len(prefix)])
                if len(prefix) == limit:
                    break
    return prefix.decode("utf-8", errors="replace")


async def iter_sse_payloads(response: Any) -> AsyncIterator[dict[str, Any] | None]:
    data_lines: list[str] = []
    async for raw_line in response.aiter_lines():
        line = raw_line.strip()
        if not line:
            if not data_lines:
                continue
            payload_text = "\n".join(data_lines).strip()
            data_lines = []
            if payload_text == "[DONE]":
                yield None
                return
            if not payload_text:
                continue
            parsed = json.loads(payload_text)
            if isinstance(parsed, dict):
                yield parsed
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    if data_lines:
        payload_text = "\n".join(data_lines).strip()
        if payload_text == "[DONE]":
            yield None
        elif payload_text:
            parsed = json.loads(payload_text)
            if isinstance(parsed, dict):
                yield parsed


def mark_model_chunk(context: dict, started: float, *, content: bool = False) -> None:
    """Observe model output, excluding SSE control frames, usage and search progress."""
    now = max(0, int((time.perf_counter() - started) * 1000))
    first = context.setdefault("ttft_ms", now)
    context["decode_ms"] = now - first
    if content and context.get("ttfc_ms") is None:
        context["ttfc_ms"] = now
