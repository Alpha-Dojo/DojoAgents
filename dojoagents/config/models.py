from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_LOG_FORMAT = "%(asctime)s %(process)d %(thread)d %(levelname)s %(name)s " "%(filename)s:%(lineno)d - %(message)s"
DEFAULT_LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class LLMProviderConfig:
    model: str | None = None
    models: tuple[str, ...] = ()
    author: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    api_key: str | None = None
    # Per-model API keys: ``{model_name: api_key}``. When a requested model is
    # present here, its key replaces the provider-wide ``api_key`` for that call
    # (see ``_provider_for_model``). Empty = one key for the whole provider.
    model_keys: dict[str, str] = field(default_factory=dict)
    extra_headers: dict[str, str] = field(default_factory=dict)
    context_window: int | None = None
    context_lookup_mode: str = "auto"
    input_modalities: tuple[str, ...] = ()
    connect_timeout: float | None = None
    max_retries: int = 5
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderDefaults:
    max_retries: int = LLMProviderConfig.max_retries
    strict_selection: bool = False
    local_context_window: int | None = None
    input_modalities: tuple[str, ...] = ()


@dataclass(frozen=True)
class LLMConfig:
    default: str | None = None
    providers: dict[str, LLMProviderConfig] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class AgentConfig:
    model: str | None = None
    max_iterations: int = 100
    max_tool_workers: int = 4
    lazy_skills: bool = True
    enable_skill_cache: bool = True
    enable_guardrails: bool = True
    enable_think_scrubbing: bool = True
    enable_context_compression: bool = True
    compression_threshold_ratio: float = 0.8
    session_max_tokens_cap: int | None = None
    default_context_window: int = 32768
    session_max_tokens: int = 100000  # legacy cap fallback when session_max_tokens_cap unset
    threshold_ratio: float = 0.8  # legacy alias for compression_threshold_ratio
    default_skills: list[str] = field(default_factory=lambda: ["dojo-quant-analyst"])


@dataclass(frozen=True)
class SandboxConfig:
    allowed_roots: list[str] = field(default_factory=lambda: ["${PWD}", "/tmp"])
    allow_network: bool = False
    allowed_commands: list[str] = field(default_factory=list)
    timeout_seconds: float = 120


@dataclass(frozen=True)
class WebSearchBackendConfig:
    api_key: str | None = None
    api_key_env: str | None = None
    base_url: str | None = None
    timeout_seconds: float = 20.0
    engine_type: str | None = None
    search_type: str | None = None


@dataclass(frozen=True)
class WebToolsConfig:
    search_backend: str = "ddgs"
    extract_backend: str = "fetch"
    user_agent: str | None = None
    search_base_url: str | None = None
    extract_base_url: str | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    max_extract_urls: int = 5
    max_content_bytes: int = 2_000_000
    summary_threshold_chars: int = 6000
    max_summary_chars: int = 2500
    debug: bool = False
    backends: dict[str, WebSearchBackendConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecuteCodeToolsConfig:
    preload_packages: list[str] = field(default_factory=lambda: ["pandas", "numpy", "json"])


@dataclass(frozen=True)
class ArtifactToolsConfig:
    pointer_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolsConfig:
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    web: WebToolsConfig = field(default_factory=WebToolsConfig)
    execute_code: ExecuteCodeToolsConfig = field(default_factory=ExecuteCodeToolsConfig)
    artifacts: ArtifactToolsConfig = field(default_factory=ArtifactToolsConfig)


@dataclass(frozen=True)
class MemoryConfig:
    provider: str = "skill_summary"
    generated_skill_dir: str = "~/.dojo/skills/generated"
    mode: str = "legacy"
    root: str = "~/.dojo/memory/v1"
    extract: bool = False
    recall: bool = False
    holdings: bool = False
    dispatch: str = "local"
    indexed: bool = True
    token_budget: int = 1024
    auto_skill_drafts: bool = False

    def __post_init__(self):
        if type(self.token_budget) is not int or self.token_budget < 0:
            raise ValueError("invalid memory token budget")
        if self.dispatch not in ("local", "managed"):
            raise ValueError("memory.dispatch must be local or managed")
        if self.mode not in ("legacy", "scoped") or not isinstance(self.root, str) or not self.root.strip():
            raise ValueError("invalid memory mode or root")
        if any(type(flag) is not bool for flag in (self.extract, self.recall, self.holdings, self.indexed, self.auto_skill_drafts)):
            raise ValueError("memory permissions must be boolean")


@dataclass(frozen=True)
class SkillsConfig:
    dir: str = "~/.dojo/skills"
    generated_skill_dir: str = "~/.dojo/skills/generated"
    external_dirs: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    platform_disabled: dict[str, list[str]] = field(default_factory=dict)
    read_claude_skills: bool = False


@dataclass(frozen=True)
class SchedulerConfig:
    enabled: bool = True
    timezone: str = "Asia/Shanghai"
    store: str = "~/.dojo/agents/jobs.yaml"


@dataclass(frozen=True)
class GatewayConfig:
    enabled: bool = True
    hooks: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ProfilerConfig:
    enabled: bool = False


@dataclass(frozen=True)
class FinancialDashboardConfig:
    enabled: bool = True
    dashboard_data_root: str = "~/.dojo/dashboard-data"
    stock_quote_refresh_seconds: int = 15
    constituent_kline_post_close_poll_seconds: int = 300
    constituent_kline_max_concurrent: int = 50
    ticker_market_cap_min_sh: float = 1_000_000_000.0
    ticker_market_cap_min_us: float = 1_000_000_000.0
    ticker_market_cap_min_hk: float = 1_000_000_000.0
    derived_cache_schema_version: int = 1
    market_calendar_provider: str = "exchange_calendars"
    startup_preload_stores: tuple[str, ...] = (
        "sector_store",
        "benchmark_store",
    )

    @property
    def dashboard_data_path(self) -> Path:
        return Path(self.dashboard_data_root).expanduser()


@dataclass(frozen=True)
class DashboardConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    profiler: ProfilerConfig = field(default_factory=ProfilerConfig)
    financial: FinancialDashboardConfig = field(default_factory=FinancialDashboardConfig)


@dataclass(frozen=True)
class DojoExtensionsConfig:
    enabled: list[str] = field(default_factory=lambda: ["dojo_research"])


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "INFO"
    format: str = DEFAULT_LOG_FORMAT
    date_format: str = DEFAULT_LOG_DATE_FORMAT


DEFAULT_DOJOSDK_STARTUP_PATHS: tuple[str, ...] = (
    "/api/qdata/v1/benchmark/kline",
    "/api/qdata/v1/benchmark/catalog",
    "/api/qdata/v1/sector/info",
    "/api/qdata/v1/stock/ystock_info",
    "/api/qdata/v1/stocks/current_quote",
    "/api/qdata/v1/stock/kline",
    "/api/qdata/v1/stock/fin_indicators",
    "/api/qdata/v1/stock/event_remind",
    "/api/qdata/v1/stock/main_income",
    "/api/qdata/v1/forex/kline",
    "/api/qdata/v1/sector/symbol_relations",
    "/api/qdata/v1/stocks/news",
    "/api/qdata/v1/sector/precomputed/constituents",
    "/api/qdata/v1/sector/precomputed/sector_daily",
    "/api/qdata/v1/sector/precomputed/ticker_daily",
    "/api/qdata/v1/analysis/market_dynamics",
    "/api/qdata/v1/analysis/attribution_factor",
)


@dataclass(frozen=True)
class DojoSDKOfflineConfig:
    enabled: bool = True
    cache_dir: str = "~/.cache/huggingface/hub"
    backend: str = "auto"
    local_files_only: bool = False
    startup_paths: tuple[str, ...] = DEFAULT_DOJOSDK_STARTUP_PATHS
    startup_repos: tuple[str, ...] = ()

    @property
    def cache_path(self) -> Path:
        return Path(self.cache_dir).expanduser()


@dataclass(frozen=True)
class DojoSDKConfig:
    api_key: str | None = None
    base_url: str | None = None
    timeout: float = 60.0
    max_retries: int = 1
    offline: DojoSDKOfflineConfig = field(default_factory=DojoSDKOfflineConfig)


@dataclass(frozen=True)
class MultiAgentConfig:
    enabled: bool = False
    max_workers: int = 3
    default_agents: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"role": "analyst", "name": "analyst"},
            {"role": "implementer", "name": "implementer"},
            {"role": "reviewer", "name": "reviewer"},
        ]
    )


@dataclass(frozen=True)
class PlanConfig:
    enabled: bool = False
    auto_plan_threshold: int = 100
    plan_store_path: str = "~/.dojo/agents/plans"
    max_plan_steps: int = 10


@dataclass(frozen=True)
class TasksConfig:
    enabled: bool = True
    dirs: list[str] = field(default_factory=lambda: ["~/.dojo/tasks"])
    output_root: str = "~/.dojo/tasks/outputs"
    auto_detect: bool = False


@dataclass(frozen=True)
class HarnessConfig:
    id: str = "financial"
    factory: str | None = "dojoagents.harnesses.built_in.financial:create_harness"
    manifest: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    extra_skill_dirs: list[str] = field(default_factory=list)
    extra_tool_dirs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StoreProviderConfig:
    provider: str = "file"
    factory: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionRuntimeConfig:
    require_user_id: bool = True
    # Long agent/pipeline runs need headroom; heartbeat renews continuously.
    lease_seconds: int = 300
    heartbeat_seconds: int = 15
    event_batch_size: int = 20


@dataclass(frozen=True)
class SessionsConfig:
    enabled: bool = True
    store: StoreProviderConfig = field(default_factory=StoreProviderConfig)
    blob_store: StoreProviderConfig = field(default_factory=StoreProviderConfig)
    runtime: SessionRuntimeConfig = field(default_factory=SessionRuntimeConfig)
    # Deprecated compatibility fields. Runtime consumers migrate to store/runtime
    # as the new session service is introduced.
    provider: str = "dojo_repository"
    root: str = "~/.dojo/agents/strands_sessions"
    agent_id: str = "dojo-agent"
    persist_openai_history: bool = True
    sync_memory: bool = True
    export_default_dir: str = "~/Desktop/dojo-chat-export"


@dataclass(frozen=True)
class ChatCacheConfig:
    enabled: bool = False
    store: StoreProviderConfig = field(default_factory=lambda: StoreProviderConfig(provider="none"))


@dataclass(frozen=True)
class AgentsConfig:
    version: int = 1
    llm_provider: LLMConfig = field(default_factory=LLMConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    dojo_extensions: DojoExtensionsConfig = field(default_factory=DojoExtensionsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    dojosdk: DojoSDKConfig = field(default_factory=DojoSDKConfig)
    multi_agent: MultiAgentConfig = field(default_factory=MultiAgentConfig)
    planning: PlanConfig = field(default_factory=PlanConfig)
    harness: HarnessConfig = field(default_factory=HarnessConfig)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    chat_cache: ChatCacheConfig = field(default_factory=ChatCacheConfig)
    tasks: TasksConfig = field(default_factory=TasksConfig)
