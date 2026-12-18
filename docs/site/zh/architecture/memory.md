# Memory 架构

## 目标

Memory 模块为 Agent 提供可插拔的会话记忆、摘要和长期上下文能力。

## 模块

| 模块 | 说明 |
| --- | --- |
| `memory/manager.py` | MemoryManager 装配运行时、生成私有投影并按预期代次提交更正或撤销 |
| `memory/jobs.py`、`memory/scheduler.py` | 提交来源、幂等登记、任务恢复和本地唤醒。托管模式仅交接来源 |
| `memory/layers.py`、`memory/reader.py` | 核对 L0，组织 L1、L2，按阶段和预算生成 L3，发送前再验权 |
| `memory/skill_manager.py` | 受控技能目录、资源哈希、角色和阶段校验 |
| `memory/interfaces/layers.py` | HarnessMemoryProvider 与 L0–L3 协议 |
| `harnesses/built_in/financial/memory/providers.py` | FinancialMemoryProvider 决定哪些陈述可提取、如何归并和在私聊中选取哪些条目 |
| `memory/interfaces/store.py`、`memory/stores/` | 存储契约与本地文件适配。MySQL、S3 由宿主提供 |

## 数据流

1. 写入时，SessionStore 提交 Turn，Job 取得已授权来源。Harness 产生 L1 观察，判定是否归并为 L2。框架把观察、有效条目和本地任务回执交给 Store 原子写入。
2. 读取时，Store 返回候选 ID。Reader 验证作用域、用途、可知和核验时间、状态及撤销代次。Harness 只能从可见集合里选取条目，框架按预算裁剪并在模型调用前复核。
3. 技能按发布清单单独加载。L3 不授予技能执行权限。旧的自动写技能路径仅在 legacy 兼容模式下可用。

参见[分层接口与宿主接入示例](../reference/memory-contracts.md)。

## 安全边界

- 不把 provider secrets 或 API keys 写入 memory。
- 对外展示 memory 内容时需要考虑脱敏。
- 长上下文压缩应保留事实来源和不确定性。

## 深入阅读

- [Session 设计与集成](../design/session-history.md)

## 本地个人记忆与 RSI 影子验证

旧配置使用 `memory.mode: legacy`。新模式仅通过异步 `Runtime.create(store)` 启动。
建议先用独立的 HOME 验证。切换模式后请重启已有进程。旧的摘要和生成技能不会自动迁入。

```yaml
memory:
  mode: scoped
  root: ~/.dojo/memory/v1
  extract: false
  recall: false
  holdings: false
```

### 验证跨会话接续

安装开发依赖后运行以下测试即可用静态模型验证，测试使用临时目录。

```sh
uv run --extra dev python -m pytest tests/memory tests/skills tests/harnesses/test_memory_policy.py -q
```

如需真实对话，请先配置模型。在本机单用户 CLI 中，以下命令将开启提取和召回，并使用默认租户的 local 身份。

```sh
dojoagents memory configure --extract --recall
dojoagents chat --session-id example-a '偏好：简洁'
dojoagents memory list
dojoagents chat --session-id example-b '解释均值和中位数的差别'
dojoagents memory consume
```

开启 scoped + local + extract 后，Financial Harness 使用 Runtime 配置的模型，从本人已提交的自然语言消息中抽取长期表达偏好。例如“我希望你今后默认用中文回复，先给结论”。支持语言、详略、呈现顺序和格式。整条明确指令如 `偏好：简洁` 仍走确定性快捷路径。模型抽取是额外的非流式调用，可能产生费用。存储在本机时，模型仍可能位于远端。仅在允许向该模型发送本人消息时开启。
`sessions.sync_memory: false` 也会禁止自动提取。关闭 recall 后仍可按本人身份查看有效条目。关闭提取不影响已核验保存引用。

从 list 输出复制 asset、revision 到下面命令。更正后先重新 list 取得新版本。相同操作重试复用 operation，新操作必须更换。

```sh
dojoagents memory correct --asset "$ASSET" --revision "$REVISION" --operation edit-1 --value 详细
dojoagents memory list
dojoagents memory forget --asset "$ASSET" --revision "$NEW_REVISION" --operation forget-1
dojoagents memory configure --no-extract --no-recall
```

Dashboard 设置中的 Memory 面板可查看、更正、遗忘、处理待办。用本机回环地址同源访问。Dashboard 聊天输入没有可信作者声明，默认不参与提取和召回。
遗忘立即撤销逻辑访问并阻止旧来源和旧快照复用。历史磁盘分片和原始对话仍然保留，请保护本地文件权限。新模式每轮从空历史开始，缺少原始授权快照的中断恢复会被拒绝。

### 宿主边界

- 通过 HarnessBuilder.set_memory_provider 注册分层策略。通过 set_memory_store 独立注入支持原子提交和撤销的存储，默认使用本机个人目录。配置文件、消息角色和工具参数都不能证明作者身份。受信入口独立构造 ChatRequest.memory_source，传入冻结的 Source。
- 按租户、个人、项目隔离，只有成功提交的 Turn 才能进入分页消费。重复登记复用回执。仅私有阶段的本人请求可注入匹配用途的 L2。模型发送前复查撤销代，Turn 完成信息记录所选和实际发送的版本。宿主应提供已中立化的客观问题。
- 只接受经独立许可的工具引用作为 RSI 候选输入。离线 ShadowLedger 和 plan_release 只做内存影子评测，真实审批、共享发布、结算和业务回读由宿主完成。内置 financial 没有开启 RSI 提取。
- 受控目录同时支持 SkillSourceSpec 的静态 PublishedSkill 和 SkillStore 返回的已审核绑定。只展示已授权元数据，按资源 ID 获取正文并核验摘要。参见[生成、审核、绑定和回滚](../reference/skill-lifecycle.md)。
- 当前没有跨进程原始模型输入回放、物理清理或团队写入。不要把本地文件实现用于多租户在线服务。

## 0.2.15 调度归属与当前知识

`memory.mode` 控制上下文隔离，`memory.dispatch` 决定谁负责消费。两项独立配置，默认分别为 `legacy` 和 `local`。

| 配置 | Turn 提交后的处理 |
| --- | --- |
| legacy + local | 兼容旧 provider 与同步流程 |
| scoped + local | ScopedWorker 使用文件待办，按会话水位增量读取，失败时从最早未完成项重试 |
| legacy + managed | 保留宿主既有聊天入口和会话历史，停用框架自动记忆写入。宿主在原事务中决定来源资格 |
| scoped + managed | ManagedHandoff 将来源声明或 DISCARD 随 Turn 一起提交。宿主独占消费，不创建本地记忆目录、队列或提取器 |

本地嵌入式 Dashboard 在已有 AnyIO 任务组内启动 LocalScheduler。启动时对账一次，随后合并同会话通知。最多暂存 128 个会话标识，超出时改为补扫。空闲时等待事件，失败后按 1、2、4 秒退避。持久化依据是已提交的 Turn 和文件待办。CLI 和未挂载调度器的程序在提交后直接消费，也能用 `dojoagents memory consume` 补扫。后台消费不会生成 ChatRequest。一个调度器只负责绑定用户的默认项目，其他作用域仍由本地内联消费。

宿主通过 `MemoryPolicySpec.current_items` 按作用域提供当前知识接口。LocalCurrentItems 仅用于本机授权样本，调用方需提供同步、无 I/O 的授权函数。研究条目的 `ItemRef` 只包含作用域、ID 和正文摘要。L1 的 propose 与 L2 的 consolidate 均可异步，按业务键归并来源。正文变化后重新进入 PENDING，旧正文不保留。只查询已启用条目，使用前调用 validate_use。原 RunPin 仅用于个人历史。
在已授权且提供 inspect 的 Harness 上使用 `dojoagents memory knowledge --purpose research` 查看候选、来源和状态。Dashboard 查看偏好时一并读取获准的研究条目。内置示例默认没有共享知识权限。
