"""Unit tests for Streamable HTTP and SSE remote MCP transport selection (#184)."""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch
import pytest
from dojoagents.tools import mcp_tool

def test_resolve_remote_transport_defaults_to_sse_and_accepts_streamable_http():
    assert mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp"}) == "sse"
    assert mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp", "transport": "sse"}) == "sse"
    assert mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp", "transport": "streamable-http"}) == "streamable-http"
    assert mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp", "transport": "streamable_http"}) == "streamable-http"
    assert mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp", "transport": "http"}) == "streamable-http"
    with pytest.raises(ValueError, match="Unsupported MCP transport"):
        mcp_tool._resolve_remote_transport("s", {"url": "https://example.invalid/mcp", "transport": "websocket"})

def test_build_remote_transport_callable_dispatches_streamable_http_and_sse():
    fake_streamable = MagicMock(return_value="streamable-ctx")
    fake_mod = types.SimpleNamespace(streamablehttp_client=fake_streamable)
    with patch.dict(sys.modules, {"mcp.client.streamable_http": fake_mod}):
        factory = mcp_tool._build_remote_transport_callable(
            "remote", {"url": "https://example.invalid/mcp", "transport": "streamable-http", "headers": {"X-Test": "1"}},
        )
        assert factory() == "streamable-ctx"
        fake_streamable.assert_called_once_with(url="https://example.invalid/mcp", headers={"X-Test": "1"}, sse_read_timeout=300.0)
    fake_sse = MagicMock(return_value="sse-ctx")
    with patch.object(mcp_tool.mcp_sse, "sse_client", fake_sse):
        factory = mcp_tool._build_remote_transport_callable("remote", {"url": "https://example.invalid/sse"})
        assert factory() == "sse-ctx"
        fake_sse.assert_called_once_with(url="https://example.invalid/sse", headers=None, sse_read_timeout=300.0)
