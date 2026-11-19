# M0 — 独立本地通信核心

> **2026-09-30 状态：技术储备，当前不执行。** 本里程碑已被新的产品 V1/V2 范围取代，见 [Agent OS 产品范围](../planning/0004-agent-os-product-scope.md)。文件邮箱并非 WebUI 首版的前置条件。

状态：开发规划；尚无可安装实现。本文取代 RR 联合里程碑。与任何 Demo 仓、科学工具或 GUI 无依赖。

## 目标与边界

任意已运行的 Agent 或程序，通过 Skill/CLI，向预注册的本地逻辑身份离线投递结构化消息；接收方后来运行时可以认领、处理并返回持久结果。核心只管理身份、消息、租约、回执和工件，不执行任意 shell、不代替业务验收。

首个验证环境为 Linux 本地文件系统、单账户信任域、Python 标准库运行时。wire 版本仍为 RFC 1.0，profile 为 m0-local/1。跨平台是 V1 目标；M0 不宣称完成。用户已明确选择 A：自动启动/唤醒为可选宿主能力，不纳入 V1 基础保证；目标运行后显式取信。

## 必须交付

- 严格 envelope/摘要/schema 校验与黄金向量。
- init/resume、不可变会话实例引用、离线预注册、静态 Card 查询。
- send_message/poll_inbox/ack_message；renew/status/recover/flush_receipts。
- 原子持久写、短锁、claim/lease、旧实例 fencing、有限重试/过期/死信。
- 持久终态回执与 outbox 恢复，重复/冲突分别返回。
- blob 导入与读取校验；消息只携带 hash 引用。
- 通用 Skill、CLI 文档、doctor 和测试报告。

M0 无 GC，保留完整终态与去重记录；receipt_policy 支持 none/terminal，其他 profile 能力显式拒绝。无 daemon、网络、PBG、动态模型路由、计费服务或 GUI。绝不为简化而改变消息至少一次、业务幂等由应用负责的语义。

## 通用验收载荷

使用固定文本或小型 JSON 工件；worker 校验/转换工件后返回摘要和 hash。它是确定性程序，不冒充 Agent。真实双品牌测试另行执行：一个会话发送，一个不同品牌会话取信并返回结果；不依赖科研领域知识。

## 验收条件

1. 合法 envelope 解析/摘要正确；非法 JSON、篡改、越界路径和未知目标拒绝。
2. 目标离线时 send 持久成功；稍后 poll 获得同消息。
3. 并发重复 send 不多入队；同 ID 异正文 conflict；并发 poll 至多一个有效 claim。
4. lease 过期重领后旧 ACK 被拒绝；resume 后旧实例不能重新 poll/renew/ack。
5. 在记录提交与目录投影边界故障后 recover 收敛，无半写结果暴露。
6. 终态已提交而回执尚未投递时，恢复同一个回执，不丢结果或产生回执环。
7. 工件 hash/size 不符拒绝读取；结果 processed 与业务 accepted 明确分开。
8. 两种真实 Agent 经同一 CLI 合同交接成功；未获得真实会话证据时只能称程序协议自测。
9. core 在不安装 Orca、科学库、模型 SDK 的环境运行；测试依赖与运行依赖分开。

每项保存执行命令、环境、实际结果。状态机性质测试可使用 Hypothesis 开发依赖；真实多进程/故障注入独立执行。不承诺任意副作用 exactly-once。

## 开发顺序

1. 冻结 CLI 输入/输出及 identity/blob 辅助合同，补合法/冲突/过期样例。
2. codec/validator 和身份存储；最小 send→poll→ack 的无模型闭环。
3. 认领、崩溃恢复、回执 outbox 与故障测试，不让临时 happy path 冒充完成。
4. Skill/doctor、真实双品牌接入和 M0 证据；之后推进 V1 GC/跨平台及可选适配。

架构、持久化边界与最终审查由主 Agent 负责；机械实现、fixture 和文档优先 gpt-6-sol 或已有 Grok CLI，使用最小上下文与独立文件所有权。
