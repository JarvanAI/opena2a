# R3 实施计划

**目标**是缩短日常派活输出，将已启动的 Orca 派活与推荐和结果对账，并降低配额采集频率，同时保留事件触发的更新。

**实现结构**沿用 R2 的缓存路由、策略快照、Orca 读取器和 daemon。派活凭 Orca 回执登记。采集入口共用源级调度和按需请求。

**技术栈**为 Python 3.11+、SQLite 迁移、Orca JSON CLI、现有 Web 策略页和 Feishu 汇总。

当前工作树停在 R2 的 `7f52d98`，其文件内容与指定基线 `2f0b3e2` 一致。rootorc 批准后，从 `2f0b3e2` 创建 `feat/r3-dispatch-audit`。本任务由当前 worker 执行，不推送。示例和测试仅用合成数据与账号占位符，命令、Web 和 Feishu 新增输出仅带必要的状态和计数。

## 1. 推荐简报和策略版本

涉及 `opena2a/cli_recommend.py`、`opena2a/cli_strategy.py`、`opena2a/strategy.py`、`opena2a/daemon/strategy.py`、`opena2a/store.py` 和 `skills/opena2a/SKILL.md`。

- [ ] 先在 `tests/test_cli_recommend.py`、`tests/test_cli_strategy.py`、`tests/test_daemon_strategy.py` 写断言，覆盖默认文本与 `--brief` 一致、最多四行、保留原 `--explain` 全量文本和原 `--json` 结构。加版本测试，变更选择或次序时递增，重复读取、规则仅变更说明或证据仅更新时间时保持相同，预览不会改变生效版本。运行 `python -m unittest discover -s tests -p 'test_cli_recommend.py' -v` 等目标模块，确认新增断言失败。
- [ ] 抽取供 `recommend` 和 `dispatch` 共用的推荐入口，沿用 `save_decision`。简报首行复用 `facts_as_of`，缺失时显示 `unknown`。正常路由显示首选、至多一个备选和首选启动行，使输出总数为三至四行。无候选时显示状态及可执行性提示。两段 agy 启动压在一行表示，保持现有终端准备和账号检查。完整文本仍走原输出函数。
- [ ] 将 R2 快照的生效路由投影为稳定摘要，比较各请求的首选、备选次序和配对 worker，并纳入会改变实际启动的模型、账号占位符和启动方式。排除 route ID、证据时刻和说明文案。复用 R2 输入指纹收集，加入路由依赖的配额、激活账号、标签和报告变化。缓存下次需重新评估的失效、重置和日期边界，凭输入和时间边界跳过重复求值。用 SQLite 事务维护当前摘要及从 1 开始的单调序号，使 daemon 与 CLI 重复更新同一结果时只递增一次。`strategy version` 只打印序号，`--brief` 和 version 查询复用同一生效视图。R2 的预览、确认及通知流程继续独立使用其原有快照。
- [ ] 跑目标测试至通过。技能说明按角色、任务和 specialty 复用上次候选，同类派活前先看版本。候选不变时可复用其选择，仍按当前 Orca 回执为每次派活登记。需要完整理由时使用 `--explain`。

## 2. 一步派活和回执登记

涉及 `opena2a/__main__.py`、新增 `opena2a/cli_dispatch.py`、`opena2a/router/launch.py`、`opena2a/cli_recommend.py`、`opena2a/router/records.py`、`opena2a/store.py` 和 `skills/opena2a/SKILL.md`。复用 `skills/opena2a/scripts/launch_route.py` 的启动检查并让脚本调用共用实现。

- [ ] 在 `tests/test_cli_dispatch.py` 和 `tests/test_cli_recommend.py` 用假 Orca 启动回执测试首选、备选、偏离、重用已确认终端、非法参数、启动失败、已启动但登记失败及后续补记。覆盖已安装版本的 CLI 入口和旧的 `report` 调用。运行目标测试确认缺少入口及记录能力。
- [ ] `dispatch` 内部走简报推荐入口并保留路由决策。`--` 后的 worker-start 参数按 argv 传递，调用既有 Orca 解析器；路由拥有 agent、model、effort 参数。偏离须提供声明的实际选择和简短原因，支持 `human_directive`、`warm_executor`、`quota_override`、`other`，校验安全短标识。复用原启动方法、账号防错及 agy 隔离路径，已有终端路径按 Orca 支持的参数组合启动。对无可执行路径返回简短错误。校验 Orca 的已接受回执后再记 start，合并写入派活身份、结果和偏离元数据。成功 stdout 为 `dispatched <dispatch_id> route <id> <c-N|deviation:reason>`。
- [ ] 在 outcomes 关联里持久化 dispatch ID 和可用的 Run ID，并记录实际 agent、model、effort 与原因。迁移保留旧记录。补记支持已知的 dispatch ID，`report --phase finish --dispatch-id` 可定位这一条结果，同时兼容原来的 route/candidate 用法。未知实际配额池的偏离仍可对账，但不进入任务耗用估算。启动不确定时凭 Orca ID 或 request ID 恢复。Orca 已确认启动但本地登记失败时返回可补记的标识，禁止自动重启同一派活。文本 report 只输出一行，机器输出保留现有字段和告警。
- [ ] 目标测试通过后更新技能示例，覆盖一步派活、结案和已验证的补记路径。

## 3. 对账、策略期望、Web 和每日汇总

涉及新增 `opena2a/router/dispatch_audit.py`、`opena2a/cli_dispatch.py`、`opena2a/cli_strategy.py`、`opena2a/strategy.py`、`opena2a/strategy_config.py`、`opena2a/data/strategy-expectations.example.toml`、`opena2a/daemon/orca.py`、`opena2a/daemon/service.py`、`opena2a/daemon/delivery.py`、`opena2a/strategy_view.py`、`opena2a/server.py` 和 `opena2a/web/strategy.*`。

- [ ] 在 `tests/test_cli_dispatch.py`、`tests/test_cli_strategy.py`、`tests/test_strategy_dashboard.py`、`tests/test_daemon_service.py` 和 `tests/test_daemon_delivery.py` 加合成 Run 及分页回执。包含一个首选、一个备选、一个有理由偏离和一个无记录，并覆盖 `--since`、最多十条明细、没有派活、读取失败和已升级前的历史记录。先运行目标测试确认缺少能力。
- [ ] 复用 `RuntimeReader` 校验 Runtime 与 Run 范围，读取 `worker-list --run` 分页，字段不足才读 `worker-show`。按 dispatch ID 同本地 decisions 和 outcomes 连接，优先判定有记录的偏离，再比对已记录候选的排序和已知 Orca 元数据。缺少可靠关联或发现冲突归入无记录，不用任务文本或时间猜测。区分完整结果、空 Run 与失败或不完整的读取。存储只含 Run、dispatch 标识和分类的私有结果，供 Web 及策略快照读取。文本与 JSON 都返回全量计数和最多十条明细。
- [ ] 增加 `dispatch_recorded` 期望。`strategy check --run` 可定向评估指定 Run，常规检查读 daemon 或最近的明确对账结果。确认为无记录的派活计入违反，缺少可信对账数据时显示不可评估。R2 预览的路由行为与快照内容仍可正常比较。
- [ ] Web 策略页呈现最近的汇总和是否完整，demo 使用合成或空数据。daemon 聚合前一完整本地日的受监管派活，Feishu 增加一行合规率，计算为三类有记录数量除以全部派活。分母为零显示无派活，Orca 读取不完整显示暂不可用。兼容旧的每日汇总记录。
- [ ] 跑目标测试至通过，并检查 Web 的 HTTP 契约、Feishu 文本和无账号输出。

## 4. 两档采集和按需刷新

涉及 `opena2a/data/rules/quota.toml`、`opena2a/quota/forecast.py`、`opena2a/quota/collect.py`、`opena2a/quota/snapshot.py`、`opena2a/daemon/service.py`、`opena2a/daemon/events.py`、`opena2a/cli_quota.py`、`opena2a/cli_recommend.py`、`opena2a/router/recommend.py`、`opena2a/router/records.py`、`opena2a/ops/rootorc_handoff.py`、`opena2a/ops/agy_switch.py` 及 Codex/Grok 切换 playbook。

- [ ] 在 `tests/test_quota_collect.py`、`tests/test_cli_quota.py`、`tests/test_daemon_service.py`、`tests/test_cli_recommend.py`、`tests/test_agy_switch.py` 加固定时钟与假采集器。覆盖两档到期、失败采集的节奏、源级别过期、活动/不活动调度、DSH 启用与未配置、heartbeat 命中、四类触发、每类每账号的 15 分钟节流和重复事件。目标模块先确认新增测试失败。
- [ ] 在配额规则中加入 `network_interval_minutes = 180`、`local_interval_minutes = 30`，将联网闲置采集间隔设为 360 分钟。本机源是 `orca`、`codex-log`、`grok-switch`，联网源是 `agy-auth`、`codex-auth`、`deepseek`。在现有采集锁内按来源的最近尝试时间重查到期，只采到期源。以各源本身的间隔判定读数、激活证据、余额和路由预测输入是否过期。显式 `quota refresh` 保留立即刷新语义。推荐看到新鲜 heartbeat 时只读配额缓存，daemon 未运行时仍可受调度与节流约束刷新。
- [ ] 暂存按需请求，键为触发类别和账号占位符。daemon 下一个循环优先消费并与同周期的采集合并；heartbeat 不新鲜时用同一采集锁和节流处理本次请求。仅收集相关源，保留源本身的账号能力约束。检测新出现的 quota_limit 和 401、采集证实的 Codex/Grok/agy 激活账号变化、首选达到需求定义的高用量或预测耗尽条件、Claude 接近现有备份阈值时安排刷新。首选和 Claude 判断复用现有配额窗口与阈值。Codex/Grok 手动切换 playbook 在验证完成后调用用于登记和刷新相关源的入口，agy 托管切换在已验证成功路径调用同一入口。外部手动切换仍能在观察到可信变化时触发。无明确账号的事件只按已知的归属处理，避免刷全源。
- [ ] 目标测试至通过，验证 heartbeat 即使遇到高用量也只入队而不在推荐命令内调用联网源。验证按需刷新不会提前唤醒其它源的周期，也不因失败探测反复重试。

## 提交和验收

- [ ] 按依赖合并以上步骤为可独立通过的本地提交。每次提交前先暂存该提交的文件，再运行 `python -m unittest discover -s tests -v`、`node --test tests/test_graph_model.cjs`、`python tests/check_package.py`、`python scripts/privacy_scan.py --all`、`python scripts/privacy_scan.py --staged` 和 `git diff --cached --check`。各命令均需退出为 0。
- [ ] 以合成的 Orca JSON/配额与临时 SQLite 验证端到端命令、数据迁移、Web 和 Feishu。最后确认分支起点、工作树状态及测试结果，向 rootorc 报告提交和验收证据。
