---
name: strategy-review
description: 响应“核对策略”“核对AR”或“策略核对”时，核对 OpenA2A 当前推荐、期望和受保护规则，预演 Human 的纠正并记录确认基线。响应“改RSI：…”时，先对比核对机制，再按 Human 批准修改。
---

# 核对 OpenA2A 策略

开始时读取私有 `rsi.toml`。用 `opena2a.paths.config_dir()` 和 `data_dir()` 解析位置，尊重当前环境的目录覆盖。确认消息匹配 `review_triggers` 或 `edit_triggers`。私有期望、原话摘要和决策记录保持 0600。

## 核对策略

1. 运行 `opena2a strategy snapshot --label human-review` 和 `opena2a strategy check --json`。核对返回 1 时带上违反项继续呈现。返回 2 时先报告固定错误和缺失证据。`opena2a strategy diff --to <快照文件名> --json` 对比配置选择的基线，默认用最近一次确认。首次没有可比较快照时，标明“待首次确认”。用相同的快照参数运行 `opena2a strategy review --cached --json` 读取本次差异的审查缓存。返回 `review_not_found` 时继续核对。
2. 用同目录的 `scripts/render_review.py <快照路径> [--diff <私有差异JSON>]` 生成短表。组键为角色、专长及相同的旧首选和备选、新首选和备选。组合写成 `role [tasks] +specialty`，省略空专长。每侧只列首选和最多三个备选，格式为 `agent model effort @<placeholder>`。规则 ID、出处、受保护标记、需核对项、失败期望和规则缺口都放在表下。若有匹配审查，在表下附上 LLM 结论与 `findings`，作为辅助证据。按确定性核对结果列出 Human 本轮需要判断的问题。
3. 逐条记下 Human 的纠正。每条准备对应的规则变更、机器可验证的期望和一条私有决策记录草稿。新规则的 `basis` 写 `Human YYYY-MM-DD`，`premise` 写原话摘要。保存未改规则的原出处，受保护规则保留 `confirm_with_human`。
4. 把候选规则与期望放在私有暂存目录。用 `opena2a strategy snapshot --rules <候选规则> --expectations <候选期望> --label proposed-review` 预演。明确用本轮快照为 `diff --from`、候选快照为 `--to`，再检查所有期望。以同一种分组格式展示旧到新和影响范围，取得 Human 对本轮具体差异的同意。
5. 依据收到的同意，通过授权的仓库与本机生效流程应用候选文件。生效后重新运行 `strategy snapshot` 和 `strategy check`。结果与所批差异一致且检查通过后执行 `opena2a strategy confirm --snapshot <生效快照文件名>`，核实默认 diff 采用新基线。遇到额外变化或违反，带着新证据重新交给 Human。
6. 将本轮纠正按条写入 `data_dir()/strategy/decisions/`。每条记录包含 Human 日期、原话摘要、规则 ID 或机制字段、期望 ID、旧到新、审批证据和快照或确认收据。使用私有原子写入，保留已有记录，正文和路径留在本机。

## 改RSI

1. 读取私有 `rsi.toml` 和本技能。将请求转成具体的字段或工作流文字变更。用旧到新对比说明它怎样改变触发输入、渠道、按类节流、基线、保护范围或触发语。`[llm_review]` 的启用开关、模型、调用限额和通知策略走同一套对比与 Human 审批。
2. 取得 Human 对这次机制改动的明确同意后，再应用所批配置或技能文字。触发语变更时同步前置描述，使客户端能发现它。保持私有文件 0600。
3. 验证配置可读，按本轮授权检查受影响的流程。把这次机制改动单独写入同一私有决策目录。把规则更新与机制更新的审批各自绑定到对应的差异。

## 同家族代际模型自动升级规则（Human 2026-12-16 确认，模式 A）

当 Human 发出“扫描并更新”或例行模型/AA 扫描发现**同家族、同定位**新代模型上线时（如 `gpt-6.2-astra -> gpt-6.3-astra`、`gpt-6.1-sol -> gpt-6.2-sol`、`grok-4.6 -> grok-4.7-build-fast`）：

1. **自动直接升级条件**：新代模型已在本地 CLI inventory 中可用、与旧代属同家族同定位（不跨定位替换，如不用 Astra 替 Sol、不用非 Fast 替 Fast），且新鲜 AA 快照中关键路由档位无明显倒退。
2. **默认动作**：
   - 先备份私有配置（`.bak-YYYYMMDD`），全量将活跃策略（`strategies/*.toml`、`recommend.toml`）与 `strategy-expectations.toml` 中的旧代切换为新代，并把旧代加入 `exclude_models` 与 `exclude` 期望守门。
   - 在私有 `labels.toml` 中将旧代标为 `forbidden`（`reason = "superseded"`），同时为新代**继承同家族旧代的档位禁用标签**（如 Astra `low`/`medium` 的 `lazy` 禁令）。
   - 新代新增的未知 effort 档位（如 `persistent`）默认**不自动纳入**常规路由；结合 AA 拐点（`knee`）与实测评估后再决定是否单独标注或启用。
   - 同步补齐公开仓 `aa-map.toml`（保留旧代映射以兼容历史与标签校验），跑通 `strategy snapshot` → `strategy check` → `strategy confirm`，写私有决策记录（0600）后向 Human 汇报前后 diff 与校验结果。
3. **停止确认边界**：若新代出现 AA 关键档位明显倒退、订阅/档位结构变更、存在跨定位歧义，或 Human 通过 `labels.toml` 显式回退，则停下先给出草案请 Human 确认再改配置。
