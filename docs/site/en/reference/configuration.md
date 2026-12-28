# Configuration

Configuration is based on `dojoagents/config/loader.py::ConfigStore` and `dojoagents/config/models.py::AgentsConfig`. The default file is:

```text
~/.dojo/agents.yaml
```

Runtime code reads typed config through `ConfigStore.snapshot()`. The dashboard config API updates user config through `ConfigStore.raw()`, deep merge, and `ConfigStore.save_raw()`. External exposure must use `ConfigStore.redacted()`.

For OpenAI-compatible providers (including Qwen), `max_retries` is a nonnegative integer and defaults to `5`: up to five retries after the initial request, or six attempts total. Set it to `0` to disable retries. Chat and context compression use this value. DojoAgents owns the provider retry loop and fixes the OpenAI SDK retry count at zero to avoid multiplying retries. Connection errors, request timeouts and HTTP 408/409/429/5xx are retryable; an upstream `x-should-retry` header can explicitly allow or forbid retries. Exponential backoff starts at 0.5 seconds, caps at 8 seconds and adds jitter. Valid `retry-after-ms`/`Retry-After` values (seconds or HTTP dates) are honored up to 60 seconds. Longer delays stop automatic retries with the original exception and `retry_after_exceeds_limit`, rather than retrying early. A stream is never restarted after its response opens. This setting does not replay the whole Agent or create another scheduled Run. Native Gemini uses a separate HTTP implementation.

Each HTTP request has a separate `call_id`. The `llm_request_attempt`, `llm_request_retry`, `llm_request_response` and `llm_request_end` events report attempt counts, error types, HTTP status, backoff, elapsed time and the final outcome. A response event means a response was received; `end.outcome` reports success, failure or cancellation. Logs omit messages, tool arguments, credentials and error response bodies. Hosts may collect metrics through the optional `on_llm_request(LLMRequestEvent)` telemetry callback, independently of the log level; existing hooks need not implement it. Cancellation is never retried, and clients are closed on completion.

## Example

Provider-specific settings go under `llm_provider.providers.<name>.options`. The Gemini adapter always reads streams from Google Gemini and Vertex AI endpoints as deltas. For a custom endpoint, set `options.stream_format` to `delta` if it forwards Gemini chunks as received, or to `snapshot` if it sends cumulative parts. Custom endpoints without this setting use `generateContent` to return a complete response.

OpenAI-compatible providers accept `connect_timeout` in seconds as a finite positive number. It overrides only connection establishment; omitting it preserves the SDK default. Chat, context compression and Strands clients share this setting, while read/write/pool timeouts and retry counts retain their existing values.

```yaml
version: 1

llm_provider:
  default: openai
  providers:
    openai:
      author: openai
      model: gpt-4.1
      models:
        - gpt-4.1
        - gpt-4o
      base_url: https://api.openai.com/v1
      api_key_env: OPENAI_API_KEY
      extra_headers:
        X-Tenant-ID: ${OPENAI_TENANT_ID}
        X-Request-Source: dojoagents
      context_window: 128000
      max_retries: 5

agent:
  max_iterations: 100
  max_tool_workers: 4
  lazy_skills: true
  enable_skill_cache: true
  enable_guardrails: true
  enable_think_scrubbing: true
  enable_context_compression: true
  compression_threshold_ratio: 0.8
  default_context_window: 32768
  default_skills:
    - dojo-quant-analyst

tools:
  sandbox:
    allowed_roots:
      - ${PWD}
      - /tmp
    allow_network: false
    allowed_commands: []
    timeout_seconds: 120
  web:
    search_backend: ddgs
    extract_backend: fetch
    # Built-in tavily / serply search needs api_key or api_key_env; see below for new backends
    # api_key_env: TAVILY_API_KEY
    max_extract_urls: 5
    max_content_bytes: 2000000
  execute_code:
    preload_packages:
      - pandas
      - numpy
      - json
  artifacts:
    pointer_tools:
      - search_company_ticker
      - search_sector_taxonomy
      - get_taxonomy_tree
      - get_market_overview
      - get_sector_movers
      - screen_market_stocks
      - filter_sector_constituents
      - get_sector_return_curve
      - get_sector_attribution_factors
      - get_ticker_realtime_quote
      - get_ticker_financials
      - get_ticker_news_and_events
      - get_ticker_price_trends
      - portfolio_read_list
      - portfolio_read_search
      - portfolio_read_detail

# Pointer replacement applies only to the listed tools when their result content
# reaches 5000 characters. The list is frozen when an Agent starts; omitted means
# no tool result is replaced. A pointer includes a bounded data_preview and call_id.

skills:
  dir: ~/.dojo/skills
  generated_skill_dir: ~/.dojo/skills/generated
  external_dirs: []
  disabled: []
  read_claude_skills: false

dojosdk:
  offline:
    cache_dir: ~/.cache/huggingface/hub
    backend: auto
    startup_paths:
      - /api/qdata/v1/stock/kline
      - /api/qdata/v1/sector/info

dashboard:
  host: 127.0.0.1
  port: 8765
  profiler:
    enabled: false
  financial:
    dashboard_data_root: ~/.dojo/dashboard-data
    stock_quote_refresh_seconds: 15
    constituent_kline_max_concurrent: 8

gateway:
  enabled: true
  hooks: {}

sessions:
  enabled: true
  provider: dojo_repository
  root: ~/.dojo/agents/strands_sessions
  agent_id: dojo-agent
  persist_openai_history: true
  sync_memory: true
  export_default_dir: ~/Desktop/dojo-chat-export
```

## Sections

| Section | Model | Purpose |
| --- | --- | --- |
| `llm_provider` | `LLMConfig` | Default model provider and provider definitions |
| `agent` | `AgentConfig` | Agent loop limits, concurrency, guardrails, context compression, default skills |
| `tools.sandbox` | `SandboxConfig` | Allowed paths, commands, networking, and timeout for terminal/code tools |
| `tools.web` | `WebToolsConfig` | Web search/extract backend and size/summary limits |
| `memory` | `MemoryConfig` | Memory provider and generated skill directory |
| `skills` | `SkillsConfig` | User skill directories, external dirs, disabled skills, Claude skill import |
| `scheduler` | `SchedulerConfig` | Scheduled job switch, timezone, and job store |
| `gateway` | `GatewayConfig` | Chat gateway switch and platform hook configuration |
| `dashboard` | `DashboardConfig` | Dashboard host/port, profiler, and financial data settings |
| `dojo_extensions` | `DojoExtensionsConfig` | First-class Dojo extension list |
| `logging` | `LoggingConfig` | Log level, format, and date format |
| `mcp_servers` | `dict` | MCP server configuration |
| `dojosdk` | `DojoSDKConfig` | DojoSDK base URL, API key, timeout, retries |
| `multi_agent` | `MultiAgentConfig` | Multi-agent switch, worker count, default agents |
| `planning` | `PlanConfig` | Planning tools, auto-plan threshold, plan store, max steps |
| `sessions` | `SessionsConfig` | Runtime session storage, restore, memory sync, export directory |

## Secrets

API keys can be configured in two ways:

- `api_key_env`: recommended; reads from an environment variable.
- `api_key`: direct config file value; only suitable for local private environments.

Dashboard and API responses must expose config through `ConfigStore.redacted()`. Provider keys, DojoSDK keys, and gateway tokens must not be returned to the frontend in plaintext.

Each provider may define `extra_headers` as a mapping of HTTP header names to
string values. DojoAgents attaches these headers to that provider's chat and
provider metadata requests. Environment placeholders are supported in header
values. All `extra_headers` values are masked in Dashboard/API config responses,
so secrets such as proxy authorization tokens are not exposed.

Each provider may define multiple candidate models with `models`. `model`
remains the provider default for backward compatibility. If `model` is
omitted, the first `models` item becomes the default. Chat clients select a
candidate with the ID returned by `GET /api/v1/models`, for example
`openai:gpt-4o`; the legacy provider name `openai` still selects that
provider's default.

## Parallel web search (opt-in)

The default remains keyless `ddgs` search with `fetch` extraction. To use
[Parallel's Unified MCP server](https://docs.parallel.ai/integrations/mcp)
for the existing `web_search` tool, merge this into `~/.dojo/agents.yaml`:

```yaml
tools:
  web:
    search_backend: parallel
    extract_backend: fetch
```

Try `web_search` with `query: "AnyIO structured concurrency task groups"`.
Parallel returns source URLs and excerpts in the usual metadata rows. It uses
`https://mcp.parallel.ai/mcp` with anonymous, rate-limited access and the server's
default Fast mode. No API key or additional dependency is required. The tool's
`limit` is applied locally to the returned results.

If `tools.web.api_key` or `api_key_env` is configured, that credential is used;
a missing environment key or rejected credential fails without an anonymous
retry. Remove credentials from a previous provider when choosing anonymous
Parallel access. Errors do not trigger another search provider. Selecting
Parallel does not change `extract_backend`, disabled search settings, or tool
permissions. `search_base_url` is not used by this fixed MCP endpoint.
`tools.web.user_agent` overrides the project User-Agent for all MCP requests
and the existing page-fetch adapter.

## Update Rules

- Typed runtime reads: `ConfigStore.snapshot()`.
- User updates: `ConfigStore.raw()` + `_deep_merge()` + `ConfigStore.save_raw()`.
- New config fields must update:
  - `dojoagents/config/models.py`
  - `dojoagents/config/loader.py::_to_config()`
  - focused tests
  - this page in both languages

Do not add a second YAML parser, environment expansion layer, config singleton, or default config path.

## Code Anchors

- `dojoagents/config/models.py`
- `dojoagents/config/loader.py`
- `dojoagents/dashboard/server.py`
- `tests/test_config_multi_agent_plan.py`
- `tests/test_core_contracts.py`


## Multiple Web Search backends

`web_search.backend` accepts one name or an array. Arrays search the same query concurrently with `max_concurrency=10`; `limit` applies per backend. Omit backend to use `search_backend`. New backends are `aliyun_iqs`, `perplexity`, and `serper`; legacy backends remain supported.

```yaml
tools:
  web:
    search_backend: aliyun_iqs
    backends:
      aliyun_iqs:
        api_key_env: ALIYUN_IQS_API_KEY
        engine_type: CNLiteBasic
        timeout_seconds: 20
      perplexity:
        api_key_env: PERPLEXITY_API_KEY
        search_type: fast
      serper:
        api_key_env: SERPER_API_KEY
```

Each provider uses independent credentials. Restart the runtime after configuration changes: descriptions and available backend enums are generated at construction. A legacy top-level key is used only for the default legacy configuration, never shared across providers. Extraction configuration is unchanged. Configure independent keys in YAML; the settings UI selects the default backend.

Filters: `after_date/before_date` use YYYY-MM-DD; `include_domains/exclude_domains` accept bare domains. IQS CNAuto does not support domain filters. Perplexity-only `snapshot_as_of` requires a timezone and a cutoff within the past 365 days, mutually exclusive with publication filters. Serper-only `tbs` cannot combine with publication dates; custom intervals require account verification. Unsupported combinations fail before any HTTP requests.


DojoSDK backend precedence: non-empty `DOJO_DATA_BACKEND` environment variable > YAML `dojosdk.offline.backend` > `auto`. Supported values are `auto`, `huggingface`, and `modelscope`. Overrides apply at runtime without rewriting YAML; restart the service after changes.
