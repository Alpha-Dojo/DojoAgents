# 配置

配置系统以 `dojoagents/config/loader.py::ConfigStore` 和 `dojoagents/config/models.py::AgentsConfig` 为准。默认配置文件是：

```text
~/.dojo/agents.yaml
```

运行时通过 `ConfigStore.snapshot()` 读取 typed config；Dashboard 配置 API 通过 `ConfigStore.raw()`、deep merge 和 `ConfigStore.save_raw()` 更新用户配置；对外展示必须使用 `ConfigStore.redacted()`。

OpenAI 兼容供应商（含 Qwen）的 `max_retries` 必须是非负整数，默认 `5`：首次请求失败后最多重试 5 次，共 6 次请求；设为 `0` 关闭重试。Chat 与上下文压缩共用此值。重试由 DojoAgents provider 控制，OpenAI SDK 内部重试固定为 0，避免两层相乘。连接错误、请求超时和 HTTP 408/409/429/5xx 可以重试；上游 `x-should-retry` 可显式允许或禁止重试。指数退避从 0.5 秒开始、上限 8 秒并附加抖动；有效 `retry-after-ms`/`Retry-After`（秒数或 HTTP 日期）最多等待 60 秒，超过时直接返回原异常并记录 `retry_after_exceeds_limit`，不提前重试。流式响应建立后断流不会自动重发。此配置不会重放整个 Agent 或创建新的定时 Run。原生 Gemini 使用独立的 HTTP 实现。

每个 HTTP 请求使用独立 `call_id`，通过 `llm_request_attempt`、`llm_request_retry`、`llm_request_response` 和 `llm_request_end` 记录尝试次数、错误类型、HTTP 状态、退避、耗时及最终结果；`response` 只表示收到响应，`end.outcome` 才表示成功/失败/取消。日志不包含消息、工具参数、密钥或错误响应体。宿主可通过可选 telemetry 回调 `on_llm_request(LLMRequestEvent)` 收集指标；该回调不受日志级别控制，旧 telemetry hook 无需实现它。取消不会重试，客户端在结束时关闭。

## 示例

供应商专用设置放在 `llm_provider.providers.<name>.options` 下。Gemini 适配器始终按增量解析 Google Gemini 和 Vertex AI 官方端点的流式响应。自定义端点可通过 `options.stream_format` 选择合并方式，透传 Gemini 分片时设为 `delta`，返回累计分片时设为 `snapshot`。自定义端点省略该设置时，通过 `generateContent` 返回完整响应。

OpenAI 兼容供应商可设置 `connect_timeout`（秒，有限正数）仅覆盖建立连接阶段的超时；省略时沿用 SDK 默认值。Chat、上下文压缩及 Strands 客户端共用此配置，读取/写入/连接池等待超时与重试次数保持原设置。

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
    # 内置付费搜索后端 tavily / serply 使用 api_key 或 api_key_env；新后端配置见下文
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

# 仅名单内工具的结果正文达到 5000 字符时才替换为 pointer；Agent 启动时锁定名单。
# 不配置即不替换。pointer 包含有界 data_preview 与完整 call_id。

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

## 字段分组

| 配置段 | 模型 | 用途 |
| --- | --- | --- |
| `llm_provider` | `LLMConfig` | 默认模型 provider 和 provider 列表 |
| `agent` | `AgentConfig` | Agent loop 限制、并发、guardrails、上下文压缩和默认技能 |
| `tools.sandbox` | `SandboxConfig` | terminal/code 工具允许的路径、命令、网络和超时 |
| `tools.web` | `WebToolsConfig` | Web search/extract 后端、大小限制和摘要阈值 |
| `memory` | `MemoryConfig` | memory provider 和生成技能目录 |
| `skills` | `SkillsConfig` | 用户 skill 目录、外部目录、禁用列表和 Claude skill 读取开关 |
| `scheduler` | `SchedulerConfig` | 计划任务开关、时区和 job store |
| `gateway` | `GatewayConfig` | chat gateway 开关和平台 hook 配置 |
| `dashboard` | `DashboardConfig` | Dashboard 监听地址、profiler 和金融数据配置 |
| `dojo_extensions` | `DojoExtensionsConfig` | 第一类 Dojo extension 列表 |
| `logging` | `LoggingConfig` | 日志级别、格式和时间格式 |
| `mcp_servers` | `dict` | MCP server 配置 |
| `dojosdk` | `DojoSDKConfig` | DojoSDK base URL、API key、timeout 和重试 |
| `multi_agent` | `MultiAgentConfig` | 多智能体开关、worker 数和默认 agent 定义 |
| `planning` | `PlanConfig` | plan 工具开关、自动规划阈值、plan store 和最大 step |
| `sessions` | `SessionsConfig` | runtime session 存储、恢复、memory 同步和导出目录 |

## 敏感字段

API key 可以通过两种方式配置：

- `api_key_env`：推荐方式，从环境变量读取。
- `api_key`：直接写入配置文件，仅适合本地私有环境。

Dashboard 和 API 对外展示配置时必须使用 `ConfigStore.redacted()`。不要把 provider key、DojoSDK key 或 gateway token 原样返回给前端。

每个 provider 可以通过 `extra_headers` 配置 HTTP header 名称到字符串值的映射。
DojoAgents 会把这些 header 添加到该 provider 的聊天请求和 provider 元数据请求中。
Header 值支持环境变量占位符。Dashboard/API 返回配置时会遮蔽所有
`extra_headers` 值，避免代理鉴权 token 等敏感信息泄露。

每个 provider 可以通过 `models` 配置多个候选模型。`model` 继续表示该厂家的默认模型，
以兼容旧配置；省略 `model` 时使用 `models` 第一项。Chat 客户端使用
`GET /api/v1/models` 返回的 ID 选择候选模型，例如 `openai:gpt-4o`。继续传旧的厂家名
（例如 `openai`）时，仍选择该厂家的默认模型。

## 更新规则

- 新代码读取 typed config：`ConfigStore.snapshot()`。
- 用户配置更新：`ConfigStore.raw()` + `_deep_merge()` + `ConfigStore.save_raw()`。
- 新增配置字段时，需要同时更新：
  - `dojoagents/config/models.py`
  - `dojoagents/config/loader.py::_to_config()`
  - 相关测试
  - 本页中英文文档

不要新增第二套 YAML parser、环境变量展开层、配置 singleton 或默认配置路径。

## Parallel 网页搜索（可选）

默认仍为无需密钥的 `ddgs` 搜索和 `fetch` 提取。若要在现有的 `web_search`
工具中使用 [Parallel Unified MCP 服务](https://docs.parallel.ai/integrations/mcp)，
请将以下设置合并到 `~/.dojo/agents.yaml`：

```yaml
tools:
  web:
    search_backend: parallel
    extract_backend: fetch
```

可尝试用 `query: "AnyIO structured concurrency task groups"` 调用 `web_search`。
结果以现有元数据格式返回来源 URL 和摘录。连接固定地址
`https://mcp.parallel.ai/mcp`，使用有速率限制的匿名访问及服务端默认 Fast 模式，
无需 API 密钥或额外依赖。工具的 `limit` 在本地限制返回的结果数量。

如果配置了 `tools.web.api_key` 或 `api_key_env`，则使用该凭据；环境变量中缺少
密钥或凭据被拒绝时会报错，不会重试匿名访问。选择匿名 Parallel 访问时，请删除
上一搜索服务的凭据。错误不会触发其他搜索后端。选择 Parallel 不会改变
`extract_backend`、禁用搜索的设置或工具权限。固定 MCP 地址不使用
`search_base_url`。`tools.web.user_agent` 可覆盖所有 MCP 请求及现有网页抓取
适配器的项目 User-Agent。

## 相关代码

- `dojoagents/config/models.py`
- `dojoagents/config/loader.py`
- `dojoagents/dashboard/server.py`
- `tests/test_config_multi_agent_plan.py`
- `tests/test_core_contracts.py`


## Web Search 多引擎

`web_search` 的 `backend` 支持单个名称或名称数组；数组对同一个 query 并发搜索，`max_concurrency=10`，`limit` 是每个 backend 的上限。省略 backend 使用 `search_backend`。支持 `aliyun_iqs`、`perplexity`、`serper`，并保留旧引擎。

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

每家使用独立凭据。配置修改后需重启 runtime，工具说明和可用引擎枚举在构造时生成。已有顶层 Key 仅兼容原默认引擎，不会共享给其他引擎；`web_extract` 配置保持独立。设置页仅选择默认引擎，独立 Key 在 YAML 中配置。

公共筛选参数包括 `after_date/before_date`（YYYY-MM-DD）、`include_domains/exclude_domains`（裸域名）。IQS CNAuto 不支持域名筛选。`snapshot_as_of` 仅限 Perplexity，必须带时区且在过去 365 天内，与日期过滤互斥；Serper 专用 `tbs` 与公共日期参数互斥，其自定义区间需账号实测确认。不可支持的参数组合在所有 HTTP 请求前失败。


DojoSDK 数据源 backend 的优先级为：非空 `DOJO_DATA_BACKEND` 环境变量 > `dojosdk.offline.backend` YAML 配置 > `auto`。支持 `auto`、`huggingface`、`modelscope`；环境变量覆盖仅作用于运行时，不回写 YAML。修改后重启服务生效。
