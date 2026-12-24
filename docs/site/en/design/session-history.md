# Session Design and Integration

## Overview

DojoAgents treats sessions as part of the agent runtime instead of leaving persistence to the dashboard frontend. The runtime creates a Strands `SessionManager` for each `session_id`, stores the canonical transcript through a Dojo-backed `SessionRepository`, and lets the dashboard query, archive, and export through API calls.

This design is meant to:

- make the backend the source of truth for chat history;
- let the same `session_id` automatically restore context for the next turn;
- keep memory synced with session history without storing the exact transcript inside memory files;
- let the dashboard and export workflows reuse the same runtime session layer.

## History replay for persistent sessions

A harness using `SessionService` can call `builder.set_history_policy(policy)` once during `configure`. Omitting it preserves the existing replay behavior. The example below assumes a text-only application with no tools.

```python
class LastExchange:
    async def project(self, *, principal, session_id, messages):
        return messages[-2:]


builder.set_history_policy(LastExchange())
```

After loading all history pages, the SDK passes an ordered tuple of committed, visible records to `HistoryPolicy.project`. Treat the records as read-only and return a sequence of visible records from the same session. Use `dataclasses.replace` for edits. Keep or remove tool calls and their results together.

An empty projection suppresses fallback history from request metadata. Policy exceptions and records from another session, internal records, or uncommitted records stop the turn before the model call. The SDK allocates sequence numbers from the original records and handles pending recovery messages separately. Sessions using `MemoryDispatch` retain their separate memory path.

## Tool guardrail stops

In persistent sessions, the SDK finishes the executed tool's ledger entry before a guardrail stops the turn. Hosts can set `metadata["_fail_on_tool_guardrail"] = True` when constructing a `ChatRequest` to fail the run, emit one `agent_tool_guardrail_halted` error, and raise `GuardrailHaltException`. By default the response retains `stopped="guardrail_halt"`. On lease loss, the worker stops writing and propagates `SessionLeaseLostError`.

## Storage Layout

Default session root:

```text
~/.dojo/agents/strands_sessions
```

Each session uses a Strands-compatible directory layout:

```text
session_<session_id>/
├── session.json
├── dojo_session.json
├── dojo_turns.jsonl
├── dojo_memory.json
├── agents/
│   └── agent_<agent_id>/
│       ├── agent.json
│       └── messages/
│           ├── message_0.json
│           ├── message_1.json
│           └── ...
└── multi_agents/
```

Responsibility split:

- `session.json`, `agent.json`, and `message_*.json`: native Strands session and message storage.
- `dojo_session.json`: Dojo dashboard-facing metadata such as title, status, message count, turn count, token state, and memory state.
- `dojo_turns.jsonl`: per-run events, tool traces, and usage snapshots.
- `dojo_memory.json`: memory synchronization output tied to the session.

## Configuration

Configure sessions through the `sessions` block in `~/.dojo/agents.yaml`:

```yaml
sessions:
  enabled: true
  provider: dojo_repository
  root: ~/.dojo/agents/strands_sessions
  agent_id: dojo-agent
  persist_openai_history: true
  sync_memory: true
  export_default_dir: ~/Desktop/dojo-chat-export
```

Field summary:

- `enabled`: enables runtime session support.
- `provider`: `dojo_repository` is the recommended setting. `strands_file` remains compatible, but the richer dashboard sidecars are centered on `dojo_repository`.
- `root`: session storage root.
- `agent_id`: Strands agent identifier. Changing it changes which stored agent state is restored for a session.
- `persist_openai_history`: compatibility switch for requests that still send OpenAI-style history arrays.
- `sync_memory`: syncs completed turns into memory after each successful run.
- `export_default_dir`: default export directory when the API payload does not specify one.

## Runtime Behavior

Both `/api/chat` and `/api/chat/runs` go through the same runtime session lifecycle:

1. `begin_run` creates or updates `dojo_session.json` and marks the session as running.
2. Strands `SessionManager` restores existing messages for the `session_id`.
3. The agent continues from the current input instead of requiring the frontend to resend the entire transcript.
4. `finish_run` updates sidecars, records turn events, and syncs memory.
5. Failures or cancellations update session status and error metadata.

Recommended contract:

- the frontend sends a stable `session_id`;
- the backend restores context from session storage;
- the dashboard sends only the latest user input for the next run.

## Dashboard APIs

Use the `/api/v1` session APIs for dashboard features:

- `GET /api/v1/chat/sessions`
- `GET /api/v1/chat/sessions/{session_id}`
- `GET /api/v1/chat/sessions/{session_id}/messages`
- `POST /api/v1/chat/sessions/{session_id}/archive`
- `POST /api/v1/chat/sessions/export`

These endpoints are intended for session lists, session detail views, transcript loading, archival, and full exports.

Compatibility endpoint:

- `GET /api/chat/sessions/{session_id}/tokens`

That route only returns token ledger state. It is not a replacement for the session query APIs.

## Export

Export endpoint:

```text
POST /api/v1/chat/sessions/export
```

Export all sessions by omitting `session_id`, or export one session by passing it:

```json
{
  "session_id": "session-123",
  "output_dir": "~/Desktop/dojo-chat-export",
  "include_archived": true
}
```

CLI export:

```bash
dojoagents sessions export \
  --config ~/.dojo/agents.yaml \
  --session-id session-123 \
  --output-dir ~/Desktop/dojo-chat-export \
  --include-archived
```

The API and CLI use the same runtime session export implementation. The CLI reads `sessions.root`, `sessions.agent_id`, and `sessions.export_default_dir` from the config file, and is useful for backups or dataset generation without starting the dashboard server. Omit `--session-id` to export all visible sessions. If the requested session is archived, include `include_archived` or `--include-archived`.

If no output directory is provided, exports go to:

```text
~/Desktop/dojo-chat-export
```

An export bundle includes:

- `sessions.json`
- `messages.jsonl`
- `openai_dataset.jsonl`
- `manifest.json`
- `transcripts/*.md`
- a `strands/` copy of raw session files

`messages.jsonl` contains per-message audit rows. `openai_dataset.jsonl` contains one OpenAI-compatible conversation record per session in the form `{"messages": [...]}`, including standard `tool_calls` and `tool_call_id` fields for tool use. This is suitable for audit, replay, backup, external archival workflows, and dataset preparation.

## Development Notes

- Mount `sessions.root` on durable storage instead of ephemeral container layers.
- If the dashboard is deployed with multiple instances, either share the same session storage or intentionally isolate session roots per instance.
- If exports are enabled, make sure `export_default_dir` is writable by the runtime user.
- If memory sync is enabled, back up memory data together with the session storage root.
- If `agent_id` or `sessions.root` changes, treat that as a session-restore boundary change and review visibility of existing sessions before rollout.

## Common Issues

### No history appears after switching sessions

Check:

- whether the frontend calls `GET /api/v1/chat/sessions/{session_id}/messages` after switching;
- whether `agents/agent_<agent_id>/messages/` exists for that session;
- whether `agent_id` changed and split the visible restore scope.

### A new turn does not inherit prior context

Check:

- whether the frontend reused the original `session_id`;
- whether `sessions.enabled` is on;
- whether `AgentLoop` successfully attached a `session_manager`.

### Export output is empty or incomplete

Check:

- whether the export target directory is writable;
- whether the target session has completed at least one `finish_run`;
- whether sidecar files were cleaned up externally.


## Context compaction and tool-call pairing

Compaction treats an assistant message's complete tool-call batch and its corresponding results as one group. Protected head and tail ranges expand to group boundaries. An in-flight final batch, including a partially returned batch, retains its original IDs and arguments.

Ordinary tool exceptions return an error result with the original call ID so the model can correct its input or continue. Conversion between Strands and compaction messages preserves the tool result's error status; failed results are not summarized as successful output. Explicit cancellation and policy decisions that require stopping retain their existing behavior.

Pairing checks before and after compaction detect unmatched IDs, duplicate results, missing pairs, and changed pending calls. An invalid candidate falls back to the original messages without saving a candidate summary or memory, incrementing compaction counters, or re-executing tools. The `context_compression_pairing_invalid` log includes the session, message index, and pairing reason without message bodies. Already-corrupt history is not repaired by inventing IDs or replaying tools.
