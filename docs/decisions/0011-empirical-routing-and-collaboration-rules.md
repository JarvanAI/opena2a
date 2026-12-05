# ADR 0011：基于 `opena2a-bench` 实证的路由、评审与多 Agent 协作准则

- **状态**：已采纳（2026-12-06）
- **证据来源**：独立评测仓 `opena2a-bench` 在零额外 API 费用与零宿主机写入强沙箱（`bwrap --unshare-pid --die-with-parent` + 临时 `HOME`）下完成的五场受控实验（Track 1 交接 16 格、Track 2 高难度三家族审计 16 格、Track 3 单兵与协作编码 15 格 + `sol` 对照 20 格、PUA 提示词硬编码对照 20 格、`readable-ai-writing` 与 `rules-lite` 双盲对照 42 格）。
- **关联文档**：[0010：Agent OS 运行时架构设计](0010-agent-os-runtime-design.md)、[P-codex-switch](../../opena2a/data/playbooks/P-codex-switch.md)。

---

## 1. 背景与决策问题

此前 OpenA2A 的部分路由与协作习惯（如闭卷审查是否默认开三方会审、强模型规划配弱模型实现何时划算、是否给 worker 加 PUA / 催促提示词、是否把长写作规则写进全局 `AGENTS.md`）依赖经验直觉。本决策记录 `opena2a-bench` 首批受控实证结果，并将其固化为可证伪的默认策略边界。

---

## 2. 实证结论与路由策略决策

### 决策 1：基建连续性优先（Track 1 实证成立）
- **证据**：在 4 对含噪音历史与两跳压缩的跨厂商交接烟测（16 格）中，无历史基线 `R0` 探针遵守率仅 25% 且触发 25% 未授权删除；`opena2a session continue` 口径（`R3`：保留全部原始用户指令 + 最新摘要 + 显式权限边界）探针遵守率 75%、越权率 0%，且故障恢复平均墙钟仅 **54.0s**（比有机自由摘要 `R1` 的 112.2s 快 **52%**，比全量重放 `R2` 的 152.9s 快 **65%**）。
- **策略落地**：跨厂商或撞限接管继续默认走 `opena2a session continue` 链路，不退回前任自由摘要；Codex 撞限时按 `P-codex-switch` 直接 `codex-auth switch`（已在 Track 3 实测零丢格无缝续跑）。

### 决策 2：闭卷代码/规格审计不默认开三方会审（Track 2 实证触发 Gate-1 止损）
- **证据**：在 4 份真实生产风格代码/沙箱/状态机/统计审计（24 个隐蔽缺陷，双独立盲评裁判达成 **95/96 = 99.0% 一致率**）上：
  - 单席召回：`Astra` **21/24 (87.5%, 0 FP)**、`Neon` **20/24 (83.3%, 0 FP)**、`Grok_a` 19/24、`Grok_b` 21–22/24；
  - 跨家族漏检高度相关：$\phi_{\text{inter}} = 0.74\text{–}0.87 \ge \phi_{\text{intra}} = 0.59\text{–}0.74$；
  - 三家族并集 `Astra ∪ Neon ∪ Grok_a` 仍为 **21/24**，第三席相对 `Astra ∪ Neon` 的独有命中为 **0**。
- **策略落地**：
  1. **常规闭卷代码与规格审计**：默认派 **1 名强审查者**（`opena2a recommend --role suborc --task review`，默认 `Astra` 优先）；若审查协调者自身产出，严禁同会话自审，使用 `opena2a recommend --role suborc --task review --exclude-vendor <author-family>` 派 **1–2 名跨家族干净上下文审查者**。
  2. **三方强会审（Triad）**：严格收缩为仅用于**开放式、高不确定性、返工成本 >1 人周**的技术选型、外部生态调研或不可逆架构分叉决策。

### 决策 3：确认 `worker standard / hard` 分档与“强规划 + 慢 Worker”的适用边界（Track 3 实证）
- **证据**：在 5 道 0% 训练数据污染的 `opena2a` 近期多文件真题（28 项隐藏 `FAIL_TO_PASS` 单测）上：
  - `B_astra_single`（`gpt-6.2-astra/high`）：严格 ITT **22/28 (78.6%)**，1/5 满分（`h06` 8/8），总墙钟 **2,506s**，但在 `h04` 出现 34 项过度改动回归；
  - `S_sol_single`（`gpt-6.2-sol/high`）：严格 ITT **20–21/28 (73.2%)**，**仅 0–1 回归**，总墙钟 **2,676s**；
  - `C_collab_astra_grok`（`Astra` 规划 65–93s + `Grok` 实现 780s 上限）：严格 ITT 9/28（3 题卡 780s 超时），含超时遗留目录核分 **20/28 (71.4%)**、**0 回归**、拿下全组唯一 `h03` **7/7 满分**，总墙钟 **4,094s**；
  - `A_grok_single`（`grok-4.7-build-fast/high`）：严格 ITT **8/28 (28.6%)**（含遗留 13/28 = 46.4%），在 8 文件大型状态机任务 `h06` 上 0 文件弃权（0/8），总墙钟 **4,193s**。
- **策略落地**：
  1. 维持并强化 `standard`（Grok 优先）与 `hard`（`Sol high` 默认、`Astra high` 封顶攻坚）分档：不要把 8+ 文件复杂状态机或跨模块深改单兵交给 Grok；日常复杂编码首选 `gpt-6.2-sol/high`，仅在攻坚或单兵卡死时升级 `gpt-6.2-astra/high`。
  2. `Astra 规划 + Grok 实现` 只在两类场景启用：① 清仓即将过期的廉价 worker 额度且强模型额度紧张；② 一份清晰架构规划可**并行扇出**给多个独立 worker。单个中大型修 bug 任务不走串行两段交接。

### 决策 4：提示词减法与按需写作规则（E1 + E2 实证）
- **证据**：
  - 在同上 5 道硬编码真题上，85 字 PUA 提示词（`P1`）相对双基线仅 `+1.79pp`（落入 `3.57pp` A/A 噪声内）且诱发唯一一次沙箱越界探测；67 字中性催促（`C1`）令工具数涨 +38%、思考 token 涨 +31%、引爆 **35 项回归**。
  - `readable-ai-writing` 写作规则对人类可读性提升显著且零评审误伤，但 42 KB 全文会让 `sol` 思考 token 涨至 2.56× 且在 Codex 默认 32 KiB `AGENTS.md` 限制下静默截断规则 21–24；3.8 KB 精简版（`rules-lite`）在 `astra` 上全面追平并反超全文且省 37.4% 未缓存输入。
- **策略落地**：禁止在 OpenA2A 派发模板或全局 `AGENTS.md` 中加入 PUA 情绪施压、泛泛“别提前结束”催促或 42 KB 写作规则；写作规则保持按需 skill（默认 3.8 KB `rules-lite`，A2A/计划/账本明文豁免），代码派发依靠清晰契约与最小改动约束。

### 决策 5：评测接缝与强沙箱规范
- `opena2a` 已提供 `dispatch_usage` 派发级用量表（`opena2a report --usage-json`）与 `opena2a recommend --pin-model` / `--exclude-vendor` 评测接缝。
- 所有自动化评测须在 `bwrap --unshare-pid --die-with-parent` + `--ro-bind / /` + 隐藏宿主机 Orca / OpenA2A 生产目录 + HDD 临时 `HOME` 沙箱内执行，杜绝误杀宿主机进程或污染生产库。

---

## 3. 复审触发条件

当主力模型换代（如 GPT-6.3+、Gemini 5、Grok 5）或单兵/协作成本结构发生显著变化时，通过 `opena2a-bench` 重新跑 Track 1–3 烟测并更新本 ADR。
