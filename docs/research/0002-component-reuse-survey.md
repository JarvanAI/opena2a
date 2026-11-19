# OpenA2A 组件复用调研与集成建议

> **2026-09-30：本文是此前通信框架的组件调研，不是当前开发顺序。当前先复用 Registry 做 Agent 分类 WebUI，再读取 Planner 的 DAG，见 [Agent OS 产品范围](../planning/0004-agent-os-product-scope.md)。router/costbook/handoff 保留为后续候选组件。**

日期：2026-09-27。状态：源码与官方资料调研；未安装依赖、启动服务或实现集成。

本轮用户明确增加 Raven DAG Planner、Orca inbox/terminal、Arborist-Orca workflow/中央注册表，以及 agent-router、agent-costbook、agent-handoff。三路子 Agent 分别研究 DAG、运行时/工程工作流、三个独立工具，主 Agent 核对接口差异并补充开源构件。

## 1. 结论：采用小内核与可选集成包

OpenA2A 应拥有协议、消息持久化语义和适配合同；现有组件继续拥有各自擅长的状态。**不必重新开发一整套 Planner、模型路由、成本公式、会话蒸馏或终端宿主。** 主要新增工作是把它们接成可恢复、可审计的闭环。

建议分发边界：

- `opena2a-core`：V1 文件协议、CLI、Skill、codec、claim/receipt/recovery；维持 Python 标准库基线。
- `opena2a-integrations`：按需启用 router/costbook/handoff 和 Raven/Orca/A-O adapter；名称是拟议打包方式，不是现有包。
- `opena2a-daemon`：V2 可选通知和 wake adapter，不成为投递前提。
- `opena2a-gateway`：V3 官方 A2A 协议桥、网络身份和传输；不把网络 SDK 依赖带入 V1。

registry 回答“有哪些逻辑 Agent、绑定证据是什么”；router 回答“这次任务建议谁/哪个模型处理”；transport 回答“往何处提交、确认到了哪一层”；scheduler 回答“当前谁有执行权、依赖是否可推进”。四者不是同一个路由器。

## 2. 本机源码复用矩阵

### 2.1 调研基线

| 仓库 | 本机路径 / HEAD | 本轮读取状态 |
|---|---|---|
| Raven | `/home/shenzhou/Codes/Evermind/raven` · `900fa38a30d00c926415d48e9b0ed7452e1a1fca` | 工作树干净；读源码与测试，不执行模型/测试 |
| Orca | `/home/shenzhou/Codes/Tool_dev/orca` · `403b62a8d8fa6e896a93acc4c15405be0f0b7dc7` | 仓有未提交改动；本表核心代码不在 dirty 清单；不等于当前部署版本 |
| Arborist-Orca | `/home/shenzhou/Codes/Arborist-Orca` · `78f50e599dbf9fd69b28f0ce6d9f9fb789034087` | 仓有未提交改动；优先读核心源码，a2a Skill 部分有工作树修改 |
| agent-router | `/home/shenzhou/Codes/Agents/agent-router` · `fdd548ba82f29c7ee8a9d738171b463b98f6204e` | 工作树干净 |
| agent-costbook | `/home/shenzhou/Codes/Agents/agent-costbook` · `3d6c81d1b53496a11cc9c9c3ec427f2428408083` | 工作树干净 |
| agent-handoff | `/home/shenzhou/Codes/Agents/agent-handoff` · `4b38f43b6558b089fee4bfab5a02a4e7a974e598` | **新增搜索/改名代码尚有未提交内容**；下述为工作树观察，不全部归入该 commit |

旧路径 `/home/shenzhou/orca/workspaces/orca/migrate-dev-environment` 的 worktree 元数据失效，不作为源码版本基线。source 文件路径和行号定位当前内容；正式依赖须固定具体 release 或构建工件，不从活动工作树隐式加载。

### 2.2 Raven：拆开 Planner、Validator、Executor、Adjudicator

| 部件 | 实际实现 / 来源 | 复用方式与限制 |
|---|---|---|
| Planner | [PlaybookGenerator](/home/shenzhou/Codes/Evermind/raven/raven/playbook/generator.py:160) 用能力、Skill、MCP inventory 生成/修改草案，校验错误进入修复循环 | 借鉴 `plan(task, capabilities, constraints) → proposal`；普通 DAG 也可由主 Agent 直接提交，不要求专门 LLM Planner |
| 图 schema/校验 | [DagNodeSpec](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_graph.py:42)、[validate_and_order](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_graph.py:291) 校验引用、输入范围与环 | 优先复用规则/测试向量；原实现耦合 Pydantic/Raven context，不直接带入标准库 core |
| 执行器 | [run_dag](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_runner.py:251)、[依赖解锁](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_runner.py:556) 包含并发限制、同 instance 串行、裁决后推进 | 已部署 Raven 时走 adapter；standalone 不复制完整 runner 与 instance registry |
| 裁决与 replan | [AdjudicationDesk](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_adjudication.py:100)、[prepare_replan](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_tool.py:1268)、[apply_replan](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_runner.py:808) | 借鉴新计划与旧计划显式 successor link、保留完成工件；adapter 增加 assignment_epoch，拦截迟到结果 |
| 工件与尝试记录 | [DagRunStore](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_store.py:420) 保存 graph、attempt prompt/output/transcript 和 manifest | 借鉴 attempt 归档；不把历史工件目录当可靠邮箱 |

**不应照搬的两点：**

1. [dag_resume.py](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_resume.py:20) 是读取时状态协调，失去 live owner 的节点可标 interrupted；desk/outbox 仍有内存状态，[index_guard](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_store.py:32) 只作进程内互斥。这不是“进程重启后自动继续执行”的证明。
2. [judge](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_verdict.py:268) 在超时、异常或缺少结构化 verdict 时返回 accomplished=True。OpenA2A 严格验收 profile 必须保留 `verification_unknown`，不能据此发送 accepted；这是接入层语义收紧，不是本轮修改 Raven。

完整 Raven 依赖 Python ≥3.12、Pydantic、LiteLLM、MCP 等，[pyproject](/home/shenzhou/Codes/Evermind/raven/pyproject.toml:1)。因此“借鉴 Raven”优先指规则与宿主 adapter，不是复制整仓成为 V1 依赖。

### 2.3 Orca 与 Arborist-Orca

| 部件 | 实际实现 / 来源 | 复用方式与限制 |
|---|---|---|
| durable inbox | [message-inbox.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/db/messages/message-inbox.ts:32) 分开 unread、undelivered、read、delivered | 通过 CLI/RPC 复用。V1 首选保存 OpenA2A pointer/doorbell，正文权威仍在 spool；原生 inbox backend 另做 conformance，不声称与文件协议等价 |
| RPC 幂等 | [mutation-receipt-store.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/db/mutation-receipts/mutation-receipt-store.ts:37) caller/request ID、payload hash、事务 checkpoint | 借鉴稳定幂等键与冲突检测；RPC receipt 不等于模型内容 ACK |
| PTY 崩溃窗口 | [mailbox-pointer-stage.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/mailbox-pointer-stage.ts:44)、[submit.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/mailbox-pointer-submit.ts:114) 先 reservation、记录 Enter attempted 再提交；不确定时避免自动再敲 Enter | V2 wake adapter 复用宿主提交接口，不能以 timeout 当“没发出” |
| 实例与输入保护 | [mailbox-pointer-submit.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/mailbox-pointer-submit.ts:74) 复核 handle/incarnation/mailbox，idle 或 working 可 queue；[send guard](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/rpc/terminal-agent-send-guard.ts:12) 检查运行/权限 | 复用能力探测与 guard，不用“busy一律拒绝”或“idle一律安全”代替真实协议；尚不是普适的人类草稿检测器 |
| AO inbox+nudge | [inbox-send](/home/shenzhou/Codes/Arborist-Orca/skills/orca-a2a-comm/scripts/orca-a2a-inbox-send.mjs:97) 明确 inbox-receipt-not-delivery，另记 nudge 状态 | 适合作 adapter 原型；映射标准 ID、错误与 wake 能力，不无条件组合两种通知 |
| registry | [agent_registry.py](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/agent_registry.py:41) authority/profile/name 复合键；[拒绝旧观察](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/agent_registry.py:540) | AO 环境直接查询；借鉴 scope/generation。它是绑定观察索引，不是 V3 公网认证 Registry |
| 新鲜寻址 | [by-name resolver](/home/shenzhou/Codes/Arborist-Orca/skills/orca-a2a-comm/scripts/orca-a2a-by-name.mjs:264)、[发送前复核](/home/shenzhou/Codes/Arborist-Orca/skills/orca-a2a-comm/scripts/orca-a2a-by-name.mjs:595) | `resolve → fresh topology → send fence`；缓存 binding_ref 不能成为运行时权威 |
| workflow/验收 | [orca_adapter.start](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/orca_adapter.py:231)、[report](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/orca_adapter.py:515)、[workflow Skill](/home/shenzhou/Codes/Arborist-Orca/skills/arborist-orca-workflow/SKILL.md:290) | 复用任务规格、证据、报告引用；工具输出 advisory，不另建 Orca Task 生命周期/完成裁决 |
| federation | [federation-relay-ack.ts](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/db/federation/federation-relay-ack.ts:34) 持久 relay ACK 与 peer/runtime epoch 隔离 | 借鉴重放水位；其 dispatch/worker_done 语义不是通用 OpenA2A gateway |

**代码与注释不一致处：** AO inbox-send 旧注释说 Orca never wakes recipient；当前 Orca 有 [structured-mailbox-pointer-delivery](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/structured-mailbox-pointer-delivery.ts)。必须按部署版本查询是否自动通知；已有 auto-pointer 时不再无条件 nudge。

### 2.4 三个独立工具

| 工具 | 已有入口 | 可直接复用 | 必须补足 |
|---|---|---|---|
| agent-router | [recommend()](/home/shenzhou/Codes/Agents/agent-router/agent_router/recommend.py:94)、CLI recommend；旧 [route()](/home/shenzhou/Codes/Agents/agent-router/agent_router/router/engine.py:22) 为规则选择 | 库存与 allowed 候选相交、成本快照校验、decision_id、defer/caller_decides | candidate→逻辑Agent/运行实例映射；执行授权；并发安全包装；方法版本协商 |
| agent-costbook | [estimate_snapshot()](/home/shenzhou/Codes/Agents/agent-costbook/src/agent_costbook/offline.py:220)、`ac estimate`、`/v1/catalog`、`/v1/estimates`、`/v1/observations` | 价格来源/快照/公式唯一事实源，离线估算，M7 测量导入 | 实际 usage 采集、任务验收关联；没有实时 quota 查询或 reserve/settle/release 预算接口 |
| agent-handoff | [engine](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/engine.py:16)、[CLI](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/cli.py:310)、[search_sessions](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/search/router.py:13) | search → inspect/distill → send 包装产物；核心 stdlib | OpenA2A envelope/Artifact adapter、来源核验、接管 acceptance；send 本身没有消息投递 |

具体集成缺口：

- router `recommend_with_commands()` 可能调用 JEV 网络后端。V1 不得把它当必需离线步骤；用户已指明目标可直接走身份解析，未启用决策后端时允许 caller_decides。harness 的 build_command 只是生成 argv，Orca 分支带 example 注释，尚不能当已验证启动集成。
- router [KNOWN_METHODS](/home/shenzhou/Codes/Agents/agent-router/agent_router/recommend.py:18) 仅 M0/M1/M2/M4/M6；costbook 已支持新公式集的 M3/M5/M7。adapter 必须取能力交集，不把不支持方法转换成 0 费用。router 共享 index/request 文件尚未提供完整并发事务：首次集成用独立调用目录或单写者。
- costbook [record_observation](/home/shenzhou/Codes/Agents/agent-costbook/src/agent_costbook/store.py:616) 对 Idempotency-Key 及 observation scope 做冲突校验；它是归一化观测导入，不是任意追加每个 span 的流账本。导入按封闭样本窗口批量生成，未知提交结果重投同 key/同 body；修正同 scope 的正文会冲突，不能用换 key 绕过。
- costbook 快照记录哈希使用自身 canonical 规则，router [canonical_records](/home/shenzhou/Codes/Agents/agent-router/agent_router/costbook.py:18) 使用 `ensure_ascii=False`；OpenA2A OA-C14N-1 使用 ASCII 转义。两种 hash 域必须分别保留；成本快照作为原字节 Artifact 包装，禁止重编码后覆盖其 content_sha256。
- handoff 搜索优先 AgentsView；auto 路径失败回退 FTS5，回退范围默认显式路径或当前目录，可能写索引；**不能写成已完成全机搜索**。导出 [仍含 PROPOSED 与 sequence](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/outputs/handoff_envelope.py:44)，adapter 必须保留状态与边的区别。

依赖与分发：router Python ≥3.10、PyYAML/Pydantic，元数据声明 Apache-2.0；handoff 当前工作树 Python ≥3.10、标准库核心、可选 sqlite-vec，元数据声明 Apache-2.0。costbook Python ≥3.12、FastAPI/Pydantic/Uvicorn，且 [README](/home/shenzhou/Codes/Agents/agent-costbook/README.md:144) 明确尚未选许可证。因此当前设计采取独立安装后的 CLI/HTTP adapter；本轮不复制/捆绑其代码，开放分发时需先明确许可。该事项不阻塞本次架构调研。

## 3. 其他值得借鉴的组件

下面的“建议”是基于官方能力的架构判断；未运行这些外部项目的 OpenA2A E2E。网页以本轮访问的 main/stable 文档为依据，正式引入时再 pin release/commit 与许可清单，不根据星数作成熟度承诺。

### 3.1 DAG / durable execution 候选

| 项目 | 已核对能力 | 适合 OpenA2A 的位置 | 不宜作为 V1 底座的原因 |
|---|---|---|---|
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence) | checkpointer 保存 thread 图状态，store 保存跨 thread 数据；内存 saver 不跨重启持久 | 需要 Agent 条件分支、人工介入、状态图时作为可选 scheduler adapter；学习 checkpoint 命名与关联 | 图 checkpoint 不是消息 receipt；需选择持久 backend，不能替代 spool 幂等 |
| [Temporal](https://docs.temporal.io/encyclopedia/architecture/temporal-sdks) | Workflow 历史重放、Worker、Activity 重试/超时；[Workflow 确定性约束](https://docs.temporal.io/workflow-definition) | V3 多机、长周期、可靠等待与版本化恢复的候选；LLM/外部副作用放 Activity | 增加 Service、存储、Worker 与版本兼容运维；不是最小本地文件协议 |
| [Prefect](https://docs.prefect.io/v3/concepts/tasks) | task 状态、缓存、重试及 [task runners](https://docs.prefect.io/v3/concepts/task-runners) | Python 批处理/数据作业插件 | 异构交互会话、ownership、人工验收仍需自建；本案优先级低于 Raven/LangGraph/Temporal |

推荐：先参照 Raven 定义薄 `Planner/Validator/Scheduler` 合同；需要图运行时则选已有宿主之一。只有跨机持久执行成为真实瓶颈时评估 Temporal，不先做兼容所有引擎的大框架。

### 3.2 协议与 Session Delivery

| 组件 | 可借鉴或直接使用的部分 | OpenA2A 仍需实现 | 推荐阶段 |
|---|---|---|---|
| [AgentWorkforce/relay SDK](https://github.com/AgentWorkforce/relay/blob/main/packages/sdk/README.md) | session `receiveMessage`、DeliveryRunner、明确 delivery receipt 与 idempotency-key，harness-driver 与 SDK 分离 | 将它的 accepted/delivered/deferred/failed 精确映射到本协议；delivered 不自动等于 processed；使用它的持久层时避免双写第二消息权威 | 接入设计参考或可选 backend；不是 V1 强制依赖 |
| [官方 A2A Python SDK](https://github.com/a2aproject/a2a-python) | 复用外部协议模型、客户端/服务端、异步 transport；按需要选择 HTTP 等 extras | OpenA2A Message/Receipt ↔ 外部 Message/Task/Artifact 的映射与互操作验证；外部 Task completion 不直接等于本地 Reviewer 接受 | V3 gateway |

AgentWorkforce 的产品叫 Agent Relay；本机用户要求的上下文工具叫 **agent-handoff**，两者必须在依赖名和文档中分开。外部 SDK 的“存在持久消息能力”不证明与 RFC 的 TTL/lease/fencing/目录协议相同。

#### Relay 与 Orca 的比较及吸收决定（2026-09-27）

结论：**完整 Agent Relay 的消息服务 + DeliveryRunner + harness-driver，与 Orca inbox + terminal/structured delivery 属于同类系统能力；Relay SDK 单独只是其中的公共接口和客户端层。** 它也不是本机负责上下文蒸馏的 agent-handoff。

| 比较面 | Agent Relay 官方 SDK 描述 | 本机 Orca 源码证据 | 吸收决定 |
|---|---|---|---|
| 持久消息 | identity、inbox、DM/channel/thread、read state | SQLite inbox；read/delivered 分离，mutation receipt 去重 | V1 保留既定 spool；不再叠加 Relay 持久层 |
| 会话接入 | `AgentSession.receiveMessage(message, context)`；DeliveryRunner；driver 独立负责 PTY/进程生命周期 | terminal pointer 与 structured session 两种路径；Orca 并非只能敲终端 | 借鉴通用 SessionAdapter 合同，让 Orca、独立进程及自建 Agent 使用一致入口 |
| 投递时机 | 显式能力 `immediate/next-tool-call/on-idle`、queue；返回 delivered/deferred，携带 deliveryId/availableAt | stage/submit 与 runtime fence；确认 idle/working 等状态后受保护提交 | 借鉴能力声明与 deferred 结果，区分“暂不接收”和“失败”，减少盲目重投 |
| 防重复与恢复 | 文档提供 idempotency key 与 delivery receipt | reservation、write/Enter attempted 先记账；不明提交结果不盲目重复 Enter | 延续 Orca 已核对的防重复边界；不能仅凭 Relay 文档声称其具备相同崩溃保证 |
| 部署 | TypeScript SDK、消息服务与可选 harness-driver | 已有 Orca runtime 与数据库 | 均为可选宿主适配；V1 不新增 npm/Relay 服务依赖 |

Relay 能力来源：[SDK 官方说明](https://github.com/AgentWorkforce/relay/blob/main/packages/sdk/README.md)。Orca 对照：[inbox](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/db/messages/message-inbox.ts)、[stage](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/mailbox-pointer-stage.ts)、[submit](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/mailbox-pointer-submit.ts)、[structured delivery](/home/shenzhou/Codes/Tool_dev/orca/src/main/runtime/orchestration/structured-mailbox-pointer-delivery.ts)。比较依据为文档和源码阅读，未做两个产品的运行对测。

拟议 SessionAdapter 输出 `{status: delivered|deferred|failed|unknown, delivery_id, retry_after?}`，并声明支持的接收时机。它属于会话注入结果，不替代 spool claim 或业务 processed。`delivered` 只表示适配器定义的会话接收点；`deferred` 延后到允许时机；`unknown` 查询/对账而非自动重复终端提交。这样可统一接入能力而保留各宿主的安全投递机制。此合同是待实现的借鉴结果，不是已引入 Relay SDK。

### 3.3 存储、通知与校验

| 组件 | 借鉴点 | 引入判断 |
|---|---|---|
| [Portalocker](https://portalocker.readthedocs.io/en/latest/) | 跨平台 OS 锁、超时、错误处理；平台文档说明网络文件系统锁的限制 | 可作互测基线/可选锁 adapter；不是租约、原子事务、power-loss durability 的替代品。V1 保留标准库实现，不能顺手引入 RedisLock |
| [watchfiles](https://github.com/samuelcolvin/watchfiles) | Rust Notify 驱动的文件事件、Python 同步/异步接口 | V2 可选：变化事件只触发 rescan，不能变成消息账本。新增二进制依赖，不进入零依赖 V1 |
| [python-jsonschema](https://python-jsonschema.readthedocs.io/en/stable/) | Draft 2020-12 schema 校验与错误定位 | 优先作为开发/互操作测试依赖。V1 自带 validator 与其交叉核对；digest、重复键、授权、TTL 仍需单独检查 |
| [Hypothesis stateful testing](https://hypothesis.readthedocs.io/en/latest/stateful.html) | 生成状态操作序列和缩减失败案例 | 作为开发依赖生成 send/claim/renew/ack/recover/GC 序列，对照参考状态机；另写真实子进程 kill 与 I/O 故障注入，状态测试库本身不会模拟掉电 |

不建议为“借鉴成熟项目”把四个库全部变成运行依赖。需要借鉴的是经过验证的边界和测试方法，而非增加安装步骤。

### 3.4 观测与身份安全

- [OpenTelemetry messaging conventions](https://opentelemetry.io/docs/specs/semconv/messaging/messaging-spans/) 可供 send/process/settlement spans、批处理因果 links 和错误属性建模。V1 先输出有界结构化日志；OTel SDK/exporter 为可选 adapter，不要求 Collector。OpenA2A UUID trace_id 作为业务关联属性保存，W3C trace context 单独管理；日志不保存 claim_token/secret/完整私有 payload。
- [cryptography 的 Ed25519 API](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/) 可直接承担 V3 签名/验签原语。它不替代租户、key_id 绑定、撤销、权限或 replay 策略；沿 RFC 既定签名字节规则集成，不自行实现密码学。

## 4. 比再写一个 Planner 更优先的新组件

| 优先级 | 应补组件 | 具体职责 | 可借鉴来源 / 必须自建部分 |
|---|---|---|---|
| P0 | backend conformance adapter | 标准化 message/attempt/receipt 错误与能力报告；区分 file-spool、Orca structured inbox、terminal-only | Orca/Relay contract；语义转换与 contract tests 自建 |
| P0 | 能力和实例解析器 | 逻辑 ID、canonical name、runtime binding 分开；发送/执行前检验新鲜度 | A-O registry + Orca topology；standalone UUID 映射自建 |
| P0 | 执行幂等与 ownership 交割 | message claim、task assignment、业务副作用幂等分别持久；旧 epoch 不提交 | Raven/Orca 调度约束；外部业务操作的幂等/fencing 必须按资源实现 |
| P0 | 工件与上下文打包 | hash、大小、覆盖范围、source refs；目标可读取后才接受 handoff | agent-handoff 输出为原料；blob manifest 与安全导入自建 |
| P0 | 故障/兼容测试集 | 认领返回前崩溃、ACK 丢失、旧实例恢复、坏 JSON、GC | Hypothesis + 各仓现有测试思路；本协议验收 oracle 自建 |
| P1 | 计费观测与结果归因 adapter | provider usage → task/attempt/candidate；幂等导入，失败成本保留，成功口径统一 | agent-costbook observation 接口；消息与消费日志的关联采集缺口需补 |
| P1 | 能力证据与路由反馈 | declared/observed/verified 分开，带版本、任务类型、样本窗口 | router catalog + 验收证据；不能让单次成功自动更改全局能力分数 |
| P1 | backpressure / cancellation | 队列限额、任务拒绝/延期、取消确认、旧 worker 撤权 | Orca input guard、DAG cancel；文件侧单独实现，不把断连接当取消 |
| P1 | 统一事件导出 | message/attempt/task/decision/handoff/observation 串联；状态可解释 | OTel conventions；轻量 JSON 事件导出与脱敏自建 |
| P2 | 标准协议网关与网络信任 | Agent Card、网络传输、权限、签名、租户隔离 | 官方 A2A SDK + 成熟密码库；协议/身份映射自建 |

P0/P1 是建设顺序，不代表这些都必须同一版发布。尤其“执行幂等”不能伪装成通用事务引擎：核心只提供 contract 与示例，真实资源端仍要实现自己的安全提交机制。

## 5. 三个工具的组合合同

下面是 **OpenA2A adapter 的拟议合同**，不是三个仓已经存在的新 API，也不是要求新增三个 daemon。

```text
TaskRequest + permission/budget constraints
  → IdentityResolver 列出可用候选与当前绑定证据
  → CostAdvisor 使用固定 costbook snapshot 提供可追溯估算（可选）
  → AgentSelector 调用 router，返回建议或 caller_decides（可选）
  → Task authority 授予 task/assignment_epoch
  → HandoffPackager 使用 agent-handoff 产物构建 Artifact + handoff payload
  → OpenA2A durable send
  → WakeAdapter 使用宿主安全唤醒（可选），receiver poll/claim
  → executor 处理 → result_reported → verifier → authority accepted
  → UsageCollector 关联实际执行成本，CostObserver 导入 costbook（可选）
```

| Adapter | 输入 | 输出 | 必须保留的边界 |
|---|---|---|---|
| `IdentityResolver` | scope、canonical/UUID target、operation | stable identity + binding observation + capabilities + freshness | A-O registry 只给观察，runtime fresh check 给当前实例；推荐后到发送前还要复核 |
| `AgentSelector` | task、allowed candidates、inventory、可选 cost evidence | decision_id、selection|null、fallback、candidate_id | 不执行、不替代 task authority，不热换已有 session；selection 后离线可选择等待而非擅自重新分配 |
| `CostAdvisor` | snapshot bytes/hash、publisher、method、task profile、预测 usage | decimal 估值、currency、formula_version、snapshot provenance、missing/conflict | 估值不等于实际成本；unknown 不等于 0；订阅摊销/API-equivalent/cash 不相加 |
| `HandoffPackager` | source refs、固定切片、任务状态与边界 | handoff_id、reviewed decisions、coverage、Artifact manifest | 不传播私有 session credential；不自动接受 PROPOSED；不接管任务所有权 |
| `ExecutionAdapter` | 明确授权的 task、assignment_epoch、idempotency_key | result/evidence/usage refs、外部 runtime IDs | OpenA2A lease 不是外部执行取消；重复 poll 不重复创建 runtime task |
| `CostObserver` | 封闭观测窗口、task/attempt、已核验 outcome、实测 cash/usage | observation_id 或 conflict/pending | `processed` 不是 accepted；失败/重试成本在分母，成功任务去重；写入需要 costbook 授权 |

关联键应在本地 adapter ledger 及应用 payload 中持久保存：`task_id`、`assignment_epoch`、`message_id`、`execution_attempt_id`、`decision_id`、`candidate_id`、`snapshot_id`、`handoff_id`、`artifact_hash`、`observation_id`。其中邮箱 `delivery.attempt` 是认领尝试，**不是**模型调用次数或计费 attempt；不能直接据此计费。

预算如果要求强约束，另设任务 authority 拥有的 BudgetReservation 合同：按 task/assignment 预留上限，重试检查余量，结算实际值并释放剩余；costbook 仅提供计算。当前未要求 V1 实现全局预算分布式锁，因此默认先提供 advisory estimate，不能宣传硬性成本封顶。

最小验证场景：指定 worker 时即使 router/costbook 不在线也能发送；router defer 不触发隐式模型调用；handoff 缺工件返回 blocked；Orca auto-pointer 环境只唤醒一次；Raven judge unavailable 不提升 accepted；重复消息不重复建立 execution_attempt；重复观测导入不重复计入成本。

## 6. 实施顺序与本轮边界

2026-09-27 决策更新：统一 PlanSpec 与确定性校验，不强制 PBG，不为归一化追加模型调用；用户认可多种计划来源。V3 在实际需要远端 A2A 时再启动，目前暂缓。Hypothesis 建议于 spool 实现阶段作为开发依赖引入，仅测试、不进运行时；本轮未安装。详见 [RFC 计划成本与验收](../rfcs/0001-opena2a.md)。

先实现 standalone 两个 Agent 的 offline→claim→ack→receipt 和故障恢复，再接 agent-handoff 完成跨品牌上下文接续。随后把 router/costbook 作为可选建议与观测层接入，最后连接 Orca/Raven 的运行控制面。

在 Orca 部署中复用现有 runtime 的 task/inbox 语义；在 standalone 部署中使用文件邮箱。同一业务可以经网关连接两个域，但单条本地记录不能同时由两套 storage state machine 裁决。网关各自维护不同跳次的 outbox/inbox，并显式保留 origin_message_id 与外部 ID 映射。

本次只更新调研与架构：未复制其他仓代码，未运行模型、修改全局安装、启动 daemon、写入中央注册表或投递实际 A2A 消息。源码里存在测试与本轮实际运行测试区分记录，不能把阅读测试文件报告为测试通过。


## 7. 本轮核对记录

三路只读调研完成后，主 Agent 抽查了 Raven judge/resume、Orca pointer submit、A-O registry schema、router 的推荐/快照、costbook 的观测写入和 handoff search 路由。独立复核了三个工具的集成合同，结论为无阻断问题。

文档检查：本地 Markdown 链接目标、JSON 示例解析、Python 片段语法、代码围栏配对与占位符清理。未重跑各源仓测试，未验证真实模型派发、跨品牌接力或成本节省效果；本轮不沿用上一轮的原语测试结果作为新增 adapter 的测试证据。
