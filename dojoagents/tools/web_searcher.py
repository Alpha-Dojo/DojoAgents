from __future__ import annotations

import html
import ipaddress
import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone, timedelta
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlparse

import httpx
import anyio

from dojoagents.utils.async_runtime import gather_ordered
from dojoagents.config.models import WebSearchBackendConfig

from dojoagents.config.models import WebToolsConfig
from dojoagents.tools.registry import ToolSpec
from dojoagents.logging import LOGGER

_SECRET_KEYS = {"api_key", "apikey", "token", "secret", "password", "sig", "signature"}
_BASE64_IMAGE_RE = re.compile(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
SearchBackendAdapter = Callable[[str, int, WebToolsConfig], Awaitable[list[dict[str, Any]]]]
ExtractBackendAdapter = Callable[[list[str], WebToolsConfig], Awaitable[list[dict[str, Any]]]]

_SEARCH_BACKENDS: dict[str, SearchBackendAdapter] = {}
_EXTRACT_BACKENDS: dict[str, ExtractBackendAdapter] = {}
_HTML_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DDGS_RESULT_RE = re.compile(
    r'<a[^>]*class="result__a"[^>]*href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a>.*?'
    r'(?:<a[^>]*class="result__snippet"[^>]*>(?P<snippet_a>.*?)</a>|'
    r'<div[^>]*class="result__snippet"[^>]*>(?P<snippet_div>.*?)</div>)?',
    re.IGNORECASE | re.DOTALL,
)


def _normalize_urls(args: dict[str, Any], *, max_urls: int) -> list[str]:
    raw_urls = args.get("urls")
    if raw_urls is None and args.get("url"):
        raw_urls = [args["url"]]
    if isinstance(raw_urls, str):
        urls = [raw_urls]
    else:
        urls = [str(item).strip() for item in list(raw_urls or [])]
    urls = [url for url in urls if url]
    if not urls:
        raise RuntimeError("web_extract requires at least one URL")
    if len(urls) > max_urls:
        raise RuntimeError(f"web_extract accepts at most {max_urls} URLs per call")
    return urls


def _assert_safe_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise RuntimeError(f"Blocked URL: unsupported scheme for {url}")
    host = parsed.hostname or ""
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise RuntimeError(f"Blocked URL: private host for {url}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        raise RuntimeError(f"Blocked URL: private address for {url}")
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if key.strip().lower() in _SECRET_KEYS:
            raise RuntimeError(f"Blocked URL: secret-like query parameter in {url}")


def _sanitize_search_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        sanitized.append(
            {
                **{key: row[key] for key in ("provider", "providers", "sources", "published_at", "last_updated", "snapshot_ts", "raw_date") if key in row},
                "title": str(row.get("title") or ""),
                "url": str(row.get("url") or ""),
                "description": str(row.get("description") or row.get("snippet") or ""),
                "position": int(row.get("position") or index),
            }
        )
    return sanitized


def _trim_content(text: str, cfg: WebToolsConfig) -> tuple[str, bool, str]:
    cleaned = _BASE64_IMAGE_RE.sub("[image omitted]", text)
    if len(cleaned) <= cfg.summary_threshold_chars:
        return cleaned, False, "none"
    clipped = cleaned[: cfg.max_summary_chars].rstrip()
    return clipped + "\n...[truncated]", True, "truncate"


def _default_user_agent() -> str:
    try:
        pkg_version = version("dojoagents")
    except PackageNotFoundError:
        pkg_version = "0.0.0"
    return f"DojoAgents/{pkg_version} (+https://github.com/Alpha-Dojo/DojoAgents)"


def _resolve_user_agent(cfg: WebToolsConfig) -> str:
    custom = (cfg.user_agent or "").strip()
    if custom:
        return custom
    return _default_user_agent()


def _make_async_client(cfg: WebToolsConfig, **kwargs: Any) -> httpx.AsyncClient:
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("User-Agent", _resolve_user_agent(cfg))
    return httpx.AsyncClient(timeout=kwargs.pop("timeout", 20.0), follow_redirects=kwargs.pop("follow_redirects", True), headers=headers, **kwargs)


def _resolve_search_base_url(cfg: WebToolsConfig) -> str:
    return (cfg.search_base_url or "https://html.duckduckgo.com").rstrip("/")


def _resolve_tavily_base_url(cfg: WebToolsConfig, *, kind: str) -> str:
    if kind == "search":
        return (cfg.search_base_url or "https://api.tavily.com").rstrip("/")
    return (cfg.extract_base_url or cfg.search_base_url or "https://api.tavily.com").rstrip("/")


def _require_web_api_key(cfg: WebToolsConfig) -> str:
    key = (cfg.api_key or "").strip()
    if key:
        return key
    raise RuntimeError("Web tools API key is not configured. Set tools.web.api_key or tools.web.api_key_env " "(for example TAVILY_API_KEY) in ~/.dojo/agents.yaml")


def _strip_html_to_text(raw: str) -> tuple[str, str]:
    title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.IGNORECASE | re.DOTALL)
    title = html.unescape(re.sub(r"\s+", " ", title_match.group(1)).strip()) if title_match else ""
    without_scripts = _HTML_SCRIPT_RE.sub(" ", raw)
    text = _HTML_TAG_RE.sub(" ", without_scripts)
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return title, text


async def _search_backend_request(
    backend: str,
    query: str,
    limit: int,
    cfg: WebToolsConfig,
    *,
    request: SearchRequest | None = None,
) -> list[dict[str, Any]]:
    if backend in _API_BACKENDS:
        return await _api_search(request or SearchRequest(backend, query, limit), cfg)
    adapter = _SEARCH_BACKENDS.get(backend)
    if adapter is None:
        raise RuntimeError(f"Web search backend '{backend}' is not available")
    provider = _backend_config(backend, cfg)
    effective = replace(cfg, api_key=provider.api_key, search_base_url=provider.base_url)
    with anyio.fail_after(provider.timeout_seconds):
        return await adapter(query, limit, effective)


async def _extract_backend_request(
    backend: str,
    urls: list[str],
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    adapter = _EXTRACT_BACKENDS.get(backend)
    if adapter is None:
        raise RuntimeError(f"Web extract backend '{backend}' is not available")
    return await adapter(urls, cfg)


def register_search_backend(name: str, adapter: SearchBackendAdapter) -> None:
    _SEARCH_BACKENDS[name] = adapter


def register_extract_backend(name: str, adapter: ExtractBackendAdapter) -> None:
    _EXTRACT_BACKENDS[name] = adapter


def _html_fragment_to_text(raw: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", raw))).strip()


async def _ddgs_search_adapter(
    query: str,
    limit: int,
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    async with _make_async_client(cfg) as client:
        response = await client.get(
            f"{_resolve_search_base_url(cfg)}/html/",
            params={"q": query},
        )
        response.raise_for_status()
        raw_html = response.text
        if response.status_code == 202 or "anomaly.js" in raw_html or "challenge-form" in raw_html:
            raise SearchFailure("anti_bot_challenge", "DuckDuckGo returned a challenge")
    rows: list[dict[str, Any]] = []
    for index, match in enumerate(_DDGS_RESULT_RE.finditer(raw_html), start=1):
        if index > limit:
            break
        snippet = match.group("snippet_a") or match.group("snippet_div") or ""
        rows.append(
            {
                "title": _html_fragment_to_text(match.group("title")),
                "url": html.unescape(match.group("url")),
                "description": _html_fragment_to_text(snippet),
                "position": index,
            }
        )
    return rows


register_search_backend("ddgs", _ddgs_search_adapter)


async def _parallel_search_adapter(
    query: str,
    limit: int,
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    # Anonymous access is opt-in through search_backend. Never downgrade an
    # explicitly configured credential to anonymous access on failure.
    headers = {}
    if cfg.api_key is not None or cfg.api_key_env:
        headers["Authorization"] = f"Bearer {_require_web_api_key(cfg)}"
    async with _make_async_client(cfg, headers=headers) as client:
        async with streamable_http_client(
            "https://mcp.parallel.ai/mcp", http_client=client
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()
                if not any(tool.name == "web_search" for tool in tools.tools):
                    raise RuntimeError("Parallel MCP does not expose web_search")
                result = await session.call_tool(
                    "web_search", {"objective": query, "search_queries": [query]}
                )

    if result.isError:
        detail = "\n".join(block.text for block in result.content if block.type == "text")
        raise RuntimeError(f"Parallel web search failed: {detail}")
    payload = result.structuredContent
    if payload is None:
        text = "\n".join(block.text for block in result.content if block.type == "text")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise RuntimeError("Parallel web search returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise RuntimeError("Parallel web search returned no results list")
    rows: list[dict[str, Any]] = []
    # The MCP tool has no limit argument. Apply DojoAgents' limit locally.
    for item in payload["results"][:max(1, min(int(limit), 20))]:
        if not isinstance(item, dict) or not isinstance(item.get("excerpts"), list):
            raise RuntimeError("Parallel web search returned an invalid result")
        rows.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "description": "\n".join(str(excerpt) for excerpt in item["excerpts"]),
            }
        )
    return rows


register_search_backend("parallel", _parallel_search_adapter)


async def _fetch_extract_adapter(
    urls: list[str],
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    async with _make_async_client(cfg) as client:
        for url in urls:
            try:
                response = await client.get(url)
                response.raise_for_status()
                title, content = _strip_html_to_text(response.text)
                results.append(
                    {
                        "url": url,
                        "title": title,
                        "content": content,
                        "error": None,
                    }
                )
            except Exception as e:
                results.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "error": str(e),
                    }
                )
    return results


register_extract_backend("fetch", _fetch_extract_adapter)


async def _tavily_search_adapter(
    query: str,
    limit: int,
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    api_key = _require_web_api_key(cfg)
    base_url = _resolve_tavily_base_url(cfg, kind="search")
    async with _make_async_client(
        cfg,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    ) as client:
        response = await client.post(
            f"{base_url}/search",
            json={
                "query": query,
                "max_results": max(1, min(int(limit), 20)),
                "include_answer": False,
                "include_images": False,
                "include_raw_content": False,
            },
        )
        response.raise_for_status()
        payload = response.json()
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(list(payload.get("results") or []), start=1):
        if index > limit:
            break
        rows.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "description": str(item.get("content") or item.get("snippet") or ""),
                "position": index,
            }
        )
    return rows


register_search_backend("tavily", _tavily_search_adapter)


async def _tavily_extract_adapter(
    urls: list[str],
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    api_key = _require_web_api_key(cfg)
    base_url = _resolve_tavily_base_url(cfg, kind="extract")
    async with _make_async_client(
        cfg,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    ) as client:
        response = await client.post(
            f"{base_url}/extract",
            json={"urls": urls, "include_images": False},
        )
        response.raise_for_status()
        payload = response.json()

    by_url: dict[str, dict[str, Any]] = {}
    for item in list(payload.get("results") or []):
        url = str(item.get("url") or "")
        if not url:
            continue
        by_url[url] = {
            "url": url,
            "title": str(item.get("title") or ""),
            "content": str(item.get("raw_content") or item.get("content") or ""),
            "error": None,
        }
    for item in list(payload.get("failed_results") or []):
        url = str(item.get("url") or "")
        if not url:
            continue
        by_url[url] = {
            "url": url,
            "title": "",
            "content": "",
            "error": str(item.get("error") or "extract failed"),
        }

    results: list[dict[str, Any]] = []
    for url in urls:
        if url in by_url:
            results.append(by_url[url])
        else:
            results.append({"url": url, "title": "", "content": "", "error": "no extract result"})
    return results


register_extract_backend("tavily", _tavily_extract_adapter)


def _resolve_serply_base_url(cfg: WebToolsConfig) -> str:
    return (cfg.search_base_url or "https://api.serply.io").rstrip("/")


async def _serply_search_adapter(
    query: str,
    limit: int,
    cfg: WebToolsConfig,
) -> list[dict[str, Any]]:
    api_key = _require_web_api_key(cfg)
    base_url = _resolve_serply_base_url(cfg)
    async with _make_async_client(
        cfg,
        headers={"X-Api-Key": api_key, "Accept": "application/json"},
    ) as client:
        response = await client.get(
            f"{base_url}/v1/search",
            params={"q": query, "num": max(1, min(int(limit), 10))},
        )
        response.raise_for_status()
        payload = response.json()
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(list(payload.get("results") or []), start=1):
        if index > limit:
            break
        rows.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("link") or item.get("url") or ""),
                "description": str(item.get("description") or ""),
                "position": index,
            }
        )
    return rows


register_search_backend("serply", _serply_search_adapter)


def get_web_searcher_specs(cfg: WebToolsConfig) -> list[ToolSpec]:
    async def web_search(args: dict[str, Any]) -> dict[str, Any]:
        return await _run_search(args, cfg)

    async def web_extract(args: dict[str, Any]) -> dict[str, Any]:
        backend = cfg.extract_backend
        if not backend:
            raise RuntimeError("web_extract backend is not configured")
        urls = _normalize_urls(args, max_urls=cfg.max_extract_urls)
        for url in urls:
            _assert_safe_url(url)
        rows = await _extract_backend_request(backend, urls, cfg)
        truncated = False
        processing_applied = "none"
        results: list[dict[str, Any]] = []
        by_url = {str(row.get("url") or ""): row for row in rows}
        for url in urls:
            row = by_url.get(url, {})
            content = str(row.get("content") or "")
            error = str(row.get("error") or "").strip() or None
            if not error and not content.strip():
                error = "No readable page content returned" if row else "No extraction result returned"
            trimmed, was_truncated, applied = _trim_content(content, cfg)
            truncated = truncated or was_truncated
            if applied != "none":
                processing_applied = applied
            results.append(
                {
                    "url": url,
                    "title": str(row.get("title") or ""),
                    "content": trimmed,
                    "error": error,
                }
            )
        succeeded = sum(result["error"] is None for result in results)
        status = "success" if succeeded == len(results) else "partial_success" if succeeded else "failed"
        payload = {"success": bool(succeeded), "status": status, "results": results}
        serialized = json.dumps(payload, ensure_ascii=False)
        return {
            "ok": bool(succeeded),
            "error": "" if succeeded else serialized,
            "content": serialized,
            "data": payload,
            "truncated": truncated,
            "metadata": {"backend": backend, "processing_applied": processing_applied},
        }

    available = _available_backends(cfg)
    backend_schema = {"type": "string", **({"enum": available} if available else {})}
    return [
        ToolSpec(
            name="web_search",
            description=(
                "Search the web and return metadata rows only. Use event/entity/topic keywords; "
                "do not add a year unless the user specified one. Use web_extract when full page "
                "content is needed. " + _backend_description(cfg)
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5, "description": "Maximum results per backend."},
                    "backend": {
                        "description": "One backend name or an array searched concurrently (max_concurrency=10). Omit for configured default.",
                        "anyOf": [backend_schema, {"type": "array", "items": backend_schema, "minItems": 1, "maxItems": 6}],
                    },
                    **{key: {"type": "string", "description": "YYYY-MM-DD publication filter; incompatible with snapshot_as_of."} for key in ("after_date", "before_date")},
                    "snapshot_as_of": {
                        "type": "string",
                        "description": "Perplexity only: timezone-aware RFC3339 snapshot cutoff within 365 days; cannot combine with publication filters.",
                    },
                    "include_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "exclude_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "tbs": {
                        "type": "string",
                        "description": "Serper only: Google time filter, mutually exclusive with date filters. Custom intervals require account verification.",
                    },
                },
                "required": ["query"],
            },
            handler=web_search,
        ),
        ToolSpec(
            name="web_extract",
            description="Fetch and normalize page content for one or more public URLs after search.",
            parameters={
                "type": "object",
                "properties": {
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "url": {"type": "string"},
                },
            },
            handler=web_extract,
        ),
    ]


_API_BACKENDS = {
    "aliyun_iqs": "https://cloud-iqs.aliyuncs.com/search/unified",
    "perplexity": "https://api.perplexity.ai/search",
    "serper": "https://google.serper.dev/search",
}


@dataclass(frozen=True)
class SearchRequest:
    backend: str
    query: str
    limit: int
    after_date: str | None = None
    before_date: str | None = None
    snapshot_as_of: str | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    tbs: str | None = None


class SearchFailure(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _backend_config(backend: str, cfg: WebToolsConfig) -> WebSearchBackendConfig:
    if backend in cfg.backends:
        return cfg.backends[backend]
    if backend == cfg.search_backend:
        return WebSearchBackendConfig(api_key=cfg.api_key, base_url=cfg.search_base_url)
    return WebSearchBackendConfig()


def _available_backends(cfg: WebToolsConfig) -> list[str]:
    return [name for name in dict.fromkeys([*_SEARCH_BACKENDS, *_API_BACKENDS]) if name not in {"tavily", "serply", *_API_BACKENDS} or _backend_config(name, cfg).api_key]


def _backend_description(cfg: WebToolsConfig) -> str:
    engine = _backend_config("aliyun_iqs", cfg).engine_type or "CNLiteBasic"
    return (
        f"Available backends: {', '.join(_available_backends(cfg)) or 'none'}. Default: {cfg.search_backend or 'not configured'}. "
        f"aliyun_iqs: Chinese/A-share/HK research, engine={engine}; CNAuto/Generic/GenericAdvanced do not support domain filters; GlobalAdvanced does not support filters. "
        "perplexity: global/English research, dates and snapshot_as_of (mutually exclusive); missing dates remain unknown. "
        "serper: exact codes, site:, filetype:pdf and tbs (custom date intervals need account verification). "
        "ddgs/tavily/serply: legacy search without advanced filters. Names missing from available list need credentials or registration. "
        'Example backend=["aliyun_iqs","perplexity","serper"] searches concurrently, max_concurrency=10; each provider incurs its own request. '
        "limit is per backend. Unsupported filters fail before HTTP. Snapshot search followed by live web_extract is not end-to-end historical evidence."
    )


def _search_requests(args: dict[str, Any], cfg: WebToolsConfig) -> list[SearchRequest]:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise SearchFailure("invalid_arguments", "web_search requires a non-empty query")
    query = query.strip()
    limit = args.get("limit", 5)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise SearchFailure("invalid_arguments", "limit must be an integer from 1 to 50")
    selected = args.get("backend", cfg.search_backend)
    if selected is None:
        raise SearchFailure("not_configured", "web_search backend is not configured")
    names = [selected] if isinstance(selected, str) else selected
    if not isinstance(names, list) or not 1 <= len(names) <= 6 or any(not isinstance(x, str) or not x.strip() for x in names):
        raise SearchFailure("invalid_arguments", "backend requires a name or 1-6 names")
    filters = {}
    for key in ("after_date", "before_date"):
        value = args.get(key)
        if value is not None:
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise SearchFailure("invalid_arguments", f"{key} requires YYYY-MM-DD")
            date.fromisoformat(value)
            filters[key] = value
    if filters.get("after_date", "") > filters.get("before_date", "9999-12-31"):
        raise SearchFailure("invalid_arguments", "after_date must not exceed before_date")
    snapshot = args.get("snapshot_as_of")
    if snapshot is not None:
        if not isinstance(snapshot, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", snapshot):
            raise SearchFailure("invalid_arguments", "snapshot_as_of requires RFC3339")
        stamp = datetime.fromisoformat(snapshot.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if stamp.tzinfo is None or not now - timedelta(days=365) <= stamp <= now or filters:
            raise SearchFailure("unsupported_filter", "snapshot_as_of requires a past timezone-aware cutoff within 365 days and no date filters")
        filters["snapshot_as_of"] = snapshot
    for key in ("include_domains", "exclude_domains"):
        domains = args.get(key, [])
        if (
            not isinstance(domains, list)
            or len(domains) > 20
            or any(not isinstance(x, str) or not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}", x) for x in domains)
        ):
            raise SearchFailure("invalid_arguments", f"{key} requires up to 20 bare domains")
        filters[key] = tuple(dict.fromkeys(x.lower() for x in domains))
    if set(filters["include_domains"]) & set(filters["exclude_domains"]):
        raise SearchFailure("invalid_arguments", "Domain filters overlap")
    tbs = args.get("tbs")
    if tbs is not None:
        if not isinstance(tbs, str) or not tbs.strip() or filters.get("after_date") or filters.get("before_date"):
            raise SearchFailure("invalid_arguments", "tbs requires a non-empty string and no date filters")
        filters["tbs"] = tbs
    requests = []
    for name in dict.fromkeys(names):
        if name not in _SEARCH_BACKENDS and name not in _API_BACKENDS:
            raise SearchFailure("not_configured", f"Web search backend '{name}' is not available")
        provider = _backend_config(name, cfg)
        if name in {"tavily", "serply", *_API_BACKENDS} and not provider.api_key:
            raise SearchFailure("not_configured", f"{name} API key is not configured; set tools.web.backends.{name}.api_key_env")
        active = {k for k, v in filters.items() if v}
        engine = provider.engine_type or "CNLiteBasic"
        unsupported = (name not in _API_BACKENDS and active) or (snapshot and name != "perplexity") or (tbs and name != "serper")
        unsupported = unsupported or (
            name == "aliyun_iqs"
            and ((engine in {"CNAuto", "Generic", "GenericAdvanced"} and (filters["include_domains"] or filters["exclude_domains"])) or (engine == "GlobalAdvanced" and active))
        )
        if unsupported:
            raise SearchFailure("unsupported_filter", f"{name} does not support the requested filter combination")
        if (name == "aliyun_iqs" and len(query) > 500) or (name == "perplexity" and len(query.encode("utf-8")) > 8192):
            raise SearchFailure("invalid_arguments", f"Query exceeds {name} length limit")
        requests.append(SearchRequest(name, query, limit, **filters))
    return requests


def _effective_limit(request: SearchRequest, cfg: WebToolsConfig) -> int:
    provider = _backend_config(request.backend, cfg)
    maximum = 50
    if request.backend in {"serper", "serply"} or (request.backend == "aliyun_iqs" and provider.engine_type in {"CNAuto", "Generic", "GlobalAdvanced"}):
        maximum = 10
    elif request.backend in {"perplexity", "tavily"}:
        maximum = 20
    return min(request.limit, maximum)


async def _api_search(request: SearchRequest, cfg: WebToolsConfig) -> list[dict[str, Any]]:
    name = request.backend
    provider = _backend_config(name, cfg)
    limit = _effective_limit(request, cfg)
    headers = {"X-API-KEY": provider.api_key} if name == "serper" else {"Authorization": f"Bearer {provider.api_key}"}
    if name == "aliyun_iqs":
        advanced = {"numResults": str(limit)}
        for source, target in [("after_date", "startPublishedDate"), ("before_date", "endPublishedDate")]:
            if value := getattr(request, source):
                advanced[target] = value
        for source, target in [("include_domains", "includeSites"), ("exclude_domains", "excludeSites")]:
            if value := getattr(request, source):
                advanced[target] = ",".join(value)
        body = {
            "query": request.query,
            "engineType": provider.engine_type or "CNLiteBasic",
            "advancedParams": advanced,
            "contents": {"mainText": False, "markdownText": False, "summary": False},
        }
        field = "pageItems"
    elif name == "perplexity":
        body = {"query": request.query, "max_results": limit, "search_type": provider.search_type or "fast", "max_tokens_per_page": 512}
        for source, target in [("after_date", "search_after_date_filter"), ("before_date", "search_before_date_filter")]:
            if value := getattr(request, source):
                body[target] = date.fromisoformat(value).strftime("%m/%d/%Y")
        if request.snapshot_as_of:
            body["snapshot_as_of"] = request.snapshot_as_of
        if request.include_domains or request.exclude_domains:
            body["search_domain_filter"] = [*request.include_domains, *("-" + x for x in request.exclude_domains)]
        field = "results"
    else:
        query = request.query
        if request.include_domains:
            query += " (" + " OR ".join("site:" + x for x in request.include_domains) + ")"
        query += "".join(" -site:" + x for x in request.exclude_domains)
        body = {"q": query, "num": limit}
        if request.tbs:
            body["tbs"] = request.tbs
        elif request.after_date or request.before_date:
            parts = ["cdr:1"]
            for source, target in [("after_date", "cd_min"), ("before_date", "cd_max")]:
                if value := getattr(request, source):
                    parts.append(target + ":" + date.fromisoformat(value).strftime("%m/%d/%Y"))
            body["tbs"] = ",".join(parts)
        field = "organic"
    with anyio.fail_after(provider.timeout_seconds):
        async with _make_async_client(cfg, headers=headers, timeout=provider.timeout_seconds, follow_redirects=False) as client:
            response = await client.post(provider.base_url or _API_BACKENDS[name], json=body)
            response.raise_for_status()
            payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
        raise SearchFailure("bad_response", f"{name} returned an invalid search response")
    rows = []
    for index, item in enumerate(payload[field][:limit], 1):
        if not isinstance(item, dict) or not isinstance(item.get("url", item.get("link")), str):
            raise SearchFailure("bad_response", f"{name} returned an invalid search row")
        raw_date = item.get("publishedTime") if name == "aliyun_iqs" else item.get("date")
        published = None
        if isinstance(raw_date, str):
            try:
                datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                published = raw_date
            except ValueError:
                pass
        rows.append(
            {
                "title": item.get("title", ""),
                "url": item.get("url") or item.get("link"),
                "description": item.get("snippet", ""),
                "position": index,
                "published_at": published,
                "raw_date": raw_date,
                "last_updated": item.get("last_updated"),
                "snapshot_ts": item.get("snapshot_ts"),
            }
        )
    return rows


def _failure_code(exc: Exception) -> str:
    if isinstance(exc, SearchFailure):
        return exc.code
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "upstream_timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return {401: "authentication_failed", 403: "authentication_failed", 429: "rate_limited"}.get(code, "upstream_unavailable")
    if isinstance(exc, (ValueError, TypeError)):
        return "bad_response"
    return "upstream_unavailable"


async def _run_search(args: dict[str, Any], cfg: WebToolsConfig) -> dict[str, Any]:
    try:
        requests = _search_requests(args, cfg)
    except (ValueError, TypeError) as exc:
        payload = {"success": False, "status": "failed", "web": [], "backend_results": [], "code": getattr(exc, "code", "invalid_arguments")}
        return {"ok": False, "content": json.dumps(payload), "data": payload, "error": str(exc)}

    async def run_one(request: SearchRequest):
        # Keep the legacy dispatch call shape for hosts registering old adapters.
        kwargs = {"request": request} if request.backend in _API_BACKENDS else {}
        rows = await _search_backend_request(request.backend, request.query, request.limit, cfg, **kwargs)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SearchFailure("bad_response", "Invalid search rows")
        rows = _sanitize_search_rows(rows[: _effective_limit(request, cfg)])
        for row in rows:
            parsed = urlparse(row["url"])
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise SearchFailure("bad_response", "Invalid result URL")
            parsed.port  # Validate ports inside the per-backend failure boundary.
        return rows

    results = await gather_ordered([lambda request=request: run_one(request) for request in requests], max_concurrency=10, return_exceptions=True)
    merged = {}
    states = []
    completed = 0
    for request, result in zip(requests, results):
        state = {"backend": request.backend, "effective_limit": _effective_limit(request, cfg), "count": 0}
        if isinstance(result, Exception):
            state["status"] = _failure_code(result)
            # HTTP exceptions can include credential-bearing URLs; expose only codes.
            state["message"] = str(result) if isinstance(result, SearchFailure) else state["status"]
            if isinstance(result, httpx.HTTPStatusError):
                state["http_status"] = result.response.status_code
                state["message"] += f" (HTTP {result.response.status_code})"
            LOGGER.warning("Web search backend %s failed: %s", request.backend, state["status"])
        else:
            completed += 1
            state.update(status="success" if result else "empty_results", count=len(result))
            for row in _sanitize_search_rows(result):
                parsed = urlparse(row["url"])
                host = parsed.hostname or ""
                if ":" in host:
                    host = "[" + host + "]"
                port = parsed.port
                if port and (parsed.scheme, port) not in {("http", 80), ("https", 443)}:
                    host += ":" + str(port)
                key = parsed._replace(scheme=parsed.scheme.lower(), netloc=host.lower()).geturl()
                source = {"provider": request.backend, "position": row["position"], **{k: row.get(k) for k in ("published_at", "last_updated", "snapshot_ts")}}
                if key not in merged:
                    merged[key] = {**row, "position": len(merged) + 1, "provider": request.backend, "providers": [], "sources": []}
                if request.backend not in merged[key]["providers"]:
                    merged[key]["providers"].append(request.backend)
                merged[key]["sources"].append(source)
        states.append(state)
    status = "failed" if not completed else "partial_success" if completed < len(requests) else "success" if merged else "empty_results"
    payload = {"success": bool(completed), "query": requests[0].query, "status": status, "web": list(merged.values()), "backend_results": states}
    if requests[0].snapshot_as_of:
        payload["snapshot_as_of"] = requests[0].snapshot_as_of
    metadata = {"processing_applied": "metadata_only", "backends": [r.backend for r in requests]}
    if len(requests) == 1:
        metadata["backend"] = requests[0].backend
    serialized = json.dumps(payload, ensure_ascii=False)
    return {
        "ok": bool(completed),
        "content": serialized,
        "data": payload,
        "metadata": metadata,
        "error": "" if completed else "; ".join(f"{s['backend']}: {s.get('message', s['status'])}" for s in states),
    }
