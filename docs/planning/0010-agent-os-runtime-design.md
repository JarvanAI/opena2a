# OpenA2A：Agent OS 运行层设计（合并 agent-router / agent-costbook / agent-handoff）

日期：2026-11-19。状态：**Human 已批准（2026-11-19），按 [0011 执行计划](0011-agent-os-runtime-execution-plan.md) 分期实施**；标〔提〕的条目在对应分期开工前再确认。来源：Human 与 AR/AC rootorc的设计对话，以及当天的 dogfood（Codex 撞周限、agy 401）。

跟踪：Linear JAR-28（子 issue JAR-29 至 JAR-44）。本项目的开发本身就是 OpenA2A 的 dogfood，依赖 Orca。

本文是公开文档：真实账号名、邮箱、会话内容一律不写，账号用占位符（如 `<agy-ultra>`、`<codex-plus>`），真实映射只在本机私有配置里（见第 12.1 节）。

标记约定：
- **〔定〕**：Human 已明确说过或已批准。
- **〔提〕**：rootorc 的提议，Human 尚未明确同意，可改。
- **〔实现者〕**：留给实现者决定，不改变要做什么。

本文取代 [0004](0004-agent-os-product-scope.md) 中"只读、零 token"的产品边界〔定，Human 选了方案 A〕。V1 名册/关系图 WebUI 保留，成为本文"控制台"的一部分。

---

## 1. 一句话与为什么

**一句话：让本机 Agent 读一个 Skill，就能按本机实际情况选对 Agent、模型、档位和账号；额度、速度和报错有人盯着，出事有人按手册处理，只有需要判断时才叫醒 rootorc，只有人才能做的事才问你。**

为什么〔定〕：
- 本机有多家订阅（Codex Plus/Pro、Gemini Ultra 20x/Pro、Claude Pro、grok、cursor、费用不由 Human 个人承担的 DSH），各家额度窗口、重置方式、智能上限都不同，且一直在变。选错就会浪费快作废的额度，或者把稀缺额度花在低价值的活上。
- 旧架构里 agent-router（AR）和 agent-costbook（AC）是两个服务，AC 要部署公网、AR 通过 HTTP 读它，Human 认为太复杂，决定合并，可以接受重构。
- dogfood 证明 rootorc 只在收到汇报或 Human 发消息时才醒：Agent 撞限、卡在确认提示上时会悄悄停下，rootorc 看不到。需要一个独立于 rootorc 的监控与运维层。
- AR 是 OpenA2A（Agent OS）的一环；监控/运维角色是 OpenA2A 架构的一部分。

## 2. 目标、非目标、反目标

**目标**
1. Agent 读一个 Skill 就能用：查"这个角色现在用谁"，拿到可直接执行的启动/切换命令和理由。
2. 输入覆盖公共来源（AA 的 Coding Agent 指数与 Pareto 线、论坛评价、重置预测）和本机来源（可用 Agent、账号与订阅、额度池与窗口、重置卡、速度、报错与进度、Human 的建议）。
3. 运行时：发现撞限/报错/卡住/空转，按分级自动处理或上报。
4. 规则、阈值、操作手册都能迭代，且每次改动 Human 看得懂、能改回去。
5. 一个仓库、一份术语表、一处改规则。

**非目标**
- 不做 API 层的逐请求路由代理（9Router/openJiuwen 那类）；本机用的是各家 CLI 和订阅。
- 不再做 AC 的公网服务（Vercel/GHCR/PyPI 发布链路随之搁置）〔提〕。
- 不做通用消息内核：身份与 A2A 通信沿用 Arborist-Orca（A-O）Registry 与 Orca 邮件（RFC 0001 保留为技术储备）。
- 不跨机器：本设计只覆盖一台主机。

**反目标（即使能跑也算失败）**
- 悄悄改规则或悄悄换模型/账号，Human 事后才知道且看不懂为什么。
- 为了监控而大量消耗模型额度（监控本身比被监控的活还贵）。
- 把个人实付价、账号额度、token、cookie 上传或写进仓库。
- 监控链路依赖某个可能撞限的 Agent，导致"鸡生蛋"锁死。

## 3. 约束

- **依赖 Orca**〔定〕：可以依赖 Orca 的能力（agent launch/list/read、terminal read --screen、orchestration send、automations、account select、run-use、workspace Sleep）。
- **身份与通信用 A-O**：canonical 名称走 A-O Registry；句柄是运行时的，发送前必须新鲜校验（见 orca-a2a-comm）。
- **隐私**：私有数据（账号、额度、实付价、Human 建议、会话内容）只存在本机仓库外的数据目录，永不提交、不上传。token/cookie 永不打印。机制见第 12.1 节。
- **Python 基线**：Python ≥3.11、零运行时依赖〔定，Human 2026-11-19：项目还在早期，直接升版本〕。人要改的文件（规则、标签、映射表）用 TOML，用标准库 `tomllib` 读；代码不写这些文件。
- **非官方接口**：Codex 重置卡查询（`wham/rate-limit-reset-credits`）、agy 的会话库字段都没有公开定义，随版本可能变，必须容错并能标记失效。

## 4. 方案比较（Approaches）

| 方案 | 内容 | 取舍 | 结论 |
|---|---|---|---|
| A. 一个仓库 | AR、AC、agent-handoff（AH）全部并入 OpenA2A；OpenA2A = Agent OS | 一次安装、一个 Skill 入口、一份术语表和规则；代价是改写 0004 的只读承诺，三个旧仓库迁完后归档 | **Human 选定** |
| B. 两个仓库 | OpenA2A 管角色与运维，AR(+AC) 独立做选型组件 | 边界清楚、可分开开源；规则分在两处，改时要记得去哪个仓库 | 未选 |
| C. 只合并 AR+AC | 保留 agent-router 仓库作为合并后的选型工具 | 最小改动；但运维、交接仍在别处，Human 嫌复杂的问题没解决 | 早期提议，已被 A 取代 |

## 5. 总体架构

### 5.1 分层

```text
Human
  │  只和 rootorc 对话
  ▼
rootorc（Claude Code）── 读 Skill：opena2a ──► opena2a CLI ──► 常驻服务（本机全局）
  │  派活                                         ▲  事件/告警（Orca 邮件）
  ▼                                               │
suborc（Codex / agy）──► worker（grok / cursor-agent / dsh / 弱模型）
                                                  │
a2aops（全局一个 DSH 会话，由服务托管）◄──────────┘
  │  按操作手册执行
  ▼
外部工具：codex-auth · agy-auth · agyw · grok-switch · repair-agy-access 等

底座：Orca（终端、启动、邮件、定时任务、托管账号）· A-O Registry（canonical 名称）
```

### 5.2 三种进程形态

1. **常驻服务（本机全局，一个）**〔提，Human 指出"脚本层"其实是带数据库的服务〕
   - systemd 用户服务〔实现者〕，不依赖任何 Agent 或 Orca 进程存活。
   - 内含：采集器、数据库（SQLite）、规则引擎（产生事件）、推荐器、告警器、本地 API 与 WebUI（沿用 V1 的 stdlib HTTP 服务）。
   - 平时只跑代码，不叫醒任何 Agent，不花模型额度。
2. **a2aops（全局一个，由服务托管的 DSH 会话）**〔提，依据 Human 2026-11-19 的反馈修订〕
   - 全局只有一个：账号是全局的（切 Codex 账号影响所有项目），全局操作必须只有一个执行者；事件少、操作短，一个够用。服务按账号加锁、事件排队。
   - 固定用 DSH：开源、由 Human 维护的 harness，API 费用不由 Human 个人承担，且没有订阅撞限，所以不存在"鸡生蛋"；还能在 harness 层限制它可执行的命令（只允许手册里的命令）。
   - 服务用 `dsh --profile headless --session-id <a2aops 会话> --json "<事件编号>"` 把每个事件喂给同一个持久会话：有连续性，又不需要常驻终端。WebUI 可看它的运行记录，也可在 Orca 里只读地打开该会话。
   - 不设 a2aops 降级顺序，也不设 subops：操作很短，换 Agent 不划算。暂时固定用 DSH〔定〕；后续迭代支持通过配置换成别的 Agent（如 cursor-agent 里的 grok）〔定〕，但不自动在多个 Agent 之间跳。
   - DSH 不可用时：已知手册由服务代码照常执行、告警照常发出；需要推理的新问题暂时直接上报 rootorc。
3. **Skill + CLI**：所有 Agent 通过 `opena2a` CLI 查询和上报；CLI 优先调本地 API，服务不在时直接读数据库并提示"数据可能过期"。

### 5.3 仓库内模块与来源

| 模块 | 职责 | 来源 |
|---|---|---|
| `sessions` | 读各家 Agent 的本地会话（Claude Code、Codex、Antigravity、Cursor、Grok，后续加 DSH），统一成事件流；各家会话搬迁的定位与恢复方式（10.7） | AH 的 5 个 adapter |
| `handoff` | session-handoff / continue / distill / search | AH |
| `facts` | 公共事实快照（AA、论坛评价、价格与能力目录）与本机事实（Agent、账号、订阅、额度池） | AC 的数据模型、目录与导入 |
| `telemetry` | 额度、重置卡、速度、报错、进度的采集与计算 | 新写，基于 `sessions` 与外部工具 |
| `router` | 角色→组合的选择规则、额度态度、推荐输出 | AR 的推荐与库存逻辑（去掉 HTTP CostClient 与 Jev 依赖〔提〕） |
| `ops` | 事件分级、操作手册（含会话搬迁 P-session-relocate）、a2aops 启动与降级链、rootorc 交接 | 新写 |
| `directory` | V1 名册与关系图 | 现有 OpenA2A |
| `daemon` | 调度、数据库、API、WebUI、告警 | 新写，复用 V1 HTTP 服务 |
| `skills/` | 对外 Skill（见第 13 节） | AR、AC、AH 的 Skill 合并改写 |

边界规则：**OpenA2A 规定每个角色"需要什么"（`roles`），router 决定"现在用谁"；ops 负责"出事怎么办"；A-O 负责"名字指向谁、消息怎么送"；Orca 负责"进程怎么起、终端怎么读"。**

## 6. 角色

| 角色 | 职责 | 需要的能力 | 当前由谁担任（router 动态决定） |
|---|---|---|---|
| rootorc | 唯一和 Human 沟通的编排者：拆任务、派活、汇总、请示 | 与人沟通汇报能力最强 | Claude（只有 Pro 额度，所以不干重活）〔定〕 |
| suborc | 设计、调研、review、子任务编排 | 日常中智能；超高模用途池里的任务才用高智能（见下） | Codex、agy〔定〕 |
| worker | 执行 | 低智能即可 | grok > cursor-agent > 弱模型/dsh〔定〕 |
| a2aops | 监控之外的运维：看懂报错、按手册操作、上报 | 低智能；不会撞订阅限额 | 全局一个，固定 DSH，由服务托管（第 5.2、10.4 节）〔提〕。原名 rootops，2026-11-19 Human 改名〔定〕：它和 a2a 服务同级，不和 rootorc 同级 |
| 备份 rootorc | rootorc 将撞限时接任 | 与 rootorc 同等智能、额度充足 | 优先级：agy Opus 5.5 > agy Carbon high > agy Hydrogen xhigh > Codex Astra〔定〕。理由：社区多数人认为 GPT 与人沟通较差，Human 体感一致。agy 的 Opus 仅计 Ultra 账号（Pro 的 Opus 额度只够一次对话）；前提"有 Gemini Ultra 订阅"，Ultra 停用时该规则被标记复核 |

任务拆分规则〔定〕：
- rootorc 只做沟通与编排；设计、调研、review 交给 suborc；执行交给 worker。
- **R-daily-medium**〔定，2026-11-19〕：Codex 和 agy 当 suborc，日常优先 Sol 和 Neon，按模型选，档位在中档或高档都可以（例：Neon high 是高档，仍是 agy 的默认）。取代旧规则"总额度充裕就用高智能"。
- **R-super-pool（超高模用途池）**〔定，2026-11-19〕：只有池里的任务才用 Astra、Carbon（高智能）。池里现在有科研、前沿、3D 三类，Human 可以往里加。
- **R-agy-no-orchestrator**〔定，2026-11-19〕：agy 的 Orchestrator 模式（Carbon、Neon、Argon 三种）一律不用，原因是它有 bug，缓存命中率极低。取代旧规则"Orchestrator（Carbon）一个包掉 suborc + worker"和"Orchestrator（Argon）不如单独 Hydrogen"。等 agy 修好、实测缓存正常后再复核。
- suborc（Codex 或 agy）都另配 worker，顺序见 8.3〔定〕。<agy-pro>（Pro）账号的 gemini 池里也有 Neon，日常同样用 Neon；Carbon 在 Pro 上不可用。

## 7. 输入（事实）

所有事实都带**来源、观测时间、可信度**；过期的事实不能当新鲜事实用。

### 7.1 公共事实
| 来源 | 内容 | 获取方式 | 备注 |
|---|---|---|---|
| AA 模型数据 | 每个模型 + effort 的智力指数（v5）、每百万 token 的输入/输出/缓存价、速度、首字等待、单任务成本 | 免费 API `/api/v2/language/models/free`，请求头 `x-api-key`；key 放在 `~/.config/opena2a/secrets.env`（0600）；每天限 100 次，取全 4 页用 4 次（2026-11-19 实测） | 免费档只许内部使用，展示时须注明来源是 AA |
| AA Coding Agent Index | 每个"Agent 变体"（harness+模型+设置）的指数、单任务成本、耗时 | API（`/api/v2/language/agents/coding`）要 Pro 订阅，免费 key 返回 403；所以由 Agent 定期解析网页，存成带日期的快照，解析时检查条数和格式，网页一改版就告警 | 成本按 API 单价，不反映订阅；订阅的实际成本见 JAR-47 |
| 论坛评价 | 他人对组合的口碑、踩坑 | Agent 调研后写成带链接、日期的条目 | 可信度低，只作参考 |
| Codex Reset Radar | Codex 全局提前重置的预测 | 网页/接口（文档不全） | 只作加分项：预测快重置时倾向先花 Codex 额度 |

公共快照随仓库发布（带日期），供其他用户使用〔定〕。但 AA 免费档只许内部使用，所以〔定，Human 2026-11-19〕仓库只发布抓取程序和我们自己的标签（附 AA 链接作为证据），AA 的原始数字留在本机，每个用户用自己的免费 key 去取。私有数据（账号、额度、实付价、Human 建议、会话内容）永不发布〔定〕。

### 7.2 本机事实
| 事实 | 内容 | 来源 |
|---|---|---|
| Agent 与账号 | 每个 Agent 有哪些账号、各自订阅档位、额度池（如 Gemini Ultra 分 gemini 池和 claude/gpt 池；<agy-pro> 的 Argon 单独一池；cursor 分 Cursor Models 与 Other Models 两池、按月重置〔定〕；Human 的 cursor 与 grok 都是旧版套餐〔定〕，与 Cursor 官方文档对旧版套餐的描述一致。新版套餐是 Grok 与 Cursor 共用的单一周额度池，若迁到新版须改规则） | Human 的建议 + 切换工具的 list |
| 额度快照 | 每个账号每个池：窗口（5h/周/月）、已用百分比、重置时间 | 见 7.3 |
| 重置卡 | 数量、每张的过期时间 | Codex：Orca `rateLimits.codex.rateLimitResetCredits`（2026-11-19 实测可用）；其他家目前没发现这类机制 |
| 速度样本 | 每个 Agent+模型：首字等待、生成速度（tok/s） | 从会话日志的时间戳与 token 数计算 |
| 报错与进度 | 撞限提示、认证失败（如 agy 401）、确认提示、tab 消失、日志不再增长 | 会话日志、Orca 读屏与 agent list |
| Human 的建议 | 搭配、优先级、账号切换方法、订阅到期日等 | Human 写或口述，rootorc 记录成带编号的条目 |

当前已确认的本机数据来源（2026-11-19 实测）：
- Codex 会话日志每轮写 `rate_limits`：`plan_type`、`used_percent`、`window_minutes`、`resets_at`、`credits`、`rate_limit_reached_type`；每次回复写 `token_usage_record`（输出 token + 时间戳），可算速度（粗算中位数约 28–34 tok/s）。
- agy 每个会话是一个 SQLite 库，`gen_metadata` 表（protobuf）含模型名（如 `Orchestrator (Carbon)`）、token 计数和两段耗时，字段含义待多样本确认。
- `codex-auth list --with-stats` / `refresh-usage`、`agy-auth usage --all --json`、`grok-switch list --json`（含等级、额度、重置时间）。
- Orca `agent list --json`：每个 Agent 的 `state`、`lastAssistantMessage`、`updatedAt`。

### 7.3 采集方式与优先级〔提，Human 要求给建议〕
0. **Orca 的 `account list --json`**〔定，Human 2026-11-19：先用 Orca，不行找开源，再不行才开发；JAR-50〕：`rateLimits` 字段已经给出每家**当前登录账号**的额度，包括 Claude（5 小时、周）、Codex（周，外加重置卡张数和过期时间）、agy（两个池的 5 小时和周）、grok（周）、cursor（Cursor Models 和 Other Models 两个池的月额度）。字段是已用百分比。非激活账号由切换工具补（下面第 2 项），它们报的是剩余百分比，入库前统一换算。还查不到的：DSH（按 API 花费，没有额度窗口）、Codex Reset Radar（只有网页）。
1. **被动读本地日志**：最及时、不联网，但只覆盖正在用的账号。
2. **切换工具的查询命令**：覆盖所有账号，要联网。
3. **Orca 读屏兜底**：`terminal read --screen` 识别屏幕上的限额/报错/确认提示（dogfood 中有效）。
4. **让 Agent 自己查**（如 `/status`）：占它一个回合，最后手段。

上一层拿不到就降一层，并在结果里写明来源与时间。

**新鲜度**：额度缓存超过 10 分钟就重查〔定〕；派任务前必查一次。
**间隔**〔提，阈值属于数字规则，按第 11 节迭代〕：平时每 30 分钟；某账号用量 >80% 或离重置 <1 小时时每 5 分钟；没在用的账号每 2 小时（主要看重置卡和要不要猛蹬）。

### 7.4 token 与速度统计工具
- 现成开源工具（agentsview、tokscale、ccusage、toll、tokstat 等）都能统计 token、缓存、成本，但都**不算速度**。
- **token 与缓存统计先用 agentsview**〔定，2026-11-19，JAR-45〕：本机已装 v0.46.1 并作为常驻服务在跑，自带 SQLite、MCP 和 JSON 命令行；覆盖 Claude Code、Codex、agy（含 Orchestrator 模式）、grok，每次调用带模型、时间戳、输入/输出/缓存读/缓存写 token。OpenA2A 只读它的输出（`session list --json`、`session usage <id> --json`），不复制解析逻辑。ccusage 只作交叉核对（不支持 agy）。
- agentsview 的外传功能（raw-sync、pg、clickhouse）必须保持关闭，否则就违反第 12.1 节的私有数据规定。
- **自己补的只有四项**〔提〕：速度（agentsview 没有耗时字段）、DSH（它不支持）、cursor-agent 的 token（它只列出会话）、会话所属账号。这四项建在 `sessions`（来自 AH 的 adapter）之上。
- 首次使用的实测（2026-11-12 至 11-19，缓存命中率 = 缓存读取 ÷ 全部输入）：Orchestrator (Carbon) 约 7%、Orchestrator (Argon) 约 9%，Gemini 4 Hydrogen 85–89%，Codex 与 Claude 94–99%。这证实了 R-agy-no-orchestrator。直接调用的 Carbon (High) 约 28%，但样本少，待复核。

## 8. 判断（变换）

### 8.1 智能档
- model+effort+agent 的搭配尽量沿 AA Coding Agent 的 Pareto 线选〔定〕。
- **拐点规则（R-pareto-knee）**〔定〕：即使在 Pareto 线上，若智力没有提升而价格显著上升，就不选。例：Astra max 相比 Astra xhigh 智力无提升、价格明显更高，选 Astra xhigh。"显著"的阈值属于数字规则，按第 11 节迭代。
- **四档**〔定，2026-11-19，来自动态分档 dogfood〕：超高、高、中、低。
- **档位按统一尺度算出**〔定〕：所有 Agent 用同一套 AA 智力指数（v5）加价格来定档，不在各家 Agent 内部排序。例：agy 的 Hydrogen medium（41.2）高于 Codex Luna max（27.9）和 DSH flash max（32.6）。agy 没有低档组合是正常的，只有 Hydrogen low（26.9）才和 worker 同档。AA 智力指数和 AA Coding Agent 指数分开存、分开比，不能混用。
- **用途对应**〔定〕：
  - 超高模用途池 → 超高档；
  - 猛蹬和复杂日常任务 → 高档；
  - 日常 suborc → 中档或高档〔定，Human 2026-11-19：P1 实跑后 Neon high 算出来是高档，仍作为 agy 默认〕；
  - worker 和 a2aops → 低档。
- **R-specialty**〔定〕：日常任务选"满足智力要求的最低价"组合；任务命中某个模型的专长（如 Carbon 的安全攻防）时，换用那个模型。
- **超高档默认**〔定〕：agy 用 Neon xhigh，Carbon 只用于安全攻防；Codex 用 Astra xhigh。上一代 6.1 Sol max 不放进高档。
- **Cursor Models 池**〔定，Cursor 官方文档，旧版套餐〕：包含 Grok 4.7、4.6、4.5 和 Composer 2.5，其余模型都走 Other Models 池。池内首选 Grok 4.7，其次 Composer 2.5〔定，Human 2026-11-19〕。依据是 Human 查到的第三方评测（aireleasetracker、LM Market Cap，置信度中）：CursorBench 4.0 上 Composer 27.7%、Grok 46.3%，Next.js Evals 上 82% 对 96%。Composer 2.5 不在 AA 的 763 个模型里。Grok 4.7 high 的 AA 智力指数是 35.2，按统一尺度仍属低档，所以 Cursor Models 池里没有中档组合。
- **数据模型、标签和默认**见第 12.2 节（JAR-46）。分档结果在 `tiers.json`，经 Human 批准后进库。
- 分档带前提"来自 AA 某日快照"；AA 出新模型或分数变化时，相关条目被标记待复核。
- **档位阈值**〔定，Human 2026-11-19〕：只看 AA 智力指数，各档下限不重叠：超高 ≥60，高 ≥56，中 ≥47，其余为低。阈值本身是数字规则，按第 11 节迭代。
- **动态数据怎么更新**：新模型推出时，Human 告诉 rootorc〔定，Human 2026-11-19〕，rootorc 运行 `opena2a models refresh-aa` 和 `opena2a models inventory`，档位随之现算；新模型的标签由 suborc 按"动态模型分档"提议、Human 批准。〔提〕另加被动发现作为兜底：清单里出现映射表没有的模型、或 AA 快照里映射过的 slug 消失时，`models list` 给警告；P4 起由服务每天检查一次，有变化就告诉 rootorc。
- 2026-11-19 起，分档本身作为 dogfood 由 suborc 重做（**动态模型分档**）：suborc 读 AA、本机模型列表和 Human 的规则，交出档位定义和"Agent + 模型 + effort → 档位"表（带来源、日期、置信度，并标出被拐点规则剔除和被禁用的组合），Human 批准后替换上面的旧快照。第一次由 agy Neon high 执行（Run `run_d52a1e28e81d`），结果在私有区 `~/.local/share/opena2a/dogfood/model-tiering-2026-11-19/`。
- 第一次 dogfood 的发现：AA Coding Agent 页面没有下载接口，要靠解析前端分块才能取全 41 条；claude 和 dsh 没有只读的模型列表命令；cursor 的模型列表混着大量旧型号。所以每家 CLI 都要有自己的模型清单适配器〔定〕。分档用 `opena2a models list` 现算。

### 8.2 额度态度（posture）〔提〕
- **消耗预测**〔定，Human 2026-11-19，JAR-48〕：按最近的消耗速度，估算每个池多久用完；早于重置时间就提示提前切换，晚于重置时间就给出"重置时大约还剩多少会作废"，作为猛蹬的输入。只作参考，不自动切换。
- **池容量**〔提，dogfood 2026-11-20〕：已用百分比不能跨账号、跨池比较。P2 的实现者被派到 <agy-pro> 的 claude-gpt 池，当时已用 0%，看起来最松；结果只做完一个小任务，这个池的 5 小时额度就用光了，周额度也用掉一半。原因是这个池本身很小。所以推荐时要估"还够做几个任务"：按账号和池记录每个任务用掉的百分比（和消耗预测用同一批样本），再拿剩余百分比去除，不能直接比剩余百分比。由 P3 的 `recommend` 实现。
- **省着用**：额度紧，选够用的最低档。
- **正常**。
- **猛蹬**：快到重置时间且剩得多，或有多张重置卡且额度充足 → 升高档、开 /fast〔定，触发条件来自 Human〕。要不要多开并行由 rootorc 决定，服务只提示"这份额度 X 小时内不用就作废"。

### 8.3 选择规则（示例，正式版进规则文件并编号）
- rootorc 固定为 Claude；suborc 在 Codex 与 agy 之间按"智能档要求 + 额度态度 + 速度"选。日常要求中档（Sol 或 Neon），哪家额度松用哪家。例：Codex 周额度快用完、<agy-ultra> 的 gemini 池还松时，日常调研派给 agy Neon。
- worker 顺序：grok > cursor-agent > 视情况在 Codex Luna / Gemini Hydrogen / dsh 之间选〔定〕。grok 优先于 cursor 是因为 grok 按周算额度、cursor 按月〔定〕。**grok 订阅约 2026-12-20 到期，到期后不可用**，该规则带到期日，到期前提醒复核〔定〕。
- Codex、Gemini 额度充足时，worker 可以先用它们的弱模型〔定〕。
- DSH 便宜，且费用不由 Human 个人承担，对 Human 的边际成本最低〔定〕。
- cursor-agent 是共用账号，先抢着用〔定〕。
- 执行者排序依据"这份额度对 Human 的边际成本"〔提〕：快作废的订阅额度≈0；共用池会被别人用掉；不由 Human 个人付费的额度也排前面。

### 8.4 速度
- 只采集、先不定处理方式〔定〕。〔提〕"慢"= 今天的中位数比同一 Agent+模型过去 7 天的中位数低多少；首字等待与生成速度分开看；只读已有日志，不发测试请求。

### 8.5 谁做最终判断
- **代码**做硬过滤：剔除撞限、认证失效、过期数据标注、规则里的禁止项。
- **调用方 Agent（rootorc/suborc）**读事实与规则后自己做最终选择；不再需要 Jev 当决策模型，也就不需要 API key〔提〕。
- 推荐只是建议，不拥有派活权，不在已有会话里静默换模型（沿用 RFC 0001 §3.1）。
- **一次查询就够**〔定，Human 2026-11-19〕：Agent 不自己跑采集和判断。
  - 服务把事实、标签、规则和额度预测合成一份"当前策略"，存在 SQLite 里，按采集节奏更新。
  - Agent 照 Skill 调一次 `opena2a recommend`（或 MCP 里的同名工具）就拿到结果：毫秒级，不花模型 token。
  - Agent 不直接调用额度工具，也不频繁刷新。额度读的是全局额度统计与预测（7.3、8.2）的缓存，带观测时间；过期由服务自己重查。
  - 策略由 Human 通过第 11 节的"中层·改"来更新：改规则、标签、手册文件，或者告诉 rootorc。
  - P3 时还没有常驻服务，`recommend` 在 CLI 里现算；P4 起由服务预先算好。对 Agent 来说都是一次调用。
- **服务内的决策模型（可选一层）**〔提〕：Jev 这类"只答题不生成"的模型（是非/选择/打分，带置信度），几乎不花钱，适合做窄分类：认不出的屏幕或日志文本属于哪类事件、一段时间算不算有进展、该走哪本手册。它不能执行操作，也不能多步诊断。AR 在 2026-10-08 用它推荐组合时效果一般（effort 为空），所以启用前先用 dogfood 的真实样本（Codex 限额屏、agy 401、信任提示、正常工作的屏幕）做小测试集验证；置信度低时交给 a2aops。在线的 jev-1.13-free 需要 API key，免费档可能变化；RSI-Jev 是兼容 Jev 接口的开源 4B 模型，可在本机运行作为备选（约 10GB 显存）。

## 9. 输出

`opena2a recommend --role suborc --task design --json`（字段为草案〔实现者可调〕）：

```json
{
  "route_id": "r-20261119-0042",
  "role": "suborc",
  "task_kind": "design",
  "posture": "normal",
  "primary": {
    "agent": "antigravity", "account": "<agy-ultra>", "model": "gemini-4-neon-high",
    "effort": "high", "covers": ["suborc"], "worker": "grok",
    "launch": "orca orchestration worker-start --agent antigravity --model gemini-4-neon-high --spec-file ...",
    "reasons": [
      {"rule": "R-daily-medium", "fact": "task_kind=design 不在超高模用途池"},
      {"rule": "R-tier-suborc", "fact": "quota.<agy-ultra>.gemini weekly 22% used @2026-11-19T10:05"}
    ]
  },
  "fallbacks": [{"agent": "codex", "account": "<codex-prolite>", "model": "<sol>", "effort": "high", "worker": "grok"}],
  "excluded": [{"model": "Orchestrator (Neon)", "rule": "R-agy-no-orchestrator"}],
  "warnings": ["AA snapshot 2026-11-01 is 18 days old"],
  "facts_as_of": "2026-11-19T10:05:00+08:00"
}
```

每次推荐都记一条决策（带 `route_id`）；派遣结束后上报结果（完成与否、耗了多少额度、Human 评价），用 `route_id` 对上（借鉴 openJiuwen model-router 的 decision/feedback 合同）。

## 10. 运行时操作

### 10.1 事件与分级

| 事件 | 发现方式 | 谁处理 | 自动吗 |
|---|---|---|---|
| Codex 撞限 | 日志 `rate_limits`、屏幕提示 | a2aops：`codex-auth switch` → 给停下的会话发"继续" | 自动〔定，已实测〕 |
| agy 撞限（需全局切换） | 日志、屏幕 | a2aops：按 10.3 的 agy 手册 | 自动〔定，较复杂〕 |
| agyw 单独账号会话撞限 | 同上 | a2aops：用另一账号新开会话并交接 | 自动 |
| grok 撞限 | 同上 | a2aops：`grok-switch run <账号>` | 自动 |
| 认证失败（如 agy 401） | 屏幕/日志报错 | a2aops：按对应修复手册（agy 用 `repair-agy-access`）；修不好报 rootorc；router 期间把该账号标为不可用 | 自动修复，失败上报 |
| 卡在信任/权限确认提示 | 屏幕 | 报 rootorc（不替别的 Agent 答提示） | 否 |
| tab 消失 | Orca terminal/agent list | 报 rootorc | 否 |
| 空转/卡住 | 日志 N 分钟不增长 → 卡住；反复同样的工具调用与结果 → 打转；长时间花 token 无文件改动 → 只汇报 | a2aops 判断后报 rootorc | 只汇报 |
| 速度异常 | 速度样本 | 记录，处理方式待定 | — |
| agy 报 401 后停下 | 屏幕/日志 | a2aops：自动发"继续"，每个 tab 最多 3 次，仍失败转认证修复手册 | 自动〔dogfood 规则〕 |
| agy 资格检查失败（`Eligibility check failed … loadCodeAssist: EOF`） | 屏幕 | 先查线路；线路正常就重启这个 agy 进程（P-agy-eligibility-restart），发消息或"继续"没用，因为 agy 会记住启动时的失败 | 自动〔dogfood 2026-11-19〕 |
| 派活后迟迟没开工 | Orca dispatch 若干分钟仍是 `start_unknown`、没有心跳 | 读屏认出原因，按对应手册处理；认不出就告警 rootorc | 自动读屏，处理视原因〔dogfood 2026-11-19〕 |
| Agent 空闲超过 15 分钟 | Orca agent list、日志 | 告警所属 rootorc | 只告警〔dogfood 规则〕 |
| Codex 闲置超过 1 小时 | 日志 | 缓存已冷，换模型/换账号不再多付重读成本，是按规则调整的时机 | 按规则〔dogfood 规则〕 |
| 使用重置卡 | — | **只有 Human** | 否〔定〕 |
| rootorc 将撞限 | rootorc 额度快照 | a2aops 拉起备份，rootorc 写交接（10.5） | 自动 |

**处理分层**〔提〕：① 服务代码认得出的（按版本记录的提示文本）直接按手册执行；② 认不出的交给决策模型分类（见 8.5，可选）；③ 需要多步推理的交给 a2aops；④ 涉及任务的判断交给对应项目的 rootorc；⑤ 只有人能做的交给 Human。

**多个 rootorc**〔提〕：一台机器上可能有多个 rootorc（每 1–3 个 Orca 项目一个）。事件按两类路由：
- 账号级（如 Codex 账号撞限）：a2aops 只处理一次，处理结果通知所有受影响的 rootorc。
- 会话级（卡在提示、tab 消失、空转、单个会话报错）：只通知该会话所属项目的 rootorc，归属以 A-O Registry 的项目/Run 记录为准。

将来允许 Agent 自动用卡的最低条件〔定〕：5h 限（有的话）与周限同时撞，且周窗口剩余时间超过一半，且没有同等或更高智能可用。

告警本身由**服务的代码**直接发出，不依赖 a2aops 存活。投递梯子〔提，依据 dogfood〕：① Orca `orchestration send` 给当前在任的 rootorc（按 Registry 名字解析）；② 信箱消息超过 15 分钟未投递，直接往该 rootorc 的终端打一行提醒（写明的例外，原因见 10.6）；③ 仍无回应则通知 Human。因此 rootorc 必须在 A-O Registry 登记 canonical 名称；各会话属于哪个角色，也以 Registry 的 `role` 字段为准。rootorc 也联系不上时，直接通知 Human〔实现者：Orca 通知或系统通知〕。

### 10.2 撞限的 Codex 边界情况（需在手册里防住）
1. 账号有 credits 时撞限可能不停而改扣付费额度——切换前检查 `credits.has_credits`。
2. 目标账号也快满——切之前先查。
3. 非交互 `codex exec`（定时任务、worker）撞限直接退出，"继续"无效，要重新派。
4. 撞限前发给它的消息会丢——切完重发，接收方按 nonce 去重（dogfood 已遇到）。
5. 回合在写文件中途被切断——发"继续"前先让它看 `git status`。
6. 切回原账号不是零成本——要等所有 Codex 会话下次全部停下。

### 10.3 操作手册（playbook）

每本手册：编号、适用工具与版本范围、前置检查、步骤、事后验证、失败时怎么办。执行前对版本，版本不在范围内就不执行、标记待复核；执行后必须验证；验证失败就停并上报，不猜着重试。

已知手册（草稿）：
- **P-codex-switch**：`codex-auth switch <账号>`（Plus `<codex-plus>` ↔ Pro Lite `<codex-prolite>`）→ 验证日志 `plan_type` → 给停下的会话各发一次"继续"（用 Orca 邮件 `orchestration send`，不直接往别的 Agent 终端打字；Orca 能否唤醒撞限后停下的会话待实测）。codex-auth 在所有 Codex 会话停止时自动重启 daemon。
- **P-agy-global-switch**（依据 2026-11-18 的实际操作）：
  1. 保存每个 agy 会话的 session ID 与 tab/worktree 对应关系（`~/.local/state/agy-auth/session-restarts/`，权限 0600）；
  2. 所有使用默认 HOME 的 agy 经 `/exit` 退出，Orca tab 与工作区保留；
  3. `agy-auth switch --target=cli <agy-ultra>`；
  4. `agy models` 确认模型（如 Gemini 4 Neon），`agy-auth current` 确认账号；
  5. 按原 session ID 恢复会话，给原来在干活的发"继续"。
  - 坑：旧 agy 进程还活着时，刷新登录会把旧账号写回默认凭证（11-18 切换约 50 分钟后被改回 <agy-pro>）。所以必须先全部退出，切完复查 `agy-auth current`。
  - 与 Codex 不同：agy 两个额度池分开，gemini 池撞了，用 Opus 的会话不会停、进程还活着，所以不能直接切。
  - 第 2 步要往其他 Agent 的终端输入 `/exit`，这是 Orca 指南默认不允许的操作。Human 已同意 agy 切换可以自动做，因此本手册是写明的例外，别的手册不得照搬。
- **P-agyw-launch**：`agyw exec <agy-ultra>|<agy-pro>` 启动指定账号的隔离 agy；旧对话不能直接续，要交接。
- **P-grok-switch**：`grok-switch run <账号> -- <参数>`（单会话）或 `switch`（全局）。
- **P-agy-auth-repair**：调用 `repair-agy-access` Skill。2026-11-19 发现它依赖的本机代理配置结构在 11-16 变了，脚本整体失效（退出码 1），已标"待复核"。
- **P-agy-eligibility-restart**（dogfood 2026-11-19）：worker 启动时正赶上本机代理重载，资格检查断开，此后 agy 每条消息都报同一个 EOF。处理：确认线路正常 → 确认 worktree 没有未保存的改动 → `orchestration worker-stop --dispatch <id>` → `orchestration worker-start --task <task> --retry-of <id> --worktree <同一 worktree> --agent antigravity --model <原模型>` → 读屏确认开工。不能用 `--terminal` 在原终端重开（dispatch 还开着，会被拒）。
- **手册依赖检查**（dogfood 2026-11-19）：每本手册写明依赖的外部配置结构（例如代理配置里的分组名和字段），执行前先检查；不符合就不执行、标"待复核"并上报，不硬跑。
- 启动时指定账号：Orca `account select --agent codex|claude|antigravity --account <id>` 可让新启动的 Agent 用指定账号（不含 grok、cursor），本机尚未登记托管账号，待实测。

切换账号的代价（实测）：Codex 切换后第一轮只命中 2.5%–6% 缓存，第二轮起恢复约 100%；每切一次，每个会话按全价重读整段上下文（最大一次约 47 万 token）。停着等待本身也会让缓存过期，两者分不开。agy、Claude、grok 待测。

### 10.4 a2aops：运行方式与防死锁〔提〕
- 全局一个、固定 DSH、由服务托管一个持久会话（见 5.2）。Human 原先提出的"按低智能额度排序选 a2aops（grok > cursor-agent > Luna/Hydrogen/dsh）"改为只用于 worker；a2aops 不再需要这条排序。
- **谁盯谁**：systemd 管服务（挂了自动重启）；服务管 a2aops 会话（DSH 进程异常就重新续接同一会话）；服务每分钟写心跳，每个 rootorc 的 Skill 在回合开始时检查心跳，超时就告诉 Human。不再让 a2aops 常驻轮询服务：a2aops 由服务喂事件，服务挂了它也不会被叫到；让它常驻轮询，又回到"常驻会话需要有人管"的问题。
- **防死锁**：告警和已知手册的执行都在服务代码里，不依赖任何 Agent；DSH 是非订阅的付费 API，不会因订阅撞限卡死。DSH 本身出错时，服务代码直接告警 rootorc 和 Human。
- 手册步骤里需要的 Orca 操作照常调用 Orca CLI；Orca 本身出问题时，只告警不操作。
- a2aops 只能执行手册里列出的操作；手册外的事一律上报。
- 每次运行的提示只含事件编号；a2aops 用 `opena2a events show <id>` 读事件详情和对应手册，结果用 `opena2a events resolve|escalate <id>` 写回。

### 10.5 rootorc 交接〔定，含〔提〕补充〕
1. rootorc 5h 额度到 90% 或周额度到 95% 时，启动一个同等智能、额度较足的备份。〔提〕由 a2aops/服务负责盯额度和拉起备份，备份不必提前开着耗额度。
2. rootorc 写交接给备份。
3. rootorc 撞限后，备份读 rootorc 自交接之后的对话（`handoff`/AO 会话读取），用 Orca `orchestration run-use --id <run> --from <handle>` 接管 Run，接管任务。
4. 〔提〕接管后 A-O Registry 里 rootorc 的名字改指向备份，Human 和 suborc 找的仍是同一个名字。
5. 〔提〕rootorc 额度恢复后不自动换回；等备份自己快撞限时再交接回去，避免来回切。
6. 备份优先级：agy Opus 5.5 > agy Carbon high > agy Hydrogen xhigh > Codex Astra〔定〕。边界情况〔定〕：备份正在用 agy Opus 5.5，而 claude/gpt 池即将耗尽时，按优先级往下切（Carbon 走 gemini 池）。
7. 所有 rootorc 都是 Claude、共用同一个 Pro 账号，会同时接近撞限、同时需要备份。每个 rootorc 各配一个备份〔定〕，项目上下文互不混杂；按上面的优先级分配，某一档额度不够分时，剩下的往下一档排〔提〕。

### 10.6 服务发现、注册与 Orca 投递问题

**dogfood 发现的 Orca 问题**（2026-11-19）：rootorc 会话里挂着后台任务时，Orca 认为它在忙，不往它的终端投递唤醒提示。结果 00:34 以后的汇报全部"未投递"；停掉后台任务、结束那一轮后，积压的 15 条消息才一起送达。结论：
- 监视器必须在 Agent 会话之外运行（本设计里就是常驻服务），不能挂在 rootorc 会话里当后台任务。
- 告警按 10.1 的投递梯子走，信箱超时未投递时才直接打字提醒。
- 该行为记为 Orca 的上游问题，单独跟踪。

**rootorc 怎么找到服务、服务怎么知道有哪些 rootorc**〔Human 提议，细节为〔提〕〕：
- 所有 Agent 共享同一个 Skill `opena2a`，写明怎么用服务。沿用本机现有的共享方式：Skill 放在 `~/.agents/skills/`，各家 Agent 的 skills 目录用符号链接指向它。
- 服务暴露 MCP（与 CLI 同一组能力：`recommend`、`report`、`quota`、`events`、`whoami` 等），各家 Agent 按自己的 MCP 配置接入；CLI 作为不支持 MCP 时的兜底。
- 注册：身份仍以 A-O Registry 为唯一来源，服务不另建第二个 Agent 注册表（沿用 orca-a2a-comm 的边界）。OA 初始化写入 Registry 后，服务导入它，得到每个 rootorc 的名字、项目、角色与 Orca 句柄；每个 rootorc 当前用哪个订阅，由服务从切换工具和会话日志得出。
- 这样 a2aops 能查到有哪些 rootorc、它们在用什么订阅、怎样用 Orca 给它们发信。

### 10.7 会话搬迁（relocate）〔定：Human 2026-11-19 要求做成组件；细节为〔提〕〕

- **是什么**：把一个正在用的会话连同完整上下文，从一个 worktree 搬到另一个 worktree，在新 tab 里用同一家的原生恢复命令继续，旧 tab 关掉。会话 ID、上下文、权限和 effort 都不变。
- **和交接的区别**：交接是新会话读旧会话，可以换一家 Agent，但上下文会损失；搬迁是同一个会话换目录，不换 Agent，上下文不丢。某家不支持在另一个目录恢复同一会话时，退回交接。
- **首个 dogfood**（2026-11-19，搬的是 Claude rootorc，由 agy worker 执行）：
  1. 备份会话 JSONL；
  2. 让会话优雅 `/exit`；
  3. 把 `~/.claude/projects/<旧目录 slug>/<id>.jsonl` 移到新目录的 slug 下，保留 memory、file-history、session-env；
  4. 在目标 worktree 新建 Orca tab，带原来的权限和 effort 执行 `--resume`；
  5. 处理信任提示，验证会话状态；
  6. 关闭旧 tab。
- **归属**：
  - `sessions` 每家一个适配器，回答"会话文件在哪、怎么恢复、要连带搬哪些文件"，只读；
  - `ops` 的手册 P-session-relocate 负责执行：前置检查、步骤、验证、失败恢复；
  - Orca 负责建 tab、发 `/exit`、关 tab；
  - A-O Registry 在搬迁后重新绑定：名字不变，更新句柄和 worktree。
- **入口**：`opena2a session relocate --terminal <handle> --to <worktree> [--dry-run]`。先用 `--dry-run` 列出要移动的文件、要做的 Orca 操作和验证项。
- **规矩**：
  - 往别的 Agent 终端输入 `/exit` 是写明的例外（同 P-agy-global-switch）。每次搬迁要先经 Human 或 rootorc 确认（自主阶段 A），a2aops 不自动触发。
  - 先备份再移动。验证失败就按备份恢复原位，旧 tab 不关。
  - 会话正在一轮里（在回复、挂着后台任务）时不搬。
  - Claude 的项目记忆按目录分开存放，搬迁时把旧目录的记忆合并到新目录，不覆盖同名文件，并在报告里列出。
  - 被搬的会话如果是某个 Orca Run 的 coordinator，要用 `run-use` 把绑定转到新句柄。
- **分期**〔提〕：
  - Claude 的手册已按这次 dogfood 写成文档：[P-session-relocate-claude](../playbooks/P-session-relocate-claude.md)，现在就可以手动照做；
  - 代码在 P6 随 `sessions` 一起做，先做 Claude；
  - 其他家按使用频率逐个加：Codex → agy → grok → cursor-agent → dsh。每家先实测"能否在另一个目录恢复同一会话"。

## 11. 迭代

**自我改进分三层〔定，Human 2026-11-19 提出，rootorc 精简后 Human 认可〕：三层概念、两套机制、一条规则。**
- **内层·跑**：a2a 服务和 a2aops 按规则、手册、标签执行。AA 数据、额度等动态数据自动刷新，档位跟着现算，不改代码。
- **中层·改**：suborc 在仓库里改规则、手册和代码，走"先写测试 → 审查 → Human 批准"；下面的自主阶段 A/B/C 决定哪些改动可以不问 Human。
- **外层·改"怎么改"**：就是中层流程本身的那几份文件，比如自主阶段的升降条件、审查门槛、写计划的 Skill。它用同一套中层流程改，不另造机制，但有一条硬规则：改这一层永远要 Human 批准，永远停在 A 阶段。这样就不会出现"谁来改外层"的无限套娃。

- **规则带前提**：每条规则写明依据（例："Claude 当 rootorc"的前提是"只有 Pro 额度"和"沟通最强"）。刷新数据时发现前提变了（AA 出新模型、订阅变化、到期日临近），把规则标出来，由 rootorc 拿去问 Human，不悄悄改。
- **数字类规则的自主阶段**（Human 选 A，问如何过渡到 C）〔提〕：
  1. A（现在）：只提建议，Human 批准才生效；记录每条建议、决定和事后结果。
  2. 升 B：某一类建议连续 10 次被原样批准且事后无问题 → 在 Human 给的范围内自动调整，每天汇总。超范围仍问。
  3. 升 C：某组合在某角色上攒够约 30 次派遣 → 先"影子运行"学习算法（只记录它会怎么选，不生效），对比一段时间不比规则差才接手，随时可退回规则。
  4. 降级：Human 推翻一次自动改动，该类退回上一级。
- **例外**：实测事实（账号实测额度上限、刚被限流后暂停使用该账号）自动更新，不算规则。
- **操作手册按版本迭代**：每本手册记适用版本；工具升级后先标记待复核；撞限提示、报错文本的识别规则也按版本记录，认不出就上报。

## 12. 存储（草图）〔实现者定表结构〕

本服务分两部分〔定，Human 2026-11-19〕：**infra**（代码、服务、Skill，随仓库发布）和 **data**；data 又分 public（随仓库发布的映射表、规则）和 private（本机私有目录里的一切）。

- 数据目录在仓库外（如 `~/.local/share/opena2a/`），私有，0700/0600。
- 主要表：`agents`、`accounts`、`quota_pools`、`quota_snapshots`、`reset_cards`、`speed_samples`、`sessions_index`、`events`、`decisions`、`outcomes`、`rules`（含前提、阶段、版本）、`rule_proposals`、`playbooks`、`playbook_runs`、`a2aops_runs`、`facts_public`（快照）、`advice`（Human 建议条目）。
- 规则、手册、角色定义、Human 建议以**人可读文件**为准（便于 Human 和 rootorc 直接改），数据库存运行记录与快照。

### 12.1 公有数据与私有数据如何分开、怎样保证私有不发布〔提〕

1. **物理分离**：公有数据只在仓库的 `data/public/`；私有数据只在仓库外的数据目录（`~/.local/share/opena2a/`，权限 0700/0600），永远不在 git 工作区里。
2. **代码分离**：读写私有库的代码没有任何导出或发布命令；生成公共快照的代码只能读公有库，测试验证它打不开私有库路径。
3. **字段白名单**：公共快照只输出白名单字段（模型、Agent、档位、分数、公开价格、来源链接、日期），白名单之外的字段一律丢弃。
4. **占位符**：手册、规则、文档里的账号一律用占位符（`<agy-ultra>`、`<codex-plus>` 等），真实账号名到占位符的映射只存在私有配置里。
5. **提交前与 CI 双重检查**：pre-commit 钩子和 CI 扫描私有标记（本机账号名、邮箱、token 形态的字符串、API key 形态如 `aa_` 加 32 位字母数字、私有库的表名和字段名），命中即拒绝提交或合并。仓库的 `.gitignore` 也要加上 `.env` 和 `secrets*`。密钥一律放在 `~/.config/opena2a/secrets.env`（0600），不放进仓库目录。
6. **"转公开"必须经人确认**：Agent 调研得到的公共事实（AA 快照、论坛评价）先进待审区，Human 确认后才进 `data/public/`；Human 的个人建议永远不能转公开。

### 12.0 用什么存〔定，Human 2026-11-19〕
- 现状：OpenA2A 现在没有数据库。它每次直接读 A-O Registry（`ao agent-registry`）和一份绑定 JSON，由浏览器把关系图画出来。要并进来的仓库里，AC 有 SQLite 存储（标准库 sqlite3，带迁移和备份）；AH 的会话搜索也用 SQLite（BM25，可选接向量）；AR 用 YAML。外部的 agentsview 有自己的 SQLite。
- 方案：只用一个 SQLite 文件（标准库），放在私有区 `~/.local/share/opena2a/opena2a.sqlite`（0600），复用 AC 的迁移和备份代码。
- 不用向量库：目录数据只有几百个组合、几千条事实，查询都是精确过滤和连接；会话的语义搜索已经有 agentsview 和 AH 提供。
- 不用图数据库：关系最多两三层（Agent→账号→额度池，模型→组合，rootorc→备份），用表加递归 CTE 就够；界面上的关系图继续由前端从 JSON 画。
- 什么时候重新考虑：要对大量论坛评价或规则做语义检索时，在同一个 SQLite 文件里加 sqlite-vec 扩展；出现成千上万节点的多跳查询时，才考虑图数据库。

### 12.2 模型目录：组合、事实、标签与默认（JAR-46）〔定：Human 2026-11-19 的建议，rootorc 审阅后调整〕
- **组合**（combo）= Agent × 模型 × effort，记录 CLI 里的模型 id（如 `gemini-4-neon-high`）和所在额度池。
- **事实**（fact）只存数字：AA 智力指数、AA Coding Agent 指数、每百万 token 价格、单任务成本、速度、本机缓存命中率。每条都带来源、日期和置信度。
- **标签**（label）是判断，挂在模型或组合上。取值有三种：
  - `forbidden`（禁用）：任何规则都不能选；
  - `discouraged`（不建议）：只有用途规则明确要求时才能选，例如超高模用途池选 Neon xhigh；
  - `recommended`（建议）：正常可选，一般是接近 Pareto 线的组合。

  每条标签带原因代码（`lazy`、`cache-miss`、`overpriced`、`knee` 等）、证据、来源（human / measured / aa）、设定人和时间、前提、到期日，并保留历史。
- **默认**（`is_default`）单独记：每个 Agent 的每个模型最多一个默认 effort，用于没有其他要求的情况。它不放进标签，因为默认的那个通常同时也是"建议"。
- **继承**：模型上的标签作用于这个模型的所有 effort。任何一层是 `forbidden`，这个组合就禁用。
- **专长**（specialty）：模型级的能力标签，供 R-specialty 用，例如 Carbon 的安全攻防。
- **首批标签**（2026-11-19）：
  - forbidden：gpt-6.2-astra 的 medium 及以下（Human 实测会偷懒，AA 分数看不出）；agy 三种 Orchestrator（本机缓存命中 7–9%）；Gemini 3.8 Flash（智力指数 30.8，单任务成本 7.77 美元）。
  - discouraged：Neon xhigh（比 high 智力指数只高 1.8，成本高 72%）。
  - default：Neon high。
- **档位不入库**：每次从事实加标签现算，所以 AA 一更新，档位就跟着变。
- **隐私**：Human 设的标签和本机测量值存私有库；AA 原始数字也只存本机（见第 7.1 节）。标签算公有还是私有，Human 还没定，所以暂时一律不公开〔定，Human 2026-11-19〕；公有的标签文件先留空。

## 13. Skill 与 CLI 入口〔提〕

- 入口：共享 Skill（`~/.agents/skills/` + 各家符号链接）+ 服务的 MCP + CLI 兜底（见 10.6）。
- `opena2a`（所有 orc 读）：角色与分工、何时调用 `recommend`/`report`、如何上报事件、交接命令（并入 AH 的四个命令）。
- `opena2a-a2aops`（只有 a2aops 读）：手册索引、能做与不能做、上报格式。
- CLI：`opena2a recommend | report | facts | quota | speed | events | handoff ... | rules | playbook | daemon`。
- 旧 Skill（router-initialize、router-recommend、costbook-*、handoff）迁移后删除或改为指向新 Skill。

## 14. 迁移计划（高层）

1. 在 OpenA2A 内建好模块骨架与服务数据库。
2. 迁 AH：adapter → `sessions`，四个命令 → `handoff`（保留命令名兼容）。
3. 迁 AC：数据模型、能力目录、AA 快照导入 → `facts`；丢弃公网 API、Docker 发布链路〔提〕。
4. 迁 AR：推荐与库存逻辑 → `router`；丢弃 HTTP CostClient、AC 子模块、默认服务地址；Jev 改为可选〔提〕。
5. 新写 `telemetry`、`ops`、`daemon`。
6. 三个旧仓库：README 指向 OpenA2A 后归档〔定，按 rootorc 推荐〕。迁移时一并处理以下三处〔定，按 rootorc 推荐〕：
   - AR 未推送的 `6a9b0f2`：先检查不含私有数据，再推送到远端保留历史，然后归档（这段 HTTP 代码不会迁移）。
   - AH 未提交的 `SKILL.md` 改动和 `references/continuation-reading.md`：这是 10-05 改进 handoff Skill 留下的文档，内容完整，先提交到 AH，再随迁移并入；`src/agent_handoff.egg-info/` 是构建产物，加进 `.gitignore`，不提交。
   - AC 未提交的 `.gitignore`（新增 `.worktrees/`）：提交。AC 两个已合并且干净的 worktree（`ac-dx-1.1`、`ac-public-1.2`）归档时一并清理。
   - 另：AR 里三个来历不明的未跟踪文件（`src/arborist_orca/release_resolver.py`、`tests/test_release_resolver.py`、`github-promotion-guide.md`）看起来属于 Arborist-Orca，归档前先确认归属，不随迁移带走。

## 15. 术语表（草稿，设计定稿后对齐）

| 名称 | 指什么 | 定义在哪 | 你以后怎么改 |
|---|---|---|---|
| rootorc | 唯一和你沟通的编排者 | `roles` 文件 | 改角色文件，或告诉 rootorc |
| suborc | 设计/调研/review/子编排 | `roles` 文件 | 同上 |
| worker | 执行者 | `roles` 文件 | 同上 |
| a2aops | 全局唯一的运维 Agent，固定 DSH，由服务托管；与 a2a 服务同级（原名 rootops） | `roles` 文件 + `opena2a-a2aops` Skill | 换 Agent 改配置；能做的事改手册 |
| 消耗预测 | 按当前消耗速度估算某个池多久用完 | `quota` 输出的 `forecast` | 改预测窗口（数字规则） |
| 决策模型 | 服务里做窄分类的"只答题"模型（如 Jev），可选 | 服务配置 | 开关与置信度阈值改配置 |
| 备份 rootorc | rootorc 将撞限时的接任者 | `roles` 文件 | 同上 |
| 常驻服务 | 本机全局的采集/数据库/告警/API/WebUI | `daemon` | `opena2a daemon` 命令 |
| 组合 | Agent + 模型 + effort（+ 账号） | — | — |
| 智能档 | 超高/高/中/低四档，按 AA 智力指数现算，不入库 | 规则文件 `rules/tiers.toml` | 改阈值；新模型推出时告诉 rootorc |
| 动态模型分档 | suborc 按 AA、本机模型列表和你的规则重做分档，你批准后生效 | 分档表 `tiers.json` | 让 rootorc 派一次分档任务，或直接改表 |
| 超高模用途池 | 允许用高档模型的任务类别（现有科研、前沿、3D） | 规则 `R-super-pool` | 告诉 rootorc 加减类别 |
| 额度池 | 一个账号里单独计算额度的一份（如 gemini 池、claude/gpt 池） | 账号文件 | 告诉 rootorc 或改账号文件 |
| 窗口 | 额度重置周期：5h、周、月 | 账号文件 | 同上 |
| 重置卡 | Codex 存起来的一次性重置，各自过期 | 采集结果 | 不可改，只读 |
| 重置预测 | Reset Radar 对提前重置的预测 | 公共事实 | — |
| 额度态度 | 省着用 / 正常 / 猛蹬 | 规则文件 `R-posture-*` | 改阈值（按自主阶段） |
| 撞限 | 某个池在当前窗口用尽 | 事件类型 | 识别规则按版本改 |
| 空转 | 卡住或原地打转 | 事件类型 | 阈值按自主阶段改 |
| 速度样本 | 首字等待 + 生成速度 | 采集结果 | — |
| 推荐 | `recommend` 的输出 | 第 9 节 | — |
| 降级链 | 首选之后的备选顺序 | 推荐输出 | 由规则决定 |
| 规则（R-xxx） | 带编号、带前提的判断条目 | 规则文件 | 报编号给 rootorc，或直接改 |
| 前提 | 规则成立的依据，变了就复核 | 规则文件 | 同上 |
| 自主阶段 A/B/C | 规则能不能自己调 | 规则文件 | 你批准升级/降级 |
| 操作手册（P-xxx） | 带版本范围的操作步骤 | `playbooks/` | 改手册文件或告诉 rootorc |
| 事件（E-xxx） | 服务发现的需要处理的情况 | 第 10.1 节 | 分级表改动需你批准 |
| 公共事实 / 本机事实 | 来自外部 / 来自本机的输入 | `facts` | 公共：刷新快照；本机：改建议文件 |
| 建议（A-xxx） | 你给的经验与偏好条目 | 建议文件 | 直接说，rootorc 记录 |
| 交接 | 会话之间的接力说明 | `handoff` | — |
| 会话搬迁 | 同一个会话连同上下文换到另一个 worktree 继续 | `sessions` + 手册 P-session-relocate（10.7） | 改手册；每家支持情况改适配器 |

## 16. 未决问题（需要 Human）

已答（2026-11-19）：备份 rootorc 优先级、cursor 额度池、公共数据发布、旧仓库与未提交改动的处理，见正文。

仍待 Human：
（2026-11-19 已答：每个 rootorc 各配一个备份；a2aops 暂时固定 DSH、由服务托管，后续支持切换。）

目前没有阻塞设计的问题；剩余事项见第 17 节。

## 17. 留给实现者

- 数据库表结构、CLI 参数细节。
- 各 CLI 的 headless 参数、各家会话日志里速度与报错字段的解析。
- agy `gen_metadata` 字段含义的样本确认；grok/cursor/dsh 的 token 字段。
- 服务的进程管理方式（systemd 用户服务等）与 WebUI 页面布局。

## 18. 参考

- [openJiuwen model-router](https://github.com/openJiuwen-ai/model-router)：decision/feedback 合同、状态外置、样本不足保守默认。
- [quota-mcp](https://glama.ai/mcp/servers/fxyu5ttik3)：实测校准额度、被限流后短期否决、读不到时放行并警告。
- [9Router](https://github.com/decolua/9Router)：订阅→便宜→免费的降级顺序与各家窗口表。
- [oh-my-opencode categories](https://www.mintlify.com/code-yeongyu/oh-my-opencode/concepts/categories)：任务类别 → 首选 + 降级链。
- [LLMRouter](https://ulab-uiuc.github.io/LLMRouter)：样本足够后的学习型路由（C 阶段参考）。
- [Artificial Analysis Coding Agents](https://artificialanalysis.ai/agents/coding-agents)：指数、成本、Pareto 线。
- [Codex Reset Radar](https://www.stork.ai/en/codex-reset-radar)、[Codex 重置卡讨论（V2EX）](https://www.v2ex.com/t/1227069)。
- token 统计：[tokscale](https://github.com/junhoyeo/tokscale)、[ccusage](https://landscape.jimmysong.io/projects/ccusage/)、[toll](https://github.com/Fullstop000/toll)。
- 本仓库：[RFC 0001](../rfcs/0001-opena2a.md) §3.1、[0004 产品范围](0004-agent-os-product-scope.md)。
