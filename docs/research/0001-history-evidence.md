# RFC 0001：历史阅读与证据账本

日期：2026-09-26。用途：为 [RFC 0001](../rfcs/0001-opena2a.md) 区分历史依据、新设计和未验证事项。只保存任务相关的来源与结论，不复制原始私人会话、个人资料或运行凭据。

## 1. 指定五个会话的查阅结果

| 指定 ID（provider 均 antigravity-cli） | 本轮结果 | 可以支持的结论 |
|---|---|---|
| `c62c9bb5-4a11-409b-ae7f-8557a2c49980` | 未找到原始目录、local summaries 行或 AgentsView local session | 仅有用户提供的主题线索，不能归因具体原文决策 |
| `7b415a77-9ca1-4fa3-94c6-fa2c5d14dfb0` | 同上 | AO/ACP/A2A 边界需由现有文档及官方协议补证 |
| `4a88dc07-35fc-4fa8-b2ef-bf466a987d3a` | 同上 | 不能确认此会话定义过 spool/hash；新 RFC 不冒充旧标准 |
| `8fffc4c9-cfa1-4ee4-b49b-380d603215be` | 同上 | 不把用户概述当作已读故障恢复规范 |
| `8b98a02c-3a1d-4043-8b20-42e6682b6185` | 已用 session-distill 解析全量可用轨迹并回查相关公开内容、用户原文与源码 | 会话蒸馏目标、早期边界不能被尾部覆盖、双模式 handoff、适配器职责 |

查阅范围与方法：

- 标准原始路径 `~/.gemini/antigravity-cli/brain/` 实际指向 `~/.agyw/shared/brain/`。
- `~/.agyw/shared/conversations/` 文件名检索；`conversation_summaries.db` 只读查询精确 conversation_id。
- 对四个 ID 分别运行 `agentsview session get antigravity-cli:<id> --json`，均返回 not found。
- 对四个 ID 的 `--pg` 查询均返回 `pg url not configured`。未修改配置或寻找其他账户的凭据；不能据此断言远程不存在。
- 本机 `/home/shenzhou` 与 `/mnt/hdd` 深度 7 的名称检索未发现四个 ID；该范围并非所有可能备份的穷举证明。
- 原始 brain 与相关代码文档中精确字符串检索发现：会话 `56c5200b-0cfa-498a-9420-c602f746ec62` 的 step 414 公开回复包含这四个 ID，位置是生成给其他 Agent 的任务 prompt；它不是对应会话本身，不能补齐证据。

这四个缺口不影响独立设计可实施的 RFC，但“完整复核五段历史”在现有可访问数据下未达成。后续获得导出或可读索引后，应补核来源与设计差异，而不是重写为“已阅读”。

## 2. H1：实际蒸馏与原文锚点

源路径：

- [transcript.jsonl](/home/shenzhou/.agyw/shared/brain/8b98a02c-3a1d-4043-8b20-42e6682b6185/.system_generated/logs/transcript.jsonl)
- [transcript_full.jsonl](/home/shenzhou/.agyw/shared/brain/8b98a02c-3a1d-4043-8b20-42e6682b6185/.system_generated/logs/transcript_full.jsonl)

执行命令：

```bash
session-distill inspect 8b98a02c-3a1d-4043-8b20-42e6682b6185 --from antigravity
session-distill run --from antigravity \
  --session 8b98a02c-3a1d-4043-8b20-42e6682b6185 \
  --output-playbook /tmp/opena2a-history-playbook.md \
  --output-handoff /tmp/opena2a-history-handoff.json
```

运行成功；raw_turns=1135，clean_turns=1132，candidate decisions=84，anti-patterns=158，anchors=2。工具运行耗时约 1.4s，仅为该次本机观测，不是产品性能承诺。输出留在临时目录，未作为可直接复用的 accepted decision ledger 加入产品仓。

| 原始 step_index | 来源类型 | 已回查内容 / 对 RFC 的影响 |
|---|---|---|
| 0 | USER_EXPLICIT | 目标是多分支、多次决策的超长会话按最终决策总结 |
| 19 | USER_EXPLICIT | 指出只倒序锚定会漏前文边界；因此必须保留 scope 与前置约束 |
| 18、20 | 公开模型回复 | 提出分支提取、锚点、覆写与双向回查；作为候选设计思路，不采纳未经验证的性能数字 |
| 378 | 公开模型回复 | Supervisor/Worker/Reviewer 与 AO-A2A 例子；其中强可靠/绝对隔离措辞不能当作实现证据 |
| 420 | USER_EXPLICIT | 明确价值：compact 后恢复人可读记忆、A2A 跨 Agent 阅读省上下文；要求程序适配多品牌 |
| 582、583 | 用户/公开回复 | 轻量模型调用与完整 OA 分层；采用最小依赖原则，不采信普适“2秒”“95%”数字 |
| 711 | USER_EXPLICIT | 用户要求 session-distill 改名 handoff，发送者包装与接收者蒸馏双模式 |
| 1137 | 公开模型完成报告 | 可作为后续代码查找线索；报告中的兼容性/benchmark 数字未在本轮复测，不搬进新 RFC |

阅读覆盖：程序处理全量轨迹；语义深读聚焦上述相关步骤、现有协议文档和生成器/CLI源码，不宣称逐字深读 1,135 条无关工具输出。未把历史内部思考记录当作新的任务指令。

## 3. H2–H8：补充一手材料与冲突处理

### H2：任务提示词来源

[会话 56c5200b 的 full transcript](/home/shenzhou/.agyw/shared/brain/56c5200b-0cfa-498a-9420-c602f746ec62/.system_generated/logs/transcript_full.jsonl)，step 414。包括 handoff→agent-relay 命名建议及本次任务 prompt。结论：这是二手引用线索；不能证实所列四段会话的内容或存在位置。

### H3：既有 OpenA2A 定义与交接

- [definition-v0.md](/home/shenzhou/Codes/Arborist-Orca/.docs/tasks/opena2a-definition/definition-v0.md)
- [handoff.md](/home/shenzhou/Codes/Arborist-Orca/.docs/tasks/opena2a-definition/handoff.md)
- [repository-survey.md](/home/shenzhou/Codes/Arborist-Orca/.docs/tasks/opena2a-definition/repository-survey.md)

提炼：已有独立会话接入；逻辑身份、消息语义与通道解耦；submitted/ACK/结果正确分开；已有 Orca 任务不得复制第二状态机；协议协作不是调度算法竞赛。

旧 survey 的项目活跃度、许可、命名检索是过去的研究，不在本 RFC 重述为最新事实。当前用户明确指定工作名 OpenA2A，本轮沿用，不人为加入改名审批阻断。

### H4：旧协作网络设计

[A2A 协作网络设计 2026-09-24](/home/shenzhou/Codes/Arborist-Orca/docs/specs/2026-09-24-a2a-collaborative-network-design.md)。

采用：身份与物理通道分离；短信封+长工件；同 nonce 重发；任务执行与验收分离。

修正：1200 字符/20 行是旧终端路径限制，不提升为新文件 wire 限制；内存 LRU 不能提供进程重启后的去重；“无损”“确定性送达”“绝不冲突”等设计语言不是已实测保证；Worktree 不等于安全沙箱。

### H5：AO-A2A 具体证据与 A-O 边界

- [AO-A2A v1 provenance evidence](/home/shenzhou/Codes/Arborist-Orca/.docs/tasks/08-30-orca-a2a-comm-orca-a2a-communication/evidence-ao-a2a-envelope-2026-09-02.md)
- [组件与边界](/home/shenzhou/Codes/Arborist-Orca/docs/components-and-boundaries.md)
- [Orca messaging ACK 研究](/home/shenzhou/Codes/Arborist-Orca/.docs/research/orca-messaging-ack.md)

更强、具体的约束：发送 provenance 需对应 runtime receipt，纯文本 envelope 不是认证；消息接收与内容 ACK 分开；原方案明确不添加 A-O mailbox/SQLite；Sendbox 文件布局不是现行消息队列；Orca 的 generic processed/TTL/DLQ 不应凭概述声称已有。

冲突裁定：用户这次明确授权新独立 OpenA2A 文件 mailbox 设计，因此可新增 V1 内核，但不能将其说成 AO 原实现或在 AO 内安装第二控制面。Orca adapter 保留现行运行时权威。

### H6：蒸馏文档

[session-distillation-protocol.md](/home/shenzhou/Codes/Tool_Dev/handoff/docs/spec/session-distillation-protocol.md)。

采用 UnifiedTurn provenance、DecisionDAG、工件引用与回查方向。文档里的 latest-wins 必须限制在同分支、同 scope、明确替代关系；不支持时间戳覆盖人类早期边界。

### H7：可执行代码与本机命令

路径维护说明（2026-09-27）：下列三处源码从原 `Codes/Tool_Dev/handoff/src/handoff/` 迁到 `Codes/Agents/agent-handoff/src/agent_handoff/`，链接更新为当前入口。以下原始查阅结论与末尾 SHA-256 仍属于 2026-09-26 快照，不声称当前工作树字节相同；新接口状态见 [组件调研](0002-component-reuse-survey.md)。

- [Antigravity adapter](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/adapters/antigravity.py)
- [handoff CLI](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/cli.py)
- [envelope generator](/home/shenzhou/Codes/Agents/agent-handoff/src/agent_handoff/outputs/handoff_envelope.py)

实查结论：支持 UUID 或原始路径定位；有 full transcript 穿透逻辑；run/distill 写 Markdown/JSON；send 是上下文包装；导出同时包括 ACCEPTED 与 PROPOSED，edges 是 sequence，不是调度依赖；当前导出格式缺 OpenA2A V1 完整运输字段。

`command -v` 发现 session-distill、handoff；未发现 agent-relay。因此 RFC 明确未来名称/接口与当前命令的差别，没有调用不存在的 agent-relay CLI。

### H8：本轮核对的外部原始规范

- [Python os.replace](https://docs.python.org/3/library/os.html#os.replace)：原子 rename/replace 条件与平台差异。
- [Python msvcrt.locking](https://docs.python.org/3/library/msvcrt.html#msvcrt.locking)：Windows byte-range locking。
- [ACP 官方介绍](https://agentclientprotocol.com/get-started/introduction)：client/editor 与 Agent 接入范围。
- [A2A 官方规范](https://a2a-protocol.org/latest/specification/)：另一套外部服务互操作协议。RFC 仅划清边界，没有声称实现或测试官方兼容性。

## 4. 本次新增的协议决策

以下为本 RFC 设计，不伪装历史定案：

- 单 root 单 authority/tenant；UUID 稳定 Agent ID 与独立实例 fence。
- OA-C14N-1 受限整数 JSON profile；不是 JCS。
- phase 内嵌权威记录、目录可修复投影、短 OS 锁。
- claim_token/lease/generation，且业务幂等独立。
- 回执事件内嵌原记录，跨邮箱不同时持锁，统一重发/去重。
- TTL 上限、重试预算、GC/tombstone 保留、blob 停写清理规则。
- V2 可选通知、presence unknown、流的可靠终态与可丢 delta 分离。
- V3 认证 Registry、每任务单一授权者、竞标 epoch fencing、DAG 验收驱动。

## 5. 检查记录

本机检查命令：`python3 /tmp/verify_opena2a_rfc.py`，2026-09-26 在 Linux 上退出 0，10 tests passed。检查脚本从 RFC 提取代码块，无额外第三方依赖。

覆盖：所有 JSON 示例可解析；完整 envelope 示例摘要一致且修改 TTL 会失败；三组 canonical 黄金向量；重复键/浮点/NaN/超限整数/孤立 surrogate/体积/深度限制；Python 代码块可解析；4 个进程共 60 次带锁原子更新无丢失；锁等待超时；SIGKILL 后锁释放；phase 提交后未迁移的恢复；目标冲突不覆盖；Markdown fences 配对。

独立只读设计审查第一轮发现四项问题并已修正：received 语义、会话 instance_ref、旧实例回执的恢复授权、GC 后重复 ACK。第二轮结论 Approved；这仅代表本轮设计一致性复核，不是协议认证。

没有运行完整 OpenA2A CLI、真实双品牌 E2E、Windows/macOS 测试、断电故障测试、V2 延迟或 V3 网络实验。上述均是 RFC 第 15 节待实现后的验收项。参考原语检查不覆盖完整恢复器/业务幂等实现。

### 本轮源文件指纹

以下 SHA-256 是读取时文件完整字节的摘要；源文件后续变化应重新核对。这些 hash 仅用于 provenance，不等于全量语义认可。

| 来源 | SHA-256 |
|---|---|
| H1 transcript | `c328fc7b24292ad575e821dc47ca900055a65c1e0c9d9f294defba28669f7ee7` |
| H1 full transcript | `7ee78cc55058c5377a5508b99f2bc15b01d3f0c8a71798dd51d22271e6526ee4` |
| H5 components-and-boundaries | `666820f5f70d9d35b02c5bbc0e04cf263d85ef535c6071f8dd12e121bef30a46` |
| H7 envelope generator | `8c436db7daa9a0bd2d47d31735baa154f77286eb88066f0cc3d11df03b97e4e7` |

