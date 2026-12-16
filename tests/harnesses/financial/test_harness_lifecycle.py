from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

import pytest

from dojoagents.agent.providers import OpenAICompatibleProvider
from dojoagents.agent.runtime import Runtime
from dojoagents.config.models import (
    AgentsConfig,
    HarnessConfig,
    LLMConfig,
    LLMProviderConfig,
    SessionsConfig,
    StoreProviderConfig,
)
from dojoagents.harnesses.built_in.financial import FinancialHarness
from dojoagents.harnesses.built_in.financial.harness import (
    FINANCIAL_SERVICE_ID,
)
from dojoagents.harnesses.lifecycle import ExternalServiceBinding

from tests.test_runtime_multi_agent_plan import _make_store


class FakeBackend:
    supported_tools = frozenset()
    tool_definitions = MappingProxyType({})

    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0

    async def startup(self) -> None:
        self.start_calls += 1

    async def health(self) -> bool:
        return True

    async def shutdown(self) -> None:
        self.stop_calls += 1


def _config(tmp_path):
    return AgentsConfig(
        harness=HarnessConfig(
            id="financial",
            factory="dojoagents.harnesses.built_in.financial:create_harness",
            config={},
        ),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )


def test_financial_harness_config_excludes_dashboard_app_lifecycle(tmp_path):
    runtime = Runtime.compose(_make_store(_config(tmp_path)), host="dashboard")

    assert isinstance(runtime.harness, FinancialHarness)
    assert runtime.harness.descriptor.id == "financial"
    assert not hasattr(runtime.harness.config, "data_root")
    assert not hasattr(runtime.harness.config, "refresh_enabled")
    assert runtime.capabilities.surfaces == ()


@pytest.mark.asyncio
async def test_compatible_provider_keeps_resolved_options_in_all_runtime_paths(tmp_path):
    from dojoagents.dashboard.server import _sync_runtime_agent_from_config

    cfg = LLMProviderConfig(
        model="test-model",
        api_key="mock-key",
        base_url="https://router.example.test/v1",
        author="model-author",
        extra_headers={"X-Test": "custom"},
        max_retries=0,
        connect_timeout=7,
    )
    store = _make_store(replace(_config(tmp_path), llm_provider=LLMConfig(default="model-router", providers={"model-router": cfg})))
    legacy = Runtime.from_config_store(store)
    runtime = await Runtime.create(store, service_bindings={FINANCIAL_SERVICE_ID: ExternalServiceBinding(FakeBackend())})
    try:
        initial = runtime.agent.llm_provider
        assert _sync_runtime_agent_from_config(runtime, "model-router:test-model") == "test-model"
        providers = (legacy.agent.llm_provider, initial, runtime.agent.llm_provider)
        assert len({id(provider) for provider in providers}) == 3
        for provider in providers:
            assert isinstance(provider, OpenAICompatibleProvider)
            assert (provider.name, provider.author) == ("model-router", cfg.author)
            assert (provider.api_key, provider.base_url, provider.extra_headers) == (cfg.api_key, cfg.base_url, cfg.extra_headers)
            assert (provider.max_retries, provider.connect_timeout) == (0, 7)
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_external_backend_is_bound_without_double_lifecycle(tmp_path):
    backend = FakeBackend()
    runtime = Runtime.compose(
        _make_store(_config(tmp_path)),
        host="dashboard",
        service_bindings={FINANCIAL_SERVICE_ID: ExternalServiceBinding(backend)},
    )

    await runtime.startup()

    assert runtime.harness_runtime_context.services[FINANCIAL_SERVICE_ID] is backend
    assert runtime.agent.tool_executor.registry.get("execute_code") is not None
    assert backend.start_calls == 0

    await runtime.shutdown()
    await runtime.shutdown()
    assert backend.stop_calls == 0


@pytest.mark.asyncio
async def test_owned_external_backend_uses_runtime_lifecycle(tmp_path):
    backend = FakeBackend()
    runtime = await Runtime.create(
        _make_store(_config(tmp_path)),
        host="api",
        service_bindings={
            FINANCIAL_SERVICE_ID: ExternalServiceBinding(
                backend,
                runtime_owns_lifecycle=True,
            )
        },
    )

    assert backend.start_calls == 1
    await runtime.shutdown()
    assert backend.stop_calls == 1
