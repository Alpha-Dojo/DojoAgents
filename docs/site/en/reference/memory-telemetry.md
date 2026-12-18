# Memory and Skill telemetry

Register an optional hook with the existing dojoagents.agent.telemetry emitter at startup in each API, worker or CLI process. Hosts own routing, bounded queues, dropped-event accounting, database schema, batching and shutdown. DojoAgents never writes metrics to a database. Callbacks run synchronously. Keep them nonblocking. Ordinary sink exceptions are isolated. Delivery is best effort and does not replace a durable audit log.

```python
from queue import Full, Queue
from dojoagents.agent.telemetry import register, unregister

class Collector:
    def __init__(self, routes):
        self.routes = routes
        self.pending = Queue(maxsize=2048)
        self.dropped = 0

    def collect(self, domain, event):
        if event.operation in self.routes.get(domain, ()):
            try:
                self.pending.put_nowait((domain, event))
            except Full:
                self.dropped += 1

    def on_memory_event(self, event):
        self.collect("memory", event)

    def on_skill_event(self, event):
        self.collect("skill", event)

hook = Collector({
    "memory": {"run", "select", "project", "delivered", "command", "job"},
    "skill": {"catalog", "read", "delivered", "generate", "publish", "command"},
})
register(hook)
# On shutdown call unregister(hook), then drain remaining events.
```

## Event semantics

| Event | Operations | Interpretation |
| --- | --- | --- |
| MemoryEvent | run, disposition, register, job | Observed AgentLoop execution, committed L0 disposition, registration batch and per-source consumption. Cache hits bypassing the loop are excluded |
| MemoryEvent | process, extract, consolidate, commit | Personal processing, L1 observations, L2 merge and write receipt |
| MemoryEvent | select, inspect, project | Authorized L2 selection, explicit inspection and L3 projection. Compare input_count and count. Check reason for disabled, filtered, empty and budget outcomes |
| MemoryEvent | propose, submit, lookup, activate, disable, revoke_source | Current knowledge and local review operations |
| MemoryEvent | command, update, revoke | Commands and mutation outcomes. Exclude skipped replays from writes. Scheduled drains have origin=scheduler |
| MemoryEvent | prefetch, retrieve, save, sync_turn, session_end | Legacy provider calls |
| SkillEvent | resolve, catalog, list, read, resource, validate | Resolution, visibility, enumeration, reads, underlying resource access and authorization. Count read once without adding resource |
| SkillEvent | enqueue, generate, update, evaluate, publish, reject, rollback, bind, unbind, revoke, command | Lifecycle and administrative commands. Local bindings are instrumented at the adapter |
| Both | inference | Model cost breakdown where available. Do not sum with overlapping LLM usage |
| Both | delivered | Successful model request with the exact projection or tool result. Match Skill call ID and body digest. Exclude truncated, rewritten or failed attempts |

Deduplicate transport retries by event_id. Correlate with run_id, session_id, turn_id, invocation_id, call_id and job_id. started_at is Unix seconds. latency_ms uses a monotonic clock. Nested spans overlap. Missing identifiers indicate unavailable context. Never send content, secrets, command arguments or exception messages. Protect tenant-scoped IDs and keep high-cardinality identifiers out of metric labels.

For run-level statistics deduplicate memory by tenant, run and asset ID, and skills by tenant, run, skill, version and resource ID. Static skills use SHA-256 of their names. Delivery alone does not prove relevance or adoption. Use independent assessments for expected items, precision, recall and answer fidelity. Missing observations are unknown.

## Host-owned operations

Service-side commands, retrieval and database approvals outside the framework require explicit instrumentation. Use trusted labels only. Avoid duplicating existing spans.

```python
from dojoagents.memory.telemetry import memory_call

async def save(store, principal, change):
    with memory_call("command", command="save", origin="host",
                     tenant_id=principal.tenant_id, user_id=principal.user_id) as metric:
        receipt = await store.save(change)
        metric["count"] = 1
        return receipt
```
