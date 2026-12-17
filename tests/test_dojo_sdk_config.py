from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from dojoagents.config.models import AgentsConfig, DojoSDKConfig, DojoSDKOfflineConfig
from dojoagents.dojo_sdk import create_async_dojo, create_dojo


def _config(tmp_path: Path) -> AgentsConfig:
    return AgentsConfig(
        dojosdk=DojoSDKConfig(
            api_key="test-key",
            base_url="https://example.invalid",
            timeout=19,
            max_retries=3,
            offline=DojoSDKOfflineConfig(
                enabled=True,
                cache_dir=str(tmp_path / "sdk-cache"),
                backend="modelscope",
                local_files_only=True,
            ),
        )
    )


def test_async_client_uses_canonical_offline_config(tmp_path: Path, monkeypatch) -> None:
    constructor = Mock(return_value=object())
    monkeypatch.setattr("dojoagents.dojo_sdk.AsyncDojo", constructor)

    result = create_async_dojo(_config(tmp_path))

    assert result is constructor.return_value
    kwargs = constructor.call_args.kwargs
    assert kwargs["online"] is False
    assert kwargs["api_key"] == "test-key"
    assert kwargs["base_url"] == "https://example.invalid"
    assert kwargs["timeout"] == 19
    assert kwargs["max_retries"] == 3
    assert kwargs["offline_config"].cache_dir == str((tmp_path / "sdk-cache").resolve())
    assert kwargs["offline_config"].backend == "modelscope"
    assert kwargs["offline_config"].local_only is True


def test_explicit_writer_and_sync_client_share_the_same_config(tmp_path: Path, monkeypatch) -> None:
    async_constructor = Mock(return_value=object())
    sync_constructor = Mock(return_value=object())
    monkeypatch.setattr("dojoagents.dojo_sdk.AsyncDojo", async_constructor)
    monkeypatch.setattr("dojoagents.dojo_sdk.Dojo", sync_constructor)
    config = _config(tmp_path)

    create_async_dojo(config, online=True)
    create_dojo(config)

    assert async_constructor.call_args.kwargs["online"] is True
    assert sync_constructor.call_args.kwargs["online"] is False
    assert async_constructor.call_args.kwargs["offline_config"].cache_dir == sync_constructor.call_args.kwargs["offline_config"].cache_dir


def test_data_backend_env_overrides_yaml_and_dashboard(tmp_path, monkeypatch):
    from dojoagents.config.loader import ConfigStore
    from dojoagents.dashboard.services.app_container import DashboardAppServicesConfig

    monkeypatch.setenv("DOJO_DATA_BACKEND", "modelscope")
    path = tmp_path / "agents.yaml"
    path.write_text("dojosdk:\n  offline:\n    backend: huggingface\n")
    store = ConfigStore(path)
    config = store.snapshot()
    assert config.dojosdk.offline.backend == "modelscope"
    assert DashboardAppServicesConfig.from_agents_config(config).data_backend == "modelscope"
    assert store.raw()["dojosdk"]["offline"]["backend"] == "huggingface"


def test_data_backend_env_overrides_direct_config(tmp_path, monkeypatch):
    from dojoagents.dashboard.services.app_container import DashboardAppServicesConfig
    from dojoagents.dojo_sdk import dojo_client_kwargs_from_config

    monkeypatch.setenv("DOJO_DATA_BACKEND", "huggingface")
    config = _config(tmp_path)
    assert DashboardAppServicesConfig.from_agents_config(config).data_backend == "huggingface"
    assert dojo_client_kwargs_from_config(config)["offline_config"].backend == "huggingface"


def test_backend_override_normalization_and_fallback(tmp_path, monkeypatch):
    import pytest
    from dojoagents.config.loader import _to_config
    from dojoagents.dojo_sdk import dojo_client_kwargs_from_config

    for value in ("", "   "):
        monkeypatch.setenv("DOJO_DATA_BACKEND", value)
        assert _to_config({"dojosdk": {"offline": {"backend": "modelscope"}}}).dojosdk.offline.backend == "modelscope"
        assert dojo_client_kwargs_from_config(_config(tmp_path))["offline_config"].backend == "modelscope"
    monkeypatch.setenv("DOJO_DATA_BACKEND", " HuggingFace ")
    assert _to_config({}).dojosdk.offline.backend == "huggingface"
    monkeypatch.setenv("DOJO_DATA_BACKEND", "invalid")
    with pytest.raises(ValueError, match="DOJO_DATA_BACKEND"):
        _to_config({})
    monkeypatch.delenv("DOJO_DATA_BACKEND")
    assert _to_config({}).dojosdk.offline.backend == "auto"
