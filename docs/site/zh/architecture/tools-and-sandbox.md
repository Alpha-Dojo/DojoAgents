# Tools 与 Sandbox

## 目标

Tools 是 Agent 执行外部动作的标准接口；Sandbox 负责在执行前应用安全策略和超时边界。

## 组件

| 组件 | 说明 |
| --- | --- |
| `ToolSpec` | 工具名称、描述、参数 schema、handler、sandbox policy |
| `ToolRegistry` | 注册、查找、列出工具 |
| `ToolExecutor` | 执行工具、捕获异常、规范化结果 |
| `SandboxPolicy` | 工具调用安全和超时策略 |

## 工具族

| 族 | 注册位置 | 说明 |
| --- | --- | --- |
| `dojo.sdk.*` | `Runtime` → `get_dojo_sdk_specs()` | **金融只读主路径**（HF offline / qdata） |
| web | `get_web_searcher_specs()` | `web_search` / `web_extract` |
| session | `get_write_session_file_spec` / `get_read_session_output_spec` | 任务与会话产物 |
| portfolio / domain | `register_dashboard_*_tools`（dashboard 启动或 tasks CLI） | 组合写路径；domain 金融读为 **legacy**，新 Task 勿新增依赖 |

## 工具结果

工具 handler 返回 `dict[str, Any]` 或字符串，最终会被规范化为 `ToolResult`。结构化字段包括 `data`、`viz_blocks`、`artifacts`、`resource_changes`。


工具执行状态以 `ToolResult.ok` 为准，桥接事件据此设置 `status=success|error`；Agent Loop 的失败事件、护栏与任务账本不得扫描正文中的 `error` 字样判断失败。handler 若返回业务失败，必须显式返回 `ok=false` 与错误详情；仅返回包含错误描述的普通正文仍是成功输出。遥测使用归一化后的 `ok`。

`web_extract` 为每个请求 URL 返回一条 `results`，保留逐页 `error`（成功时为 null）。`data.status` 为 `success`（全部可读）、`partial_success`（部分可读）或 `failed`（无可读页面）；`data.success` 和顶层 `ok` 仅表示至少一页可用。空正文或后端遗漏的 URL 显式记为失败；部分成功保留可用正文，全部失败保留逐页错误并返回执行失败。截断仍通过 `truncated` 表示，不自动视为提取失败。

## 相关代码

- `dojoagents/tools/registry.py`
- `dojoagents/tools/executor.py`
- `dojoagents/tools/sandbox.py`
- `dojoagents/tools/dojo_sdk_tool.py`
- `dojoagents/tools/web_searcher.py`
- `dojoagents/tools/session_file_tool.py`
- `dojoagents/tools/agent_viz.py`
- `dojoagents/dashboard/tools/domain_tools.py`（legacy）
- `dojoagents/dashboard/tools/portfolio_tools.py`

## 深入阅读

- [DojoSDK](../reference/dojo-sdk.md)
- [任务与流水线](../user-guide/tasks-and-pipelines.md)
- [添加工具](../development/adding-tools.md)


## Web Search 聚合执行

保持一个 `web_search` 工具。参数和描述通过现有 ToolRegistry、tools_list、Strands 桥统一公开，每家搜索使用独立凭据。多 backend 由 AnyIO 有限并发（上限 10）执行并稳定合并 URL，保留来源与日期；普通单路故障不会取消其他路，调用者取消则结束整组请求。

返回保留 `success/query/web` 并新增 `status/backend_results`，区分真实零命中、部分失败和全部失败。HTTP 错误只公开故障码和状态码，Key 不写入日志。发布日期过滤不等于历史快照；Perplexity 历史搜索后再使用实时 `web_extract`，仍不构成端到端严格 PIT。动态页与 PDF 抽取不属于本次搜索扩展。
