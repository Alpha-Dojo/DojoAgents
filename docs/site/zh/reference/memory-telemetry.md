# Memory 与 Skill 调用监控

DojoAgents 复用 `dojoagents.agent.telemetry.emit`。宿主在 API、Worker 和命令进程启动时分别注册回调。支持只订阅一种事件，原有 LLM 和工具 Hook 无需改动。DojoAgents 不解析数据库配置，不创建指标表，也不执行持久化。

## 按配置接收事件

以下为宿主示例。配置中的路由由宿主维护，队列容量、丢弃计数、批量写入和退出时排空也由宿主负责。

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
# 在应用生命周期结束时调用 unregister(hook)，然后排空剩余事件。
```

例如 dojoagent-service 可以在原有 telemetry_hooks 安装处注册自己的 Collector，用宿主后台写入器将事件批量写入配置映射的 MySQL 表。表名由服务端白名单确定。回调在业务线程同步执行，应只做常数时间的入队。Hook 抛出的普通异常被隔离，事件本身没有持久化保证，不能替代业务审计或作业账本。

## 统计口径

| 事件 | operation | 含义 |
| --- | --- | --- |
| MemoryEvent | run | 进入 AgentLoop 受观测区间的执行，含结束状态。没有经过该区间的缓存回放不计 |
| MemoryEvent | disposition、register、job | L0 成功提交后的处置、批次登记和单项消费。补扫 job 携带来源 run_id，job_id 是稳定业务键摘要 |
| MemoryEvent | process、extract、consolidate、commit | 个人处理、L1 候选数量、L2 归并及写入结果。提取成功不能当成写入成功 |
| MemoryEvent | select、inspect、project | 授权过滤后的 L2 选择、显式查看、生成 L3 投影。input_count 与 count 区分候选和输出，reason 区分禁用、阶段、空集与预算 |
| MemoryEvent | lookup、propose、submit、activate、disable、revoke_source | RSI 当前知识的查询、候选生成、提交和本地审核撤销 |
| MemoryEvent | command、update、revoke | 管理命令和写入结果。command 区分 list、knowledge、consume、correct、forget、configure。忽略 skipped/replay 可排除幂等重放 |
| MemoryEvent | prefetch、retrieve、sync_turn、save、session_end | 兼容 provider 调用，无法提供精确修订时只记录聚合 |
| SkillEvent | resolve、catalog、list | 解析授权绑定、构建可见目录和主动列举。目录出现不等于正文读取 |
| SkillEvent | read、resource、validate | 读取正文或资源、持久化资源读取、授权复核。统计加载用 read，不与 resource 相加 |
| SkillEvent | enqueue、generate、update、evaluate、publish、reject、rollback、bind、unbind、revoke、command | 生命周期和显式命令。绑定类事件由本地适配器报告 |
| 两类 | inference | 记忆抽取或技能生成模型调用，提供模型、耗时及可用的 Token 数。与 LLM 事件可能描述同一调用，不能重复计费 |
| 两类 | delivered | 在获得正常响应的模型请求中核对到完整投影或 Skill 工具结果。Skill 按 call_id 和正文摘要匹配。截断、改写和失败请求不记完整送达 |

使用 event_id 对传输重放去重。run_id、turn_id、session_id、invocation_id、call_id、job_id 用于关联。started_at 是 Unix 秒，latency_ms 为单调时钟耗时，嵌套阶段不能直接相加。status 包含 succeeded、skipped、unavailable、denied、conflict、failed、cancelled。空标识表示当前调用没有对应上下文。事件只携带受信标识、版本、计数与受控原因，不携带用户原话、记忆值、Skill 正文、模型输出、命令参数或异常文本。宿主仍需按租户控制访问和保留期，高基数 ID 只用于事件下钻。

一个 Run 可有多轮模型请求。同一记忆按租户、Run 和 asset_id 去重，同一 Skill 按租户、Run、skill_id、version_id、resource_id 去重。静态 Skill 以名称的 SHA-256 作为标识。实际采用、应读集合、无需求误注入和答案体现需要宿主独立评审。未评审的 Run 只统计过程，未观测不能当成零命中。

## 宿主自有命令

框架无法自动观测宿主绕过运行时执行的业务。例如托管的个人检索、保存、MySQL 审批。可复用以下同步上下文管理器包裹宿主异步调用，或直接 emit 一个冻结的 MemoryEvent / SkillEvent。

```python
from dojoagents.memory.telemetry import memory_call

async def save(store, principal, change):
    with memory_call("command", command="save", origin="host",
                     tenant_id=principal.tenant_id, user_id=principal.user_id) as metric:
        receipt = await store.save(change)
        metric["count"] = 1
        return receipt
```

只传受信的固定操作名和非正文标识。已由框架上报的路径无需再包一层同名事件。
