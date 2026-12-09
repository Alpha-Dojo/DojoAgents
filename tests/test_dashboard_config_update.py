"""Tests for PUT /api/config — editable settings endpoint (TDD)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from dojoagents.agent.runtime import RuntimeFactory
from dojoagents.config.loader import ConfigStore
from dojoagents.dashboard.server import (
    _sync_runtime_agent_from_config,
    create_app,
)

# ── Helpers ──────────────────────────────────────────────────────────


class FakeAgent:
    async def run(self, request):
        from dojoagents.agent.models import AgentResponse

        return AgentResponse(content="ok", session_id="s")


def _make_runtime_with_config(tmp_path: Path, initial: dict | None = None):
    """Create a FakeRuntime backed by a real ConfigStore on disk."""
    cfg_file = tmp_path / "agents.yaml"
    if initial is not None:
        cfg_file.write_text(yaml.safe_dump(initial), encoding="utf-8")

    store = ConfigStore(path=str(cfg_file))

    class FakeRuntime:
        def __init__(self):
            self.agent = FakeAgent()
            self.config_store = store
            self.extensions = MagicMock()
            self.extensions.status = MagicMock(return_value=[])
            self.scheduler = MagicMock()
            self.scheduler.list_jobs = MagicMock(return_value=[])

    return FakeRuntime(), cfg_file


def _make_runtime_no_config():
    """Runtime without config_store."""

    class FakeRuntime:
        def __init__(self):
            self.agent = FakeAgent()
            self.config_store = None
            self.extensions = MagicMock()
            self.extensions.status = MagicMock(return_value=[])
            self.scheduler = MagicMock()
            self.scheduler.list_jobs = MagicMock(return_value=[])

    return FakeRuntime()


# ── Tests ────────────────────────────────────────────────────────────


def test_put_config_saves_and_returns_updated(tmp_path):
    """PUT /api/config deep-merges payload into YAML and returns updated config."""
    runtime, cfg_file = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "logging": {"level": "INFO"},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"logging": {"level": "DEBUG"}})
    assert resp.status_code == 200

    body = resp.json()
    # The returned config should reflect the change
    assert body["logging"]["level"] == "DEBUG"

    # Verify the YAML file was updated on disk
    saved = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert saved["logging"]["level"] == "DEBUG"
    # Original top-level keys preserved
    assert saved["version"] == 1


def test_put_config_validates_adapter_options_before_saving(tmp_path, monkeypatch):
    runtime, cfg_file = _make_runtime_with_config(
        tmp_path,
        {
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {"model": "test-openai"},
                    "gemini": {"model": "test-gemini", "base_url": "https://gateway.test/v1beta", "options": {"stream_format": "delta"}},
                },
            }
        },
    )
    original = cfg_file.read_bytes()
    client = TestClient(create_app(runtime))

    rejected = client.put("/api/config", json={"llm_provider": {"providers": {"gemini": {"options": {"stream_format": "dleta"}}}}})
    assert rejected.status_code == 422
    assert "options.stream_format" in rejected.json()["error"]
    assert cfg_file.read_bytes() == original

    monkeypatch.setenv("DOJO_TEST_STREAM_FORMAT", "snapshot")
    accepted = client.put("/api/config", json={"llm_provider": {"providers": {"gemini": {"options": {"stream_format": "${DOJO_TEST_STREAM_FORMAT}"}}}}})
    assert accepted.status_code == 200
    assert runtime.config_store.snapshot().llm_provider.providers["gemini"].options["stream_format"] == "snapshot"


@pytest.mark.anyio
@pytest.mark.parametrize("profile", ["nightly", "default"])
async def test_put_config_validates_effective_profile_provider_options(tmp_path, monkeypatch, profile):
    runtime, cfg_file = _make_runtime_with_config(
        tmp_path,
        {
            "harness": {"id": "minimal", "factory": "tests.fixtures.minimal_harness:create_harness"},
            "tasks": {"enabled": False},
            "sessions": {"enabled": False, "root": str(tmp_path / "sessions")},
            "llm_provider": {
                "default": "gemini",
                "providers": {
                    "gemini": {"model": "test-gemini", "base_url": "https://gateway.test/v1beta", "options": {"stream_format": "delta"}},
                },
            },
        },
    )
    original = cfg_file.read_bytes()
    options = {"stream_format": "dleta"}
    patch = {"profiles": {profile: {"llm_provider": {"providers": {"gemini": {"options": options}}}}}}
    transport = httpx.ASGITransport(app=create_app(runtime))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        rejected = await client.put("/api/config", json=patch)
        assert rejected.status_code == 422
        assert f"profiles.{profile}" in rejected.json()["error"]
        assert "options.stream_format" in rejected.json()["error"]
        assert cfg_file.read_bytes() == original

        monkeypatch.setenv("DOJO_TEST_STREAM_FORMAT", "snapshot")
        monkeypatch.setenv("DOJO_TEST_ADAPTER_TOKEN", "synthetic-adapter-token")
        options["stream_format"] = "${DOJO_TEST_STREAM_FORMAT}"
        options["adapter_token"] = "${DOJO_TEST_ADAPTER_TOKEN}"
        accepted = await client.put("/api/config", json=patch)
        assert accepted.status_code == 200

    assert runtime.config_store.raw()["profiles"] == patch["profiles"]
    assert runtime.config_store.snapshot().llm_provider.providers["gemini"].options["stream_format"] == "delta"
    factory = RuntimeFactory(runtime.config_store)
    try:
        baseline = factory.for_profile("base")
        resolved = factory.for_profile(profile)
        assert resolved is not baseline
        await resolved.startup()
        assert resolved.agent.provider_config.options["stream_format"] == "snapshot"
        assert resolved.agent.llm_provider._stream_format == "snapshot"
        assert resolved.agent.provider_config.options["adapter_token"] == "synthetic-adapter-token"

        profile_transport = httpx.ASGITransport(app=create_app(resolved))
        async with httpx.AsyncClient(transport=profile_transport, base_url="http://testserver") as client:
            config = await client.get("/api/config")
        assert config.status_code == 200
        assert "options" not in config.json()["llm_provider"]["providers"]["gemini"]
        assert "synthetic-adapter-token" not in config.text
    finally:
        await factory.shutdown()


def test_put_config_nested_agent_fields(tmp_path):
    """PUT merges nested agent config correctly."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "agent": {"max_iterations": 8, "max_tool_workers": 4},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"agent": {"max_iterations": 20}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["agent"]["max_iterations"] == 20
    # Other agent fields preserved from defaults
    assert body["agent"]["max_tool_workers"] == 4


def test_put_config_empty_body_no_change(tmp_path):
    """PUT with empty body returns current config without modifications."""
    runtime, cfg_file = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "logging": {"level": "WARNING"},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["logging"]["level"] == "WARNING"


def test_put_config_no_config_store_returns_503():
    """PUT returns 503 when runtime has no config_store."""
    runtime = _make_runtime_no_config()
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"logging": {"level": "DEBUG"}})
    assert resp.status_code == 503


def test_put_config_permission_denied_returns_403(tmp_path):
    """PUT returns a clear 403 when the config file cannot be written."""
    runtime, _ = _make_runtime_with_config(tmp_path, {"version": 1})
    runtime.config_store.save_raw = MagicMock(side_effect=PermissionError("denied"))
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"logging": {"level": "DEBUG"}})

    assert resp.status_code == 403
    body = resp.json()
    assert "Configuration file is not writable" in body["error"]


def test_put_config_redacts_api_keys(tmp_path):
    """PUT response redacts sensitive api_key values."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {
                        "model": "gpt-4.1",
                        "api_key": "sk-secret-123",
                        "extra_headers": {
                            "Authorization": "Bearer proxy-secret",
                            "X-Tenant-ID": "tenant-42",
                        },
                    }
                },
            },
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"logging": {"level": "INFO"}})
    assert resp.status_code == 200
    body = resp.json()
    provider = body["llm_provider"]["providers"]["openai"]
    assert provider["api_key"] == "***"
    assert provider["extra_headers"] == {
        "Authorization": "***",
        "X-Tenant-ID": "***",
    }


def test_put_config_invalid_json_returns_422(tmp_path):
    """PUT with non-JSON content-type returns 422."""
    runtime, _ = _make_runtime_with_config(tmp_path, {"version": 1})
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", content="not json", headers={"Content-Type": "text/plain"})
    assert resp.status_code == 422


def test_put_config_preserves_redacted_extra_header_values(tmp_path):
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {
                        "model": "gpt-4.1",
                        "extra_headers": {
                            "Authorization": "Bearer real-secret",
                            "X-Tenant-ID": "tenant-old",
                        },
                    }
                },
            }
        },
    )
    client = TestClient(create_app(runtime))

    response = client.put(
        "/api/config",
        json={
            "llm_provider": {
                "providers": {
                    "openai": {
                        "extra_headers": {
                            "Authorization": "***",
                            "X-Tenant-ID": "tenant-new",
                        }
                    }
                }
            }
        },
    )

    assert response.status_code == 200
    headers = runtime.config_store.raw()["llm_provider"]["providers"]["openai"]["extra_headers"]
    assert headers == {
        "Authorization": "Bearer real-secret",
        "X-Tenant-ID": "tenant-new",
    }

    delete_response = client.put(
        "/api/config",
        json={
            "llm_provider": {
                "providers": {
                    "openai": {
                        "extra_headers": {
                            "X-Tenant-ID": "***",
                        }
                    }
                }
            }
        },
    )

    assert delete_response.status_code == 200
    assert runtime.config_store.raw()["llm_provider"]["providers"]["openai"]["extra_headers"] == {
        "X-Tenant-ID": "tenant-new",
    }


def test_put_config_multiple_sections(tmp_path):
    """PUT can update multiple top-level sections at once."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "logging": {"level": "INFO"},
            "scheduler": {"enabled": True, "timezone": "Asia/Shanghai"},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put(
        "/api/config",
        json={
            "logging": {"level": "ERROR"},
            "scheduler": {"timezone": "UTC"},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["logging"]["level"] == "ERROR"
    assert body["scheduler"]["timezone"] == "UTC"
    assert body["scheduler"]["enabled"] is True  # preserved


def test_put_config_updates_web_tool_settings(tmp_path):
    """PUT can update nested tools.web settings and preserve sibling sandbox config."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "tools": {
                "sandbox": {"allow_network": False, "timeout_seconds": 120},
                "web": {"search_backend": "ddgs", "extract_backend": "firecrawl"},
            },
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put(
        "/api/config",
        json={
            "tools": {
                "web": {
                    "search_backend": "tavily",
                    "summary_threshold_chars": 2400,
                }
            }
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["tools"]["web"]["search_backend"] == "tavily"
    assert body["tools"]["web"]["extract_backend"] == "firecrawl"
    assert body["tools"]["web"]["summary_threshold_chars"] == 2400
    assert body["tools"]["sandbox"]["timeout_seconds"] == 120


def test_get_config_still_works_after_put(tmp_path):
    """GET /api/config reflects changes made by PUT."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "logging": {"level": "INFO"},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    # PUT change
    resp = client.put("/api/config", json={"logging": {"level": "DEBUG"}})
    assert resp.status_code == 200

    # GET should reflect the change
    resp = client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["logging"]["level"] == "DEBUG"


def test_put_config_default_provider_updates_agent_model(tmp_path):
    """PUT /api/config keeps agent.model aligned with the selected default provider."""
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {"model": "gpt-4.1", "api_key_env": "OPENAI_API_KEY"},
                    "deepseek": {"model": "deepseek-chat", "api_key_env": "DEEPSEEK_API_KEY"},
                },
            },
            "agent": {"model": "gpt-4.1", "max_iterations": 8},
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    resp = client.put("/api/config", json={"llm_provider": {"default": "deepseek"}})

    assert resp.status_code == 200
    body = resp.json()
    assert body["llm_provider"]["default"] == "deepseek"
    assert body["agent"]["model"] == "deepseek-chat"


def test_put_config_uses_first_candidate_when_provider_model_is_omitted(tmp_path):
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {"model": "gpt-4.1"},
                },
            },
        },
    )
    client = TestClient(create_app(runtime))

    response = client.put(
        "/api/config",
        json={
            "llm_provider": {
                "default": "deepseek",
                "providers": {
                    "deepseek": {
                        "models": ["deepseek-chat", "deepseek-reasoner"],
                    }
                },
            }
        },
    )

    assert response.status_code == 200
    assert response.json()["agent"]["model"] == "deepseek-chat"
    assert client.get("/api/v1/models").json()["default_model_id"] == "deepseek:deepseek-chat"


def test_get_config_redacted_marks_api_key_configured(tmp_path, monkeypatch):
    """GET /api/config exposes per-provider api_key_configured without leaking secrets."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "llm_provider": {
                "default": "glm",
                "providers": {
                    "openai": {"model": "gpt-4.1", "api_key_env": "OPENAI_API_KEY"},
                    "glm": {"model": "glm-5.2", "api_key": "secret-glm-key"},
                },
            },
        },
    )
    app = create_app(runtime)
    client = TestClient(app)

    body = client.get("/api/config").json()
    providers = body["llm_provider"]["providers"]

    assert providers["openai"]["api_key_configured"] is False
    assert providers["openai"]["api_key"] == "***"
    assert providers["glm"]["api_key_configured"] is True
    assert providers["glm"]["api_key"] == "***"


def test_get_models_lists_all_configured_candidates_without_secrets(tmp_path):
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "version": 1,
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {
                        "model": "gpt-4.1",
                        "models": ["gpt-4.1", "gpt-4o"],
                        "api_key": "secret",
                    },
                    "deepseek": {
                        "model": "deepseek-chat",
                    },
                },
            },
        },
    )
    client = TestClient(create_app(runtime))

    response = client.get("/api/v1/models")

    assert response.status_code == 200
    assert response.json() == {
        "default_model_id": "openai:gpt-4.1",
        "gemini_configured": False,
        "zhipu_configured": False,
        "agent_ready": True,
        "models": [
            {
                "id": "openai:gpt-4.1",
                "label": "OpenAI · gpt-4.1",
                "provider": "openai",
                "model": "gpt-4.1",
                "available": True,
                "unavailable_reason": None,
            },
            {
                "id": "openai:gpt-4o",
                "label": "OpenAI · gpt-4o",
                "provider": "openai",
                "model": "gpt-4o",
                "available": True,
                "unavailable_reason": None,
            },
            {
                "id": "deepseek:deepseek-chat",
                "label": "DeepSeek · deepseek-chat",
                "provider": "deepseek",
                "model": "deepseek-chat",
                "available": False,
                "unavailable_reason": "API key is not configured",
            },
        ],
    }
    assert "secret" not in response.text


def test_runtime_selects_candidate_model_and_keeps_provider_credentials(tmp_path):
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {
                        "model": "gpt-4.1",
                        "models": ["gpt-4.1", "gpt-4o"],
                        "base_url": "https://api.openai.test/v1",
                        "api_key": "secret",
                        "extra_headers": {"X-Tenant-ID": "tenant-42"},
                    }
                },
            }
        },
    )

    selected = _sync_runtime_agent_from_config(runtime, "openai:gpt-4o")

    assert selected == "gpt-4o"
    assert runtime.agent.provider_config.model == "gpt-4o"
    assert runtime.agent.provider_config.base_url == "https://api.openai.test/v1"
    assert runtime.agent.provider_config.api_key == "secret"
    assert runtime.agent.provider_config.extra_headers == {"X-Tenant-ID": "tenant-42"}
    assert runtime.agent.llm_provider.extra_headers == {"X-Tenant-ID": "tenant-42"}


def test_chat_rejects_unknown_explicit_provider_model(tmp_path):
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "llm_provider": {
                "default": "openai",
                "providers": {
                    "openai": {
                        "models": ["gpt-4.1"],
                    }
                },
            }
        },
    )
    response = TestClient(create_app(runtime)).post(
        "/api/chat",
        json={
            "model": "openai:not-configured",
            "messages": [{"role": "user", "content": "hello"}],
            "user": "user",
            "metadata": {"session_id": "session"},
        },
    )
    assert response.status_code == 422
    assert "not configured" in response.json()["error"]


def test_put_config_marks_harness_and_session_store_changes_for_restart(tmp_path):
    runtime, _ = _make_runtime_with_config(tmp_path, {"version": 1})
    client = TestClient(create_app(runtime))

    response = client.put(
        "/api/config",
        json={
            "harness": {"id": "support", "factory": "project.harness:create_harness"},
            "sessions": {
                "store": {
                    "provider": "mysql",
                    "factory": "project.sessions:create_mysql_store",
                    "options": {"dsn": "mysql://user:secret@db/sessions"},
                },
                "runtime": {"lease_seconds": 120},
            },
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["requires_restart"] is True
    assert body["sessions"]["store"]["options"]["dsn"] == "***"


def test_put_config_marks_logging_only_change_as_hot_reloadable(tmp_path):
    runtime, _ = _make_runtime_with_config(tmp_path, {"version": 1, "logging": {"level": "INFO"}})
    client = TestClient(create_app(runtime))

    response = client.put("/api/config", json={"logging": {"level": "DEBUG"}})

    assert response.status_code == 200
    assert response.json()["requires_restart"] is False


def test_web_backend_secrets_roundtrip_and_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("PPLX_TEST_KEY", "env-secret")
    runtime, _ = _make_runtime_with_config(
        tmp_path,
        {
            "tools": {
                "web": {
                    "backends": {
                        "serper": {"api_key": "saved-secret"},
                        "perplexity": {"api_key_env": "PPLX_TEST_KEY"},
                    }
                }
            }
        },
    )
    client = TestClient(create_app(runtime))
    current = client.get("/api/config").json()["tools"]["web"]
    assert current["backends"]["serper"]["api_key"] == "***"
    response = client.put("/api/config", json={"tools": {"web": current}})
    assert response.status_code == 200
    assert runtime.config_store.raw()["tools"]["web"]["backends"]["serper"]["api_key"] == "saved-secret"
    assert runtime.config_store.raw()["tools"]["web"]["backends"]["perplexity"].get("api_key") is None
    response = client.put("/api/config", json={"tools": {"web": {"search_backend": "serper"}}})
    assert response.json()["requires_restart"] is True
    response = client.put("/api/config", json={"tools": {"web": {"backends": {"serper": {"api_key": None}}}}})
    assert response.json()["tools"]["web"]["backends"]["serper"]["api_key_configured"] is False
