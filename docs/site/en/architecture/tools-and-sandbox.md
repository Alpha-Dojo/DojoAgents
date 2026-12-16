# Tools and Sandbox

Tools are the standard interface for agent actions. Sandbox policy applies safety and timeout boundaries before execution.

## Components

| Component | Purpose |
| --- | --- |
| `ToolSpec` | Tool name, description, schema, handler, sandbox policy |
| `ToolRegistry` | Register and look up tools |
| `ToolExecutor` | Execute tools and normalize results |
| `SandboxPolicy` | Safety and timeout policy |

## Tool families

| Family | Registration | Notes |
| --- | --- | --- |
| `dojo.sdk.*` | `Runtime` → `get_dojo_sdk_specs()` | **Primary finance read path** (HF offline / qdata) |
| web | `get_web_searcher_specs()` | `web_search` / `web_extract` |
| session | write/read session file specs | Task and session artifacts |
| portfolio / domain | `register_dashboard_*_tools` (dashboard boot or tasks CLI) | Portfolio writes; domain finance reads are **legacy** — do not add new task deps |

Tool handlers return `dict[str, Any]` or strings. Results are normalized into `ToolResult` (`data`, `viz_blocks`, `artifacts`, `resource_changes`).


Execution status comes from `ToolResult.ok`, which the bridge maps to `status=success|error`. Failure events, guardrails and the tool ledger must not infer failure from the word `error` in tool text. Handlers must declare business failures with `ok=false` and error details; ordinary text discussing errors remains a successful result. Telemetry uses the normalized `ok` value.

`web_extract` returns one `results` entry per requested URL, with per-page `error` (null on success). `data.status` is `success` (all pages readable), `partial_success` (some readable), or `failed` (none readable). `data.success` and top-level `ok` mean at least one page is usable. Empty content and URLs omitted by the backend are explicit failures. Partial results retain usable content; complete failures retain per-page errors and fail execution. Truncation remains a separate `truncated` signal.

## Related code

- `dojoagents/tools/registry.py`
- `dojoagents/tools/executor.py`
- `dojoagents/tools/sandbox.py`
- `dojoagents/tools/dojo_sdk_tool.py`
- `dojoagents/tools/web_searcher.py`
- `dojoagents/tools/session_file_tool.py`
- `dojoagents/tools/agent_viz.py`
- `dojoagents/dashboard/tools/domain_tools.py` (legacy)
- `dojoagents/dashboard/tools/portfolio_tools.py`

## Further reading

- [DojoSDK](../reference/dojo-sdk.md)
- [Tasks and Pipelines](../user-guide/tasks-and-pipelines.md)
- [Adding Tools](../development/adding-tools.md)


## Aggregated Web Search

One `web_search` tool exposes its backend choices and limitations through ToolRegistry, tools_list, and the Strands bridge. Each provider has independent credentials. AnyIO executes selected backends with a concurrency limit of 10, merges URLs deterministically, and preserves source/date metadata. A provider failure preserves other results; caller cancellation stops all requests.

Responses retain `success/query/web` and add `status/backend_results` to distinguish empty results, partial failure, and total failure. HTTP failures expose codes and status numbers without credentials. Publication filters are not historical snapshots: Perplexity historical search followed by live `web_extract` is not end-to-end PIT evidence. Dynamic rendering and PDF extraction remain separate work.
