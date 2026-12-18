# Memory Architecture

Memory provides pluggable session memory, summaries, and longer-context continuity.

## Modules

| Module | Purpose |
| --- | --- |
| `memory/manager.py` | Compose runtime components, project private context and publish fenced corrections or withdrawals |
| `memory/jobs.py`, `memory/scheduler.py` | Register committed sources, recover and wake local work or hand off to the host |
| `memory/layers.py`, `memory/reader.py` | Verify L0, coordinate L1 and L2, budget L3 and recheck access before sending |
| `memory/skill_manager.py` | Enforce release catalog, resource digest, role and phase |
| `memory/interfaces/layers.py` | HarnessMemoryProvider and layer contracts |
| `harnesses/built_in/financial/memory/providers.py` | FinancialMemoryProvider owns observation, consolidation and private selection rules |
| `memory/interfaces/store.py`, `memory/stores/` | Storage contracts and file adapters. Hosts supply MySQL and S3 |

## Data flow

1. After SessionStore commits a Turn, the job loads authorized evidence. The Harness proposes observations and decides whether to consolidate. The store commits observations, accepted items and local completion together.
2. The reader checks scope, purpose, availability, verification time, status and revocation before the Harness selects IDs. The framework budgets entries and revalidates before each model request.
3. Approved skills load separately. L3 grants no execution authority. Automatic skill generation is confined to legacy mode.

See [layer contracts and examples](../reference/memory-contracts.md).

Do not store provider secrets, API keys, or sensitive user configuration in memory.


## Local personal memory and shadow RSI evaluation

Existing configurations use `memory.mode: legacy`. Start scoped mode with the asynchronous `Runtime.create(store)`.
Use a separate HOME for testing and restart active processes after changes. Legacy summaries and generated skills stay outside the new store.

```yaml
memory:
  mode: scoped
  root: ~/.dojo/memory/v1
  extract: false
  recall: false
  holdings: false
```

### Verify continuity across sessions

Use a static model and temporary storage with the development environment.

```sh
uv run --extra dev python -m pytest tests/memory tests/skills tests/harnesses/test_memory_policy.py -q
```

For live chat, configure a model first. The single-user CLI uses the local principal in the default tenant.

```sh
dojoagents memory configure --extract --recall
dojoagents chat --session-id example-a 'preference: concise'
dojoagents memory list
dojoagents chat --session-id example-b 'Explain the difference between mean and median'
dojoagents memory consume
```

With scoped local extraction enabled, the financial Harness uses the configured Runtime model to extract language, detail, ordering and formatting preferences from committed first-person messages. For example, “I always prefer tables for comparisons.” Exact directives such as `preference: concise` use a deterministic shortcut. Extraction adds a non-streaming request that may incur charges. Local storage can still use a remote model. Enable it only if the configured model may receive the statement.
Setting `sessions.sync_memory: false` also disables automatic extraction. Manual inspection remains available with recall disabled. Verified save references remain independent of extraction.

Copy asset and revision from list. List again after correction to obtain the new revision. Reuse an operation ID only for retries of the same change.

```sh
dojoagents memory correct --asset "$ASSET" --revision "$REVISION" --operation edit-1 --value detailed
dojoagents memory list
dojoagents memory forget --asset "$ASSET" --revision "$NEW_REVISION" --operation forget-1
dojoagents memory configure --no-extract --no-recall
```

Use the Dashboard Memory settings panel over same-origin loopback to inspect, correct, forget or process pending work. Dashboard chat has no trusted authorship assertion and defaults to no extraction or recall.
Forgetting blocks logical access, old evidence and stale snapshots immediately. Historical files and the original conversation remain on disk. Protect the local account. Scoped turns start with empty history and reject interrupted transcript recovery without the original authorization pin.

### Host boundaries

- Register domain policy with HarnessBuilder.set_memory_provider. Inject an atomic, revocation-aware adapter with set_memory_store or use the local personal directory. Construct a frozen Source independently in trusted host code and pass it as ChatRequest.memory_source. Never infer authorship from roles, tool arguments or configuration.
- Tenant, owner and project define personal scope. Only committed turns enter paginated processing. Duplicate registration reuses receipts. Only the owner's private requests receive purpose-matched L2 entries. The runtime checks revocation before model requests and records selected and sent revisions in turn completion. Supply neutral questions for objective stages.
- Only independently licensed tool references can enter RSI extraction. ShadowLedger and plan_release provide in-memory offline evaluation. Hosts own approvals, shared publication, settlement and business readback. Built-in financial has no RSI extractor.
- Scoped catalogs combine static PublishedSkill declarations with approved, bound SkillStore versions. Resolve metadata first and verify each resource on demand. See [generation, review and binding](../reference/skill-lifecycle.md).
- Cross-process model input replay, physical cleanup and team writes remain unavailable. Keep this file implementation local to one user.

## 0.2.15 dispatch ownership and current knowledge

`memory.mode` controls context isolation. `memory.dispatch` selects the consumer. Defaults are `legacy` and `local` respectively.

| Configuration | After a Turn commits |
| --- | --- |
| legacy + local | Existing providers and synchronization |
| scoped + local | ScopedWorker reads incrementally after the session watermark and revisits the oldest pending job on retry |
| legacy + managed | Preserve host chat and history. Disable automatic framework memory writes. The host decides eligibility in its session transaction |
| scoped + managed | ManagedHandoff commits trusted provenance or DISCARD with the Turn. The host owns consumption. No local memory directory, queue or extractor |

The embedded Dashboard starts LocalScheduler in its existing AnyIO task group. It reconciles once on startup, then coalesces notifications by session. Beyond 128 session IDs it schedules a sweep. Idle workers wait for events. Failures retry after 1, 2 and 4 seconds. Committed turns and persisted jobs survive process loss. CLI and runtimes without a scheduler drain inline after commit. Use `dojoagents memory consume` to reconcile manually. No ChatRequest is synthesized. Each scheduler handles one principal's default project. Other local scopes drain inline.

Supply a scope-bound current item adapter through `MemoryPolicySpec.current_items`. LocalCurrentItems is for authorized local fixtures with a synchronous, nonblocking authorization function. ItemRef holds scope, ID and content digest. Async L1 propose and L2 consolidate can merge origins under one business key. Body changes replace current content and reset approval to PENDING. Only active items can be queried. Call validate_use before relying on them. RunPin remains specific to personal history.
Use `dojoagents memory knowledge --purpose research` to inspect candidates, sources and status where supported and authorized. The Dashboard requests research entries alongside preferences. The built-in example has no shared knowledge grant by default.
