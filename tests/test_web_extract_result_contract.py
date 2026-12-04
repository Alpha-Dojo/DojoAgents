"""Web extraction declares execution outcome independently of page text."""

from unittest.mock import AsyncMock

import pytest

from dojoagents.agent.models import ToolCall
from dojoagents.config.models import WebToolsConfig
from dojoagents.tools import executor as executor_module, web_searcher
from dojoagents.tools.executor import ToolExecutor
from dojoagents.tools.registry import ToolRegistry
from dojoagents.tools.sandbox import SandboxPolicy


@pytest.mark.anyio
@pytest.mark.parametrize(
    "rows,status,readable",
    [
        ([{"url": "https://example.com/a", "content": "error_rate: 0", "error": None}, {"url": "https://example.com/b", "content": "Error handling guide"}], "success", 2),
        ([{"url": "https://example.com/a", "content": "Product"}, {"url": "https://example.com/b", "error": "403 Forbidden"}], "partial_success", 1),
        ([{"url": "https://example.com/a", "error": "timeout"}, {"url": "https://example.com/b", "error": "403 Forbidden"}], "failed", 0),
        ([{"url": "https://example.com/a", "content": "Product"}, {"url": "https://example.com/b", "content": "   "}], "partial_success", 1),
        ([{"url": "https://example.com/a", "content": "Product"}], "partial_success", 1),
        ([], "failed", 0),
        ([{"url": "https://example.com/unrequested", "content": "Unrelated"}], "failed", 0),
        ([{"url": "https://example.com/a", "content": ""}, {"url": "https://example.com/b", "content": "  "}], "failed", 0),
    ],
)
async def test_web_extract_contract_and_telemetry(monkeypatch, rows, status, readable):
    backend = AsyncMock(return_value=rows)
    monkeypatch.setattr(web_searcher, "_extract_backend_request", backend)
    events = []
    monkeypatch.setattr(executor_module, "emit", events.append)
    registry = ToolRegistry()
    for tool in web_searcher.get_web_searcher_specs(WebToolsConfig(extract_backend="fetch")):
        registry.register(tool)
    urls = ["https://example.com/a", "https://example.com/b"]
    result = await ToolExecutor(registry, SandboxPolicy()).execute_one(ToolCall(id="extract", name="web_extract", arguments={"urls": urls}))
    assert result.ok is bool(readable)
    assert result.data["success"] is result.ok
    assert result.data["status"] == status
    assert [row["url"] for row in result.data["results"]] == urls
    assert sum(row["error"] is None for row in result.data["results"]) == readable
    assert bool(result.error) is not result.ok
    assert events[-1].ok is result.ok
    if status == "partial_success":
        assert "Product" in result.content and result.data["results"][1]["error"]
    if not rows:
        assert all(row["error"] == "No extraction result returned" for row in result.data["results"])


@pytest.mark.anyio
async def test_web_extract_transport_failure_remains_failed(monkeypatch):
    monkeypatch.setattr(web_searcher, "_extract_backend_request", AsyncMock(side_effect=TimeoutError()))
    registry = ToolRegistry()
    for tool in web_searcher.get_web_searcher_specs(WebToolsConfig(extract_backend="fetch")):
        registry.register(tool)
    result = await ToolExecutor(registry, SandboxPolicy()).execute_one(ToolCall(id="timeout", name="web_extract", arguments={"url": "https://example.com"}))
    assert not result.ok and "timed out" in result.error
