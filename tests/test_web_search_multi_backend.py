from dataclasses import replace
import json

import anyio
import httpx
import pytest

from dojoagents.config.loader import _to_config, ConfigStore
from dojoagents.tools import web_searcher as web


def config():
    return _to_config(
        {
            "tools": {
                "web": {
                    "search_backend": "aliyun_iqs",
                    "backends": {
                        "aliyun_iqs": {"api_key": "iqs-test"},
                        "perplexity": {"api_key": "pplx-test"},
                        "serper": {"api_key": "serper-test"},
                    },
                }
            }
        }
    ).tools.web


@pytest.mark.anyio
async def test_three_protocols_and_metadata(monkeypatch):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((request, body))
        if "aliyuncs" in request.url.host:
            assert request.headers["authorization"] == "Bearer iqs-test"
            assert body["engineType"] == "CNLiteBasic"
            return httpx.Response(200, json={"pageItems": [{"title": "CN", "link": "https://example.com/a", "snippet": "cn", "publishedTime": "2026-12-01"}]})
        if "perplexity" in request.url.host:
            assert request.headers["authorization"] == "Bearer pplx-test"
            assert body["search_type"] == "fast"
            return httpx.Response(200, json={"results": [{"title": "US", "url": "https://example.com/a", "snippet": "us", "date": "2026-12-02"}]})
        assert request.headers["x-api-key"] == "serper-test"
        assert body["q"] == "site:sec.gov optical"
        return httpx.Response(200, json={"organic": [{"title": "PDF", "link": "https://example.com/b", "snippet": "pdf", "date": "2 days ago"}]})

    monkeypatch.setattr(web, "_make_async_client", lambda cfg, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    result = await web.get_web_searcher_specs(config())[0].handler({"query": "site:sec.gov optical", "backend": ["aliyun_iqs", "perplexity", "serper"]})
    assert result["ok"]
    assert len(seen) == 3
    assert len(result["data"]["web"]) == 2
    assert result["data"]["web"][0]["providers"] == ["aliyun_iqs", "perplexity"]
    assert result["data"]["web"][0]["published_at"] == "2026-12-01"
    assert result["data"]["web"][1]["published_at"] is None


@pytest.mark.anyio
async def test_preflight_prevents_paid_requests(monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(web, "_search_backend_request", unexpected)
    spec = web.get_web_searcher_specs(config())[0]
    for args in [
        {"backend": ["aliyun_iqs", "perplexity"], "snapshot_as_of": "2026-12-01T00:00:00Z"},
        {"backend": "perplexity", "snapshot_as_of": "2026-12-01T00:00:00Z", "before_date": "2026-12-01"},
        {"backend": []},
        {"limit": True},
        {"limit": 0},
        {"include_domains": ["https://bad.com"]},
    ]:
        result = await spec.handler({"query": "test", **args})
        assert result["ok"] is False


@pytest.mark.anyio
async def test_concurrent_partial_and_cancellation(monkeypatch):
    started = 0
    ready = anyio.Event()

    async def adapter(backend, query, limit, cfg, **kwargs):
        nonlocal started
        started += 1
        if started == 3:
            ready.set()
        await ready.wait()
        if backend == "serper":
            raise httpx.ReadTimeout("timeout")
        return []

    monkeypatch.setattr(web, "_search_backend_request", adapter)
    with anyio.fail_after(2):
        result = await web.get_web_searcher_specs(config())[0].handler({"query": "test", "backend": ["aliyun_iqs", "perplexity", "serper", "serper"]})
    assert result["data"]["status"] == "partial_success"
    assert result["data"]["backend_results"][-1]["status"] == "upstream_timeout"
    assert started == 3
    finished = []

    async def wait_adapter(*args, **kwargs):
        try:
            await anyio.sleep_forever()
        finally:
            finished.append(True)

    monkeypatch.setattr(web, "_search_backend_request", wait_adapter)
    with anyio.move_on_after(0.02) as scope:
        await web.get_web_searcher_specs(config())[0].handler({"query": "test", "backend": ["aliyun_iqs", "serper"]})
    assert scope.cancel_called and len(finished) == 2


def test_config_isolation_redaction_and_discovery():
    cfg = config()
    assert cfg.backends["serper"].api_key == "serper-test"
    data = ConfigStore._redact_snapshot(_to_config({"tools": {"web": {"backends": {"serper": {"api_key": "secret"}}}}}))
    assert data["tools"]["web"]["backends"]["serper"]["api_key"] == "***"
    spec = web.get_web_searcher_specs(cfg)[0]
    assert "CNLiteBasic" in spec.description
    assert "max_concurrency=10" in spec.description
    assert "iqs-test" not in spec.description
    assert spec.parameters["properties"]["backend"]["anyOf"][0]["enum"]


@pytest.mark.parametrize("entry", [{"timeout_seconds": 0}, {"timeout_seconds": float("nan")}, {"engine_type": "bogus"}, {"search_type": "people"}])
def test_invalid_backend_configuration(entry):
    with pytest.raises(ValueError):
        _to_config({"tools": {"web": {"backends": {"aliyun_iqs": entry}}}})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,args,expected",
    [
        (
            "aliyun_iqs",
            {"after_date": "2026-12-01", "include_domains": ["sec.gov"]},
            {"advancedParams": {"startPublishedDate": "2026-12-01", "includeSites": "sec.gov", "numResults": "5"}},
        ),
        ("perplexity", {"before_date": "2026-12-01", "exclude_domains": ["reddit.com"]}, {"search_before_date_filter": "12/01/2026", "search_domain_filter": ["-reddit.com"]}),
        ("perplexity", {"snapshot_as_of": "2026-12-01T00:00:00Z"}, {"snapshot_as_of": "2026-12-01T00:00:00Z"}),
        ("serper", {"after_date": "2026-12-01", "before_date": "2026-12-02"}, {"tbs": "cdr:1,cd_min:12/01/2026,cd_max:12/02/2026"}),
    ],
)
async def test_filter_wire_format(monkeypatch, name, args, expected):
    def handler(request):
        body = json.loads(request.content)
        for key, value in expected.items():
            assert body[key] == value
        return httpx.Response(200, json={dict(aliyun_iqs="pageItems", perplexity="results", serper="organic")[name]: []})

    monkeypatch.setattr(web, "_make_async_client", lambda cfg, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    result = await web.get_web_searcher_specs(config())[0].handler({"query": "test", "backend": name, **args})
    assert result["data"]["status"] == "empty_results"
    assert result["ok"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,payload,code",
    [
        (401, {}, "authentication_failed"),
        (429, {}, "rate_limited"),
        (503, {}, "upstream_unavailable"),
        (200, {}, "bad_response"),
        (200, {"organic": [{"link": "https://example.com:bad"}]}, "bad_response"),
    ],
)
async def test_backend_failures_are_structured(monkeypatch, status, payload, code):
    def handler(request):
        return httpx.Response(status, json=payload)

    monkeypatch.setattr(web, "_make_async_client", lambda cfg, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    result = await web.get_web_searcher_specs(config())[0].handler({"query": "test", "backend": "serper"})
    assert result["ok"] is False
    assert result["data"]["backend_results"][0]["status"] == code
    assert "serper-test" not in json.dumps(result)


@pytest.mark.anyio
async def test_ddgs_challenge_is_not_empty(monkeypatch):
    monkeypatch.setattr(web, "_make_async_client", lambda cfg, **kw: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(202, text="challenge-form")), **kw))
    result = await web.get_web_searcher_specs(_to_config({}).tools.web)[0].handler({"query": "test"})
    assert not result["ok"]
    assert result["data"]["backend_results"][0]["status"] == "anti_bot_challenge"


@pytest.mark.anyio
async def test_discovery_and_bridge_expose_same_schema():
    from dojoagents.tools.registry import ToolRegistry
    from dojoagents.tools.tools_list_tool import ToolsListTool
    from dojoagents.agent.loop import DojoBridgedTool

    registry = ToolRegistry()
    spec = web.get_web_searcher_specs(config())[0]
    registry.register(spec)
    result = await ToolsListTool(registry).handle_call({})
    assert json.loads(result["content"])[0]["parameters"] == spec.parameters
    assert DojoBridgedTool(spec, None, "").tool_spec["inputSchema"]["json"] == spec.parameters


@pytest.mark.anyio
async def test_unknown_default_does_not_start_other_backends(monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("Invalid backend must fail before paid requests")

    monkeypatch.setattr(web, "_search_backend_request", unexpected)
    cfg = replace(config(), search_backend="unknown-default")
    result = await web.get_web_searcher_specs(cfg)[0].handler({"query": "test", "backend": ["unknown-default", "serper"]})
    assert result["ok"] is False


@pytest.mark.anyio
async def test_malformed_rows_preserve_other_backend_results(monkeypatch):
    async def adapter(backend, *args, **kwargs):
        return [{"url": "https://example.com:bad" if backend == "serper" else "https://example.com/good"}]

    monkeypatch.setattr(web, "_search_backend_request", adapter)
    result = await web.get_web_searcher_specs(config())[0].handler({"query": "test", "backend": ["perplexity", "serper"]})
    assert result["data"]["status"] == "partial_success"
    assert len(result["data"]["web"]) == 1
    assert result["data"]["backend_results"][1]["status"] == "bad_response"


@pytest.mark.anyio
async def test_default_concurrency_is_ten(monkeypatch):
    original = web.gather_ordered

    async def gather(operations, **kwargs):
        assert kwargs["max_concurrency"] == 10
        return await original(operations, **kwargs)

    async def adapter(*args, **kwargs):
        return []

    monkeypatch.setattr(web, "gather_ordered", gather)
    monkeypatch.setattr(web, "_search_backend_request", adapter)
    result = await web.get_web_searcher_specs(config())[0].handler({"query": "test"})
    assert result["ok"]


def test_nested_key_does_not_inherit_legacy_key(monkeypatch):
    cfg = _to_config({"tools": {"web": {"search_backend": "serper", "api_key": "legacy", "backends": {"serper": {}}}}}).tools.web
    assert web._backend_config("serper", cfg).api_key is None
    assert web._backend_config("perplexity", cfg).api_key is None
    monkeypatch.setenv("TEST_WEB_KEY", "from-env")
    cfg = _to_config({"tools": {"web": {"backends": {"serper": {"api_key_env": "TEST_WEB_KEY"}}}}}).tools.web
    assert cfg.backends["serper"].api_key == "from-env"


@pytest.mark.anyio
async def test_backend_deadline_retains_completed_results(monkeypatch):
    async def handler(request):
        if request.url.host == "google.serper.dev":
            await anyio.sleep_forever()
        return httpx.Response(200, json={"results": []})

    monkeypatch.setattr(web, "_make_async_client", lambda cfg, **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    cfg = config()
    cfg = replace(cfg, backends={**cfg.backends, "serper": replace(cfg.backends["serper"], timeout_seconds=0.01)})
    result = await web.get_web_searcher_specs(cfg)[0].handler({"query": "test", "backend": ["perplexity", "serper"]})
    assert result["data"]["status"] == "partial_success"
    assert result["data"]["backend_results"][1]["status"] == "upstream_timeout"


@pytest.mark.anyio
async def test_iqs_auto_rejects_site_filter_before_http(monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("CNAuto does not support domains")

    monkeypatch.setattr(web, "_search_backend_request", unexpected)
    cfg = config()
    cfg = replace(cfg, backends={**cfg.backends, "aliyun_iqs": replace(cfg.backends["aliyun_iqs"], engine_type="CNAuto")})
    result = await web.get_web_searcher_specs(cfg)[0].handler({"query": "test", "include_domains": ["sec.gov"]})
    assert result["data"]["code"] == "unsupported_filter"
