# Skill 生成、版本与授权

仅适用于 `memory.mode: scoped`。生成、审核、发布和绑定分别执行。生成任务没有发布权限，模型不能决定所有者、审核人、资源路径或授权对象。旧 generated 目录不会迁入受控目录。

## 调用路径

| 责任 | 接口或文件 |
| --- | --- |
| 资产、版本、来源、资源、审核与绑定 | `memory/interfaces/skill.py` |
| 生成、更新、评估、选择和取证 | `HarnessSkillProvider`、`SkillEvidenceReader`、可选 `SkillDraftPlanner` |
| 查询、版本事务和本地待办 | `SkillReader`、`SkillStore`、`SkillJobStore` |
| 通用流程 | `memory/skill_lifecycle.py`、`memory/skill_manager.py`、`memory/scheduler.py` |
| 本地持久化 | `memory/stores/skills.py` 的 LocalSkillStore |
| 内置 Financial 领域策略 | `harnesses/built_in/financial/memory/skills.py` 的 FinancialSkillProvider |

SkillAsset 记录租户、归属、项目、生成 Harness 和当前版本。SkillVersion 保存不可变包的摘要、依赖、父版本、生成任务和审核状态。SkillBinding 将授权对象、消费 Harness、阶段、到期时间和版本选择放在同一条规则中。一个资产可有多条绑定。

## 本地操作

下面使用 CLI 的 default 租户和 local 账号，需先配置模型。生成会向模型发送所选证据，更新还会发送上一个版本的正文。单次生成最长 90 秒。请先确认材料可以发送给所配置的模型。

```sh
dojoagents memory configure --extract --recall
dojoagents chat --session-id report-a '以后比较方案时请先给结论，用表格写净收益，并注明缺失数据。'
dojoagents memory list
dojoagents skill turns report-a
```

从 list 取得 asset 和 revision，或从 turns 取得本人的已提交消息 ID 和摘要。选择其中一个命令。支持多次传入 --turn 或 --memory。

```sh
dojoagents skill generate compare-report --operation draft-1 --memory "$ASSET@$REVISION"
dojoagents skill enqueue compare-report --operation draft-2 --turn report-a "$TURN" "$HASH"
```

generate 会先登记再执行。enqueue 仅登记，可在本机 Dashboard 启动时恢复，或执行 `dojoagents skill consume`。pending 查看待办，cancel 接受操作 ID。模型失败保留待办。相同请求重试复用原操作 ID，异参复用会报冲突。跨进程竞争允许重复推理，最终只有一个提交结果。

```sh
dojoagents skill list
dojoagents skill history "$SKILL_ID"
dojoagents skill show "$VERSION_ID"
dojoagents skill approve "$VERSION_ID" --hash "$CONTENT_HASH" --generation 0 --reason '已核对正文和来源'
dojoagents skill bind "$SKILL_ID" --harness financial
dojoagents skill resolve
dojoagents skill bindings "$SKILL_ID"
```

先核对 show 的完整内容，再使用对应摘要。首个版本 generation 为 0，之后从 list 获取当前 generation。拒绝使用 reject。未绑定的已发布版本不会出现在对话中。bind 默认跟随当前版本，可使用 --version-id 固定版本，--expires-at 指定 Unix 秒。个人资产只允许绑定本人及指定 Harness 的 private 阶段。

```sh
dojoagents skill generate compare-report --operation edit-1 --skill-id "$SKILL_ID" --parent "$VERSION_ID" --generation "$GENERATION" --memory "$ASSET@$REVISION"
dojoagents skill rollback "$VERSION_ID" --generation "$CURRENT_GENERATION"
dojoagents skill unbind "$BINDING_ID"
dojoagents skill revoke "$SKILL_ID" --version-id "$VERSION_ID"
```

更新要携带原依赖并可追加新来源。新草稿仍需审核。回滚切换到仍有权读取的已发布版本，固定版本绑定不随之变化。revoke 不带版本参数时停用整个资产。文件并不物理擦除。依赖的个人记忆被更正、遗忘或到期后，Runtime 会过滤失效版本。

自动草稿默认关闭。显式执行 `dojoagents memory configure --extract --auto-skill-drafts` 后，内置策略在两个不同会话重复确认同一格式或顺序偏好时，允许生成一份 personal-report-format 私有草稿。使用 --no-auto-skill-drafts 停止。不会自动审核、绑定或修改已有 Skill。

## 持久化和读取

文件路径为 `<memory.root>/skills-v1/<租户摘要>/`。catalog.json 保存元数据、授权、待办、回执和审核决定。versions/<版本ID>/SKILL.md 和按资源 ID 哈希命名的文本文件保存正文。候选与发布状态由原子目录记录区分，禁止把版本目录挂到其他扫描路径。内容先写入独立版本，再用租户文件锁和原子替换提交目录。失败产生的无引用文件不可见。内置生成器仅生成说明文本，其他 Provider 可返回分阶段文本资源，禁止动态执行代码。

每轮先按可信身份解析目录，按名称冲突、禁用名单、角色和可用工具裁剪。静态发布清单的同名条目优先，动态同名不同版本冲突拒绝加载。skill_view 按 ID 读取并核验摘要。每次模型调用和 Turn 提交前复核授权。绑定变化、版本失效或来源撤回会阻断旧上下文。Turn.completion.skill_usage 记录固定的版本、绑定、摘要及实际读取的资源 ID。

## 托管接入

```python
def configure(builder, provider, store_factory, evidence):
    builder.set_skill_provider(provider)
    builder.set_skill_store(store_factory, evidence=evidence)

async def handle_job(runtime, trusted_context, job):
    return await runtime.skill_lifecycle.execute(trusted_context, job)
```

选择 scoped + managed。只读部署仅实现 SkillReader 的 resolve、validate、read_resource。完整部署实现 SkillStore 和 SkillEvidenceReader。store_factory 接收 HarnessRuntimeContext，可以异步返回实例。受信 Job 绑定租约与身份，使用 execute。宿主调度器持有队列，无需实现 SkillJobStore。不得从模型或客户端参数构造 SkillContext、审核证据或权限回调。

宿主事务需再次核对租户、用户、项目、组织成员、用途、来源、授权代次和 fencing token，原子存储结果和回执。正文可用对象存储，引用和关联用数据库。组织成员由宿主从可信身份解析。共享来源限已许可材料或已审核 Knowledge。licensed 摘要为 UTF-8 原文的 SHA-256，knowledge 摘要为 ItemRef.content_sha256。默认本地账号没有共享管理权限。本地模拟共享发布时，显式注入 LocalSkillStore 的 authorize 和 verify_review，审核人必须与生成者不同，需提供与内容绑定的 Replay、Benchmark 和 Guardian 回执。真实评测和审批由宿主完成。
