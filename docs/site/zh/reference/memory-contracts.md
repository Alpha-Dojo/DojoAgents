# Memory 分层接口与数据库适配

通用流程由 `dojoagents.memory` 持有。Manager 组装 Provider、Store 与调度策略。Jobs 从已提交来源登记任务，Scheduler 合并唤醒，Reader 复核权限、时点和预算，SkillManager 按角色和内容摘要加载已获批资源。接口位于 `memory/interfaces/`，存储适配器位于 `memory/stores/`，金融策略位于 `harnesses/built_in/financial/memory/`。`memory/implementations/` 仅保留旧导入兼容。

从 `dojoagents.memory` 导入协议和值对象。宿主实现 Python 结构化协议，不需要继承本地类。个人记忆保存修订历史，研究知识只保存当前正文。两者使用独立的查询与授权接口。

## 层级职责

| 层级 | 宿主实现 | 本地实现 | 约束 |
| --- | --- | --- | --- |
| L0 已提交来源 | `L0Source.load(scope, source_id) → Evidence` | `CommittedTurnSource` | 只读已提交的可信记录。来源 ID 应固定修订，核对作者、项目、用途和许可。工具与显式保存只给引用 |
| L1 候选观察 | L1Extractor.observe(evidence) | FinancialMemoryProvider.observe | 提取零至多条观察，保留来源与作者 |
| L2 归并 | L2Consolidator.consolidate(observation, previous) | FinancialMemoryProvider.consolidate | 可返回 None 暂缓归并。同一时点的冲突标记 mixed，禁止注入 |
| L3 上下文 | L3Projector.project(context, items) | FinancialMemoryProvider.project | 只能返回本次已授权的修订 ID。框架按顺序保留预算内的完整条目，发送前复查撤销和更正 |

路径为 `memory/interfaces/layers.py`、`memory/interfaces/store.py`、`memory/interfaces/contracts.py` 和 `memory/interfaces/dispatch.py`。L0 原始会话属于 SessionStore。L3 不产生新事实。业务判断和审批策略由 Harness 注入。

## 适配器最小集合

| 使用场景 | 协议与方法 |
| --- | --- |
| 托管聊天只读 | `MemoryReader` 实现 snapshot、current、read、search |
| 个人写入与管理 | `MemoryStore` 扩展 suppressed、operation、apply、revoke。MemoryAdmin 直接使用此接口 |
| 使用框架本地队列 | `DispatchStore` 额外实现 PendingStore.pending。外部 JobManager 无需实现 pending |
| 共享知识 | `CurrentItems` 实现 submit、lookup、validate_use。可选 KnowledgeReview 实现 inspect、review、revoke_source |
| 调度归属 | `MemoryDispatch` 实现 describe、reconcile、wake。本地为 ScopedWorker，托管为 ManagedHandoff |

Snapshot 仅有 scope、head、epoch。数据库可用单调版本号和撤销代次。不得在调用方解析文件目录、manifest 或 Snapshot.data。apply 必须在单事务内复核当前授权、版本和撤销代次，写入 ChangeSet 中的 revisions、enqueue、complete 或 revoke，并记录 Receipt。同键同参返回原回执，同键异参或过期写入抛 Conflict。操作 ID 按作用域隔离。读取必须重新检查权限，旧快照不能绕过撤销。模型调用在事务外进行。

## 宿主 Job 接入

```python
from dojoagents.memory import L0Source, MemoryStore, PersonalLayers

def configure(builder, spec, reader):
    builder.set_memory_policy(spec)
    builder.set_memory_store(reader)

async def consume(store: MemoryStore, sources: L0Source, scope, source_id, spec, operation):
    return await PersonalLayers().process(store, sources, scope, source_id, spec, operation)
```

宿主选择 `mode=scoped` 与 `dispatch=managed`。先在提交 Turn 的事务写入来源资格，提交后由原调度器处理。上例 consume 由宿主在已核验租约的 Job 内调用。把身份、授权和 fencing token 绑定在适配器实例，写入前复查。重复执行复用同一 operation。宿主独占任务终态，保留默认 complete=False。若已实现自己的提取与写入流程，可仅注入 reader。未注入时托管模式不会回退到本地。

## 本地组装

```python
from dojoagents.memory.stores.local import LocalBackend
from dojoagents.harnesses.built_in.financial.memory import FinancialKnowledgeProvider, FinancialMemoryProvider

def configure_local(builder, root, authorize, read_licensed_evidence):
    db = LocalBackend(root, authorize=authorize)
    builder.set_memory_provider(FinancialMemoryProvider(), version="1",
                                rsi=FinancialKnowledgeProvider(read_licensed_evidence))
    builder.set_memory_store(db)
```

authorize 是宿主提供的无阻塞权限判断，缺省关闭共享知识。研究分支使用 ProposalPolicy.propose、ConsolidationPolicy.consolidate、QueryPolicy.map_query。L1 可直接提议，L2 可独立归并。相同来源不会增加独立验证次数。候选需另行审核，用 ItemRef 校验当前摘要，避免使用已覆盖的知识。ShadowRelease 仅供旧离线试验。

契约验收见 `tests/memory/test_protocols.py`。同一组断言覆盖本地文件和独立行存储替身，另测托管 Runtime 注入、延迟归并和关闭索引。

索引是 Store 的可选优化。RevisionLookup.search 预筛，MemoryIndex.rebuild 重建。关闭 memory.indexed 仍可执行 L3。MemoryReadContext 携带作用域、用途、阶段、截止时间和 token_budget。框架按 UTF-8 字节数保守估计开销。MemoryManager.publish_update 使用 MemoryFeedback 绑定事件和目标，再以期望代次原子提交。LocalBackend 在回执中返回失效修订 ID。个人更正和遗忘不能直接修改共享知识。

## Store 实际写入路径

1. HarnessBuilder.set_memory_store 将适配器或工厂保存在 _memory_store。build 冻结到 capabilities.memory_store。MemoryManager.compose 每个 Runtime 解析一次，启动后可通过 runtime.memory_store 查看实际实例。scoped 本地模式未传适配器时创建 LocalBackend。managed 不回退本地。
2. Turn 提交后，ScopedWorker 先用 store.apply 登记任务，再推进水位。PersonalLayers.process 调用 Harness 的 observe 和 consolidate，以一个 ChangeSet 写入 L1、可选 L2 和完成回执。个人目录中的 heads/current 指向当前 manifest，正文在 revisions。L3 只读取授权修订。
3. 独立授权的研究资料通过 KnowledgeStore.current_items(scope).submit 写入 knowledge.json。显式传入的 current_items 工厂优先。read_licensed_evidence 是异步函数，入参为 RunContext 和 SourceRef，须核验用途、授权、时间和是否允许发送给模型，返回与 digest(text) 对应的已许可文本。默认不注册此分支。模型仅给出候选或缺口，独立审核激活后才可在另一 Run 调用 runtime.agent.memory_manager.lookup_knowledge。私人聊天不会转为共享知识。

个人抽取模型只接收固定指令和当前本人原话。输出必须符合枚举和逐字证据约束，保存原话位置。单次调用限时 20 秒。模型不可用、超时或无效响应会保留待办，原答案保持提交。可通过 `dojoagents memory consume` 查看本次处理数和剩余待办。托管模式由宿主决定调用模型和重试，不会触发本地抽取。
