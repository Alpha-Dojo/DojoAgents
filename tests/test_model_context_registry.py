import json
import time

import pytest

from dojoagents.agent.model_context import ModelContextInfo, ModelContextRegistry
from dojoagents.config.models import LLMProviderConfig


@pytest.mark.asyncio
async def test_model_context_registry_prefers_config_override(tmp_path):
    registry = ModelContextRegistry(tmp_path / "limits.json", default_context_window=32768)
    value = await registry.resolve(
        "openai",
        LLMProviderConfig(model="gpt-4.1", context_window=99999),
    )
    assert value == 99999


@pytest.mark.asyncio
async def test_model_context_registry_uses_fallback_table(tmp_path):
    registry = ModelContextRegistry(tmp_path / "limits.json", default_context_window=32768)
    value = await registry.resolve("deepseek", LLMProviderConfig(model="deepseek-chat"))
    assert value == 512000


@pytest.mark.asyncio
async def test_model_context_registry_fetches_openrouter_models_index_and_matches_author_slug(tmp_path, monkeypatch):
    requested = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": [
                    {
                        "id": "other/glm-4",
                        "canonical_slug": "other/glm-4-20260616",
                        "context_length": 2048,
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "z-ai/glm-5.2",
                        "canonical_slug": "z-ai/glm-5.2-20260616",
                        "context_length": 1048576,
                        "architecture": {
                            "input_modalities": ["text", "image", "text"],
                            "output_modalities": ["text"],
                        },
                        "top_provider": {"context_length": 1048576},
                    },
                ]
            }

    class FakeAsyncClient:
        def __init__(self, *, timeout):
            requested["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            requested["url"] = url
            requested["headers"] = headers
            return FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    registry = ModelContextRegistry(tmp_path / "limits.json", default_context_window=32768)

    info = await registry.resolve_info(
        "openai",
        LLMProviderConfig(
            model="glm-5.2",
            author="z-ai",
            base_url="https://openrouter.ai/api/v1",
            api_key="test-key",
        ),
    )

    assert requested["url"] == "https://openrouter.ai/api/v1/models"
    assert requested["headers"] == {"Authorization": "Bearer test-key"}
    assert info == ModelContextInfo(
        context_window=1048576,
        input_modalities=("text", "image"),
        output_modalities=("text",),
        canonical_slug="z-ai/glm-5.2-20260616",
        provider_model_id="z-ai/glm-5.2",
        author="z-ai",
        slug="glm-5.2",
    )
    assert (
        await registry.resolve(
            "openai",
            LLMProviderConfig(model="z-ai/glm-5.2", base_url="https://openrouter.ai/api/v1"),
        )
        == 1048576
    )


@pytest.mark.asyncio
async def test_model_context_registry_fetches_orcarouter_models_index_and_matches_author_slug(tmp_path, monkeypatch):
    requested = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": [
                    {
                        "id": "other/gpt-4o",
                        "canonical_slug": "other/gpt-4o-20260801",
                        "context_length": 2048,
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "openai/gpt-5.5",
                        "canonical_slug": "openai/gpt-5.5-20260801",
                        "context_length": 400000,
                        "architecture": {
                            "input_modalities": ["text", "image", "text"],
                            "output_modalities": ["text"],
                        },
                        "top_provider": {"context_length": 400000},
                    },
                ]
            }

    class FakeAsyncClient:
        def __init__(self, *, timeout):
            requested["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            requested["url"] = url
            requested["headers"] = headers
            return FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    registry = ModelContextRegistry(tmp_path / "limits.json", default_context_window=32768)

    info = await registry.resolve_info(
        "openai",
        LLMProviderConfig(
            model="gpt-5.5",
            author="openai",
            base_url="https://api.orcarouter.ai/v1",
            api_key="test-key",
        ),
    )

    assert requested["url"] == "https://api.orcarouter.ai/v1/models"
    assert requested["headers"] == {"Authorization": "Bearer test-key"}
    assert info == ModelContextInfo(
        context_window=400000,
        input_modalities=("text", "image"),
        output_modalities=("text",),
        canonical_slug="openai/gpt-5.5-20260801",
        provider_model_id="openai/gpt-5.5",
        author="openai",
        slug="gpt-5.5",
    )
    assert (
        await registry.resolve(
            "openai",
            LLMProviderConfig(model="openai/gpt-5.5", base_url="https://api.orcarouter.ai/v1"),
        )
        == 400000
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "author", "catalog_host", "same_origin"),
    [
        ("https://openrouter.ai/api/v1", None, "openrouter.ai", True),
        ("https://openrouter.ai:443/api/v1", None, "openrouter.ai", True),
        ("https://api.orcarouter.ai/v1", None, "api.orcarouter.ai", True),
        ("https://orcarouter.ai/v1", None, "api.orcarouter.ai", False),
        ("https://openrouter.ai:8443/api/v1", None, "openrouter.ai", False),
        ("http://openrouter.ai/api/v1", None, "openrouter.ai", False),
        ("https://generativelanguage.googleapis.com/v1beta", "google", "openrouter.ai", False),
        (None, "google", "openrouter.ai", False),
        ("https://openrouter.ai.example/api/v1", "google", "openrouter.ai", False),
    ],
)
async def test_model_context_registry_preserves_lookup_and_scopes_headers(tmp_path, monkeypatch, base_url, author, catalog_host, same_origin):
    import httpx

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "google/gemini-test",
                        "context_length": 8192,
                        "architecture": {"input_modalities": ["text", "image"]},
                    }
                ]
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    registry = ModelContextRegistry(tmp_path / "limits.json")

    info = await registry.resolve_info(
        "gemini" if author else "openai",
        LLMProviderConfig(
            model="gemini-test",
            author=author,
            base_url=base_url,
            api_key="test-key",
            extra_headers={"X-Tenant-ID": "tenant-42"},
        ),
    )

    (request,) = requests
    path = "/api/v1/models" if catalog_host == "openrouter.ai" else "/v1/models"
    assert str(request.url) == f"https://{catalog_host}{path}"
    assert request.headers.get("Authorization") == ("Bearer test-key" if same_origin else None)
    assert request.headers.get("X-Tenant-ID") == ("tenant-42" if same_origin else None)
    assert info.context_window == 8192
    assert info.input_modalities == ("text", "image")


@pytest.mark.asyncio
async def test_model_context_registry_reads_structured_cache_and_preserves_modalities(tmp_path):
    cache_path = tmp_path / "limits.json"
    cache_path.write_text(
        json.dumps(
            {
                "openai:z-ai/glm-5.2": {
                    "context_window": 1048576,
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                    "canonical_slug": "z-ai/glm-5.2-20260616",
                    "provider_model_id": "z-ai/glm-5.2",
                    "author": "z-ai",
                    "slug": "glm-5.2",
                    "updated_at": time.time(),
                }
            }
        ),
        encoding="utf-8",
    )
    registry = ModelContextRegistry(cache_path, default_context_window=32768)

    info = await registry.resolve_info("openai", LLMProviderConfig(model="z-ai/glm-5.2"))
    assert info.supports_input_modality("image")

    registry.note_context_window("openai", "z-ai/glm-5.2", 999999)

    updated = registry.cached_info("openai", "z-ai/glm-5.2")
    assert updated == ModelContextInfo(
        context_window=999999,
        input_modalities=("text", "image"),
        output_modalities=("text",),
        canonical_slug="z-ai/glm-5.2-20260616",
        provider_model_id="z-ai/glm-5.2",
        author="z-ai",
        slug="glm-5.2",
    )


@pytest.mark.asyncio
async def test_model_context_registry_config_override_preserves_openrouter_modalities(tmp_path, monkeypatch):
    calls = []

    async def fake_retrieve(provider_cfg, provider_name):
        assert provider_name == "openai"
        calls.append((provider_cfg.author, provider_cfg.model))
        return ModelContextInfo(
            context_window=1048576,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            canonical_slug="z-ai/glm-5.2-20260616",
            provider_model_id="z-ai/glm-5.2",
            author="z-ai",
            slug="glm-5.2",
        )

    registry = ModelContextRegistry(tmp_path / "limits.json", default_context_window=32768)
    monkeypatch.setattr(registry, "_retrieve_openrouter_info", fake_retrieve)

    info = await registry.resolve_info(
        "openai",
        LLMProviderConfig(
            model="z-ai/glm-5.2",
            base_url="https://openrouter.ai/api/v1",
            context_window=999999,
        ),
    )

    assert info.context_window == 999999
    assert info.supports_input_modality("Image")
    assert registry.cached_info("openai", "z-ai/glm-5.2") == info
    assert calls == [(None, "z-ai/glm-5.2")]


@pytest.mark.anyio
async def test_local_catalog_bypasses_discovery_and_cache(tmp_path, monkeypatch):
    registry = ModelContextRegistry(tmp_path / "limits.json")
    registry.note_context_window("model-router", "x", 8000)
    monkeypatch.setattr(registry, "_retrieve_openrouter_info", lambda *args: pytest.fail("unexpected discovery"))
    cfg = LLMProviderConfig(model="x", context_window=64000, context_lookup_mode="local", input_modalities=("text", "image"))
    info = await registry.resolve_info("model-router", cfg)
    assert info.context_window == 64000 and info.supports_input_modality("image")
    assert registry.cached_info("model-router", "x").context_window == 8000


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["bedrock", "bedrock_search"])
async def test_bedrock_local_metadata_retains_supported_modalities(tmp_path, monkeypatch, provider):
    registry = ModelContextRegistry(tmp_path / "limits.json")
    monkeypatch.setattr(registry, "_retrieve_openrouter_info", lambda *args: pytest.fail("unexpected discovery"))
    local = LLMProviderConfig(model="x", context_window=64000, context_lookup_mode="local", input_modalities=("text", "image"))
    assert await registry.resolve_info(provider, local) == ModelContextInfo(context_window=64000, input_modalities=("text", "image"))
    assert (await registry.resolve_info(provider, LLMProviderConfig(model="x", input_modalities=("image",)))).input_modalities == ("text", "image")
    assert await registry.resolve_info("bedrock", LLMProviderConfig(model="x")) == ModelContextInfo(context_window=128000, input_modalities=("text",))
