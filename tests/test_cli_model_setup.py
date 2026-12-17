from unittest.mock import MagicMock, patch

from dojoagents.cli.model_setup import configure_model_connection, probe_endpoint_models
from dojoagents.config.loader import ConfigStore


def test_probe_endpoint_models_adds_extra_headers() -> None:
    response = MagicMock(status_code=200)
    response.json.return_value = {"data": [{"id": "gpt-4.1"}]}

    with patch("dojoagents.cli.model_setup.httpx.get", return_value=response) as get:
        models = probe_endpoint_models(
            "https://api.example.test/v1",
            "api-key",
            {"X-Tenant-ID": "tenant-42"},
        )

    assert models == ["gpt-4.1"]
    assert get.call_args.kwargs["headers"] == {
        "X-Tenant-ID": "tenant-42",
        "Authorization": "Bearer api-key",
    }


def test_probe_endpoint_models_preserves_explicit_authorization_header() -> None:
    response = MagicMock(status_code=200)
    response.json.return_value = {"data": []}

    with patch("dojoagents.cli.model_setup.httpx.get", return_value=response) as get:
        probe_endpoint_models(
            "https://api.example.test/v1",
            "api-key",
            {"Authorization": "Bearer proxy-key"},
        )

    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer proxy-key"


def test_configure_model_connection_preserves_provider_options(tmp_path, monkeypatch):
    options = {"mode": "custom", "routing": {"region": "test"}}
    store = ConfigStore(tmp_path / "agents.yaml")
    store.save_raw({"llm_provider": {"providers": {"openai": {"model": "example", "options": options}}}})
    inputs = iter(["1", "", "new-model"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    monkeypatch.setattr("dojoagents.cli.model_setup.getpass.getpass", lambda prompt: "")
    monkeypatch.setattr("dojoagents.cli.model_setup.probe_endpoint_models", lambda *args: [])

    assert configure_model_connection(store.path) == 0
    provider = store.snapshot().llm_provider.providers["openai"]
    assert provider.model == "new-model"
    assert provider.options == options
