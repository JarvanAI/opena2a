# OpenA2A 开发对齐草案

> **2026-09-30 范围更新：本文原有 CLI/Skill 产品规划已被 [Agent OS 产品范围](0004-agent-os-product-scope.md)取代。当前产品 V1 是注册 Agent 分类 WebUI，产品 V2 是 Run DAG 展示。以下保留为此前的设计记录，不应据此启动通信内核开发。省 token 的委派偏好和中文沟通约定继续有效。**

日期：2026-09-27。状态：与用户对齐目标/调用合同/版本范围；不是已冻结实现计划。详细消息语义沿用 RFC 0001，M0 范围沿用通用核心里程碑 M0-core-local；如出现冲突须先作明确决策，不静默改协议。

## 1. 产品目标与使用者

让互不共享进程、上下文或厂商 SDK 的 Agent，以很小的接入成本，在本地完成可恢复、可追踪的结构化任务与工件交接。安装 Skill/轻量 CLI 后可以向已知逻辑身份发信、取信、返回结果。离线目标也能收存消息；接收与执行需要宿主真的获得运行机会。

这里的轻量指 core 的运行依赖与部署；不等于模型、科学工具或宿主程序不需要安装。Skill 本身不会唤醒停止的模型。消息送达、执行成功与业务验收分别记录，不做 exactly-once 或自动智能协作的笼统保证。

| 调用者 | 入口 | 输入 | 输出 |
|---|---|---|---|
| Coding/研究 Agent | open-a2a Skill → CLI | 目标身份、operation、参数、业务键、scope、TTL、工件引用 | durable stored/冲突/失败；后续结果与回执 |
| Python/Bash 工具 worker | CLI；后续薄 Python API | 自己的不可变实例引用、poll/renew/ack 请求 | envelope、claim/lease、明确状态和错误 |
| Supervisor / workflow | 同一协议入口 | 已授权任务、目标、验收标准引用 | 消息/执行证据；自行决定下游解锁 |
| 本机操作者/测试/运维 | init/resume/list/status/doctor/recover | 身份或精确消息 ID | 可诊断状态、恢复结果；不自动接管任意会话 |

## 2. 输入与输出的四个层次

1. 用户意图由调用 Agent/Planner 理解；core 不调用 LLM 将自然语言生成计划。
2. 请求：RFC `opena2a.task/1` 的 operation、arguments、idempotency_key、acceptance；外层带身份、message_id、trace_id、scope、TTL、digest、工件列表。
3. 投递输出：stored 只表示持久接收；poll 返回 claim/lease 不证明模型已经读到；ack/终态 receipt 只报告处理结果。不同业务键由应用定义。
4. 执行输出：结果摘要、outcome、evidence/hash 引用；业务 authority/Reviewer 单独接受或拒绝。Core 不因 outcome=succeeded 直接解锁 DAG。

重试同一投递沿用 message_id 与 envelope 字节；不同消息携带相同业务键是否复用产物由调用应用处理。大内容放工件，小消息传引用；不能把 scope/name 当任意文件路径或 shell。

接口仍以 RFC §9 为准：send_message、poll_inbox、ack_message；辅助 init/resume、list/status/doctor、renew/recover/flush_receipts、blob。M0 对 schema/receipt_policy/profile 明确支持子集；不对外伪称完整 V1。

## 3. 架构与权威分工

```text
调用 Agent / Supervisor / 普通程序
              │
       Skill / CLI / 薄 API
              │
 envelope + identity + spool + lease + receipt + blob
              │
        本地持久文件系统

旁路：Orca/其他宿主适配器 → 通知或会话投递
上层：Planner/router/costbook/handoff/workflow → 可选集成
未来：V2 IPC 通知；V3 网络传输与认证
```

Core 不依赖 Orca，不复制 Orca 的运行控制面。默认 file-spool 是单一消息权威；未来 Orca-native backend 须单独通过一致性合同，不能双写两个可独立认领的正文账本。宿主/进程状态、消息状态、业务任务状态有各自权威。

静态本地 Card/已知目标足够支持首次集成。Agent 名称到稳定 ID 的本地解析与能力声明不等于公网发现或真实能力认证。在线/忙碌状态不能仅凭 Card 文件推断。

## 4. 版本、功能与验收

| 版本 | 可交付行为 | 核心验收 |
|---|---|---|
| M0 / m0-local/1 | 单机 Linux 同 UID；CLI/Skill 最小接入、身份恢复、持久 send/poll/ack、lease/fence、terminal receipts、blob；无 GC | 独立 CLI 与两真实品牌基本交接；离线结果不丢；同 ID 冲突与重复；旧 ACK 拒绝；坏工件拒收；无应用仓依赖 |
| V1.0 | RFC 完整本地 profile；更完整参数/schema、恢复/死信/GC、安装与诊断、跨平台能力说明 | RFC V1-01–21；Linux/macOS/Windows 实测后分别声明支持，不以 Linux 测试替代其他 OS |
| V1.x 可选集成 | 独立 handoff importer、router/costbook、Orca/A-O/Raven adapter；实际能力按工具版本协商 | 精确地址/实例；未知投递不盲重敲；不双唤醒；估价 unknown 不记零；结果 processed 不等于任务 accepted；不追加必需模型调用 |
| V2 | 可选本机 daemon/IPC、presence、实时事件与流式会话/RPC | daemon 退出不阻断文件投递；漏通知 rescan；presence 过期 unknown；流可重连且背压有界；明确机器负载下延迟指标 |
| V3 暂缓 | 仅实际需要远端 A2A 时启动 TLS/身份/网络网关；异协议转换按对端需要 | 断网后同 ID 重试收敛；租户/签名/撤销有效；授权明确。注册、广播/竞标/分布式 DAG 另按需求选择 |

Milestone、产品版本、wire protocol version 分开。V2/V3 不自动改 wire 1.0；协议不兼容改动需要新的版本协商与迁移。

## 5. 独立开发边界

用户最新决定：RR/AO Demo 完全交给 rr-v1-suborc，本仓不再提供专门支持、双仓联调或持续更新通知。此前的 Demo 方案不再随本仓维护，RR 接手者自行维护其有效需求。

OpenA2A 以通用请求/结果/工件为验收载荷，不等待科学计算、Orca 界面或另一仓实现。核心仍独立于 Orca；宿主适配可选，不因 Demo 使用 Orca 而将其变成产品依赖。

## 6. 省 token 的执行分工

用户明确偏好：低复杂度任务优先 gpt-6-sol subagent 或 grok CLI；本会话保留架构与最终判断。

- 适合委派：路径修正、fixture/schema 验证、CLI 参数层、文档同步、已有明确合同的测试和重复性实现。
- 主 Agent 负责：状态机/崩溃一致性、身份与租约语义、跨层边界、需求取舍和审查结论。机械实现可委派，但可靠性责任不外包。
- 小任务使用最小上下文任务包：目标、文件范围、合同、验收、禁止事项；无需 fork 完整历史。
- 先使用已可用的 gpt-6-sol。Grok 使用前检查现有 CLI、隔离 cwd、预算/超时和产物合同，不为了省 token 新造一套复杂调度器。
- 少量并行独立任务、明确文件所有权；禁止多 Agent 同时改同一状态机。独立复核聚焦 diff 和证据，不重复整份调研。

## 7. 已确认的首版边界

用户明确选择 A：V1 保证离线投递，目标运行后取信、处理并返回回执；自动启动/唤醒目标 Agent 是可选宿主能力，不是 V1 基础保证。Skill 自身不产生模型执行机会，不将持久存信描述成已唤醒或已读。

M0 先 Linux、V1 跨平台、V3 按实际远端需求启动的既有约束继续有效。该决定关闭自动启动/唤醒的产品范围待决项，工程接口细节由实现与测试收口。

## 8. 当前产品入口

首版以 Skill/CLI 为入口，无强制 GUI。Orca 可以作为未来已有宿主适配，但 RR 的界面选择不再约束本仓。当前 M0 见 [本地通信核心](../milestones/M0-core-local.md)。

## 9. 首次实现前的接口收口（草案）

只读核对发现以下合同需先写出精确样例，再实现；不需要人类裁决生物或 Demo 场景。

- init/resume：区分未运行身份的预注册与创建当前实例；inactive 输出 null instance、generation=0，不生成可认领凭据。确定返回 Card、不可变 instance_file 的格式和创建文件失败后的恢复行为，禁止覆盖旧会话引用。
- poll/claim 文件：poll 的 messages 元素保留 RFC shape；Skill/客户端从所选元素提取 message_id、generation、claim_token，并从本次调用持有的不可变 instance_ref 取得 consumer_instance_id，保存为私有 claim JSON，再将该文件交给 ack/renew。不得读取共享 Card 来替换调用者实例。需定义接收字段白名单、原子保存、权限、多消息一条一文件及保存失败的处理。不得为方便把 token 写入公共事件日志。
- blob put：只导入调用者显式选定的普通文件；明确 symlink 拒绝、读入过程 hash/size 与限额、name 默认 basename 且仅显示、media_type 默认 application/octet-stream、同内容返回相同 Artifact、I/O 与 quota 错误。内容寻址不等于信任来源。

实现前把上述条款并入 RFC 和黄金样例；本节尚不是声称存在对应 CLI。下一步是核心合同细化与独立实现计划，不恢复 RR 联调。

## 10. 面向用户的语言约定

给用户审阅的设计、实现计划、验收说明与进展报告使用中文；代码、命令、文件路径、API/协议字段名保持原文。技术名词首次出现时按需要补中文解释。
