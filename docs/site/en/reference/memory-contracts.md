# Memory layers and database adapters

The memory package owns orchestration, jobs, scheduling, read validation and progressive skill loading. Contracts live in memory/interfaces/, persistence in memory/stores/ and financial policy in harnesses/built_in/financial/memory/. The former implementations package only preserves imports.

Import structural protocols and value objects from `dojoagents.memory`. Personal memory retains revisions. Research knowledge keeps only the current body, with separate authorization and lookup.

| Layer | Protocol | Local implementation |
| --- | --- | --- |
| L0 committed evidence | L0Source.load | CommittedTurnSource verifies identity, purpose and message digest. Tools and saved assets supply references only |
| L1 observations | L1Extractor.observe | FinancialMemoryProvider extracts explicit preferences with provenance |
| L2 consolidation | L2Consolidator.consolidate | Return None to defer. The financial provider marks simultaneous conflicts as mixed |
| L3 context | L3Projector.project | Select authorized IDs only. The framework budgets whole entries and rechecks revocation before sending |

See memory/interfaces/layers.py, memory/interfaces/store.py, memory/interfaces/contracts.py and memory/interfaces/dispatch.py. SessionStore owns raw turns. L3 is derived data.

## Adapter requirements

- MemoryReader provides snapshot, current, read and search. Snapshot contains scope, head and epoch. A database can use a monotonic generation and a revocation counter.
- MemoryStore adds suppressed, operation, apply and revoke. MemoryAdmin uses this port directly. In one transaction, check authorization, generation and epoch, apply revisions or revocation, update pending work and save the receipt. Identical retries return the original receipt. Reject reused keys with different payloads and stale writers with Conflict. Recheck permissions on every read.
- DispatchStore adds PendingStore.pending for framework-owned queues. Managed hosts retain their own ledger. MemoryDispatch describes the turn boundary through describe, reconcile and wake.
- CurrentItems provides submit, lookup and validate_use. KnowledgeReview adds inspect, review and revoke_source. Use ProposalPolicy.propose for L1, ConsolidationPolicy.consolidate for L2 and QueryPolicy.map_query for retrieval. Approve separately and verify ItemRef before use.

## Managed execution

```python
from dojoagents.memory import L0Source, MemoryStore, PersonalLayers

def configure(builder, spec, reader):
    builder.set_memory_policy(spec)
    builder.set_memory_store(reader)

async def consume(store: MemoryStore, sources: L0Source, scope, source_id, spec, operation):
    return await PersonalLayers().process(store, sources, scope, source_id, spec, operation)
```

Select scoped mode and managed dispatch. Commit eligibility with the Turn. Call consume from a leased host job and bind identity, grant and fencing token to the adapter. Use immutable source IDs, reuse the operation on retries and leave complete=False. The host owns job completion. Keep model calls outside transactions. Hosts with existing writers may inject only the reader. Managed dispatch never starts a local queue.

## Local execution

```python
from dojoagents.memory.stores.local import LocalBackend
from dojoagents.harnesses.built_in.financial.memory import FinancialKnowledgeProvider, FinancialMemoryProvider

def configure_local(builder, root, authorize, read_licensed_evidence):
    db = LocalBackend(root, authorize=authorize)
    builder.set_memory_provider(FinancialMemoryProvider(), version="1",
                                rsi=FinancialKnowledgeProvider(read_licensed_evidence))
    builder.set_memory_store(db)
```

Supply a nonblocking authorization callback for current knowledge. The default has no shared grant. ShadowRelease remains offline only. See tests/memory/test_protocols.py for equivalent file and row-store examples, managed injection and deferred consolidation.

RevisionLookup.search and MemoryIndex.rebuild are storage optimizations. L3 works with memory.indexed disabled. MemoryReadContext binds scope, purpose, phase, cutoff and token budget. The default uses a conservative UTF-8 byte bound. MemoryManager.publish_update binds feedback to one item and checks the expected generation. LocalBackend returns invalidated revision IDs in its receipt.

## Store write path

1. HarnessBuilder.set_memory_store captures an adapter or factory. build freezes it in capabilities.memory_store. MemoryManager.compose resolves it once per Runtime. Inspect runtime.memory_store after startup. Only scoped local execution defaults to LocalBackend.
2. After Turn commit, ScopedWorker registers work through store.apply before advancing its watermark. PersonalLayers.process calls observe and consolidate and commits L1, optional L2 and completion together. heads/current points to the manifest, with bodies under revisions. L3 reads authorized revisions only.
3. For separately licensed evidence, KnowledgeStore.current_items(scope).submit writes knowledge.json. An explicit current_items factory takes precedence. The async read_licensed_evidence(context, ref) must check permission, purpose, time and model disclosure rights, and return licensed text matching digest(text). This branch is opt-in. Candidates require independent approval before runtime.agent.memory_manager.lookup_knowledge can retrieve them in a different Run. Private chat never supplies shared knowledge.

Personal extraction receives only a fixed instruction and the committed statement. Validate enumerated values and exact evidence spans before writing. Each extraction call has a 20-second deadline. Missing models, timeouts or malformed results leave work pending without undoing the answer. Use `dojoagents memory consume` to see consumed and pending counts. Managed dispatch leaves model execution and retry to the host.
