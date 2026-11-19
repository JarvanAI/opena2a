# Agent OS 运行层执行计划（0011）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标：** 按 [0010 设计](0010-agent-os-runtime-design.md) 分九期把 AR、AC、AH 并进 OpenA2A。本文先给九期路线，再把第一期"模型目录"展开到可以直接动手的程度。第一期做完后，`opena2a models list` 能用 AA 数据、本机模型清单和标签现算出每个组合的智能档。

**架构：** 继续用 OpenA2A 现有的标准库 Python，不加运行时依赖。私有数据放一个 SQLite 文件和几个 TOML 配置文件，都在仓库外；公有的映射表和规则放在包内的 `opena2a/data/`。

**技术栈：** Python ≥3.11 标准库（`sqlite3`、`urllib`、`json`、`tomllib`、`subprocess`），测试用 `unittest`。

**设计依据：** `docs/planning/0010-agent-os-runtime-design.md`。执行者要同时读本文和 0010。

---

## 一、分期路线

每期结束时，Human 都能拿到一个用得上的东西。每期单独写计划，上一期合并后再写下一期，因为各期的输入（额度工具、AA 页面、Orca 能力）一直在变，提前写细容易作废。

| 期 | 交付 | Human 拿到什么 | Linear | 依赖 |
|---|---|---|---|---|
| **P1 模型目录** | 隐私守门；SQLite 存储；AA 抓取；各家 CLI 模型清单适配器；标签；现算分档；`opena2a models` | 一条命令看全部组合的档位、价格、禁用原因和默认值，代替人工分档 | JAR-30、JAR-46 | 无 |
| P2 额度事实 | 账号私有配置（占位符映射）；Orca `account list` 的 `rateLimits`（激活账号，含 Codex 重置卡）为第一来源，`codex-auth` / `agy-auth` / `grok-switch` 补非激活账号，Codex 日志 `rate_limits` 兜底；agentsview 缓存命中；**消耗预测**；`opena2a quota` | 一条命令看所有账号、所有池的用量、重置时间和"按当前速度多久用完"，超过 10 分钟自动重查 | JAR-35（额度部分）、JAR-45（agentsview 部分）、JAR-48、JAR-50 | P1 的存储 |
| P3 推荐 | 规则文件（R-daily-medium、R-super-pool、worker 顺序、grok 到期日）；额度态度；`recommend` / `report`；决策与结果表；共享 Skill `opena2a` | Agent 派活前调一次 `recommend` 就拿到组合、启动命令和理由，不自己查额度、不花模型 token（0010 §8.5） | JAR-33、JAR-39（Skill 部分）、JAR-40（前提与到期日） | P1、P2 |
| P4 常驻服务与告警 | systemd 用户服务；定时采集；心跳；撞限、401、空闲超过 15 分钟等事件；投递梯子 | rootorc 不再看不到撞限：服务发现后用 Orca 邮件通知，超时没送达再直接提醒 | JAR-34、JAR-35（报错与空转）、JAR-36（事件与投递）、JAR-43 | P2 |
| P5 手册与 a2aops | P-codex-switch、P-grok-switch、P-agy-auth-repair，最后做 P-agy-global-switch；DSH 持久会话；`events show / resolve / escalate` | Codex 撞限后自动切账号并发"继续"，Human 只看汇总 | JAR-36（手册）、JAR-37、JAR-44 | P4 |
| P6 迁 AH、会话搬迁与 rootorc 交接 | `sessions` / `handoff` 模块；会话搬迁（先 Claude，其他家逐个加）；额度到 90% / 95% 时拉起备份；Registry 改指向备份 | 会话能带着上下文换目录；rootorc 撞限时任务不断 | JAR-31、JAR-38、JAR-49 | P4、P5 |
| P7 自己补的统计 | 速度、DSH、cursor 的 token、会话所属账号 | 速度异常能看到；DSH 和 cursor 的用量也能统计 | JAR-45（剩余部分）、JAR-35（速度） | P6 的 `sessions` |
| P8 实际成本 | 实购价、套餐实际包含的额度、复用 AC 的 M0–M7 | 每个组合"对我实际多贵" | JAR-47、JAR-32（只迁算法部分） | P2、P7 |
| P9 收尾 | MCP；旧仓库归档（0010 §14）；术语表；AA Coding Agent 指数网页解析；可选的 Jev 分类评估；自主阶段 B/C | 一个仓库、一份术语表 | JAR-29、JAR-39、JAR-40、JAR-41、JAR-42 | 前面各期 |

排序依据：Human 定的范围顺序是"先做 suborc 选择和撞限后切换或猛蹬的判断，worker 先用固定规则"，所以 P1 到 P3 先把选择链路打通；P4、P5 解决 dogfood 里最痛的"撞限没人看见"。AC 有一万行代码，本计划不整体搬：P1 只复用它的迁移和备份写法，M0–M7 算法到 P8 再迁，公网 API 和 Docker 发布链路不迁（0010 §2、§14）。

**分工（每期通用）：** rootorc（Claude Pro）只派活、看汇报、和 Human 沟通，不自己写代码。实现交给一个 suborc（派活时按额度在 Codex `gpt-6.2-sol` high 和 agy `gemini-4-neon-high` 之间选，按 R-daily-medium），在 Orca worktree 里按任务顺序做 TDD，每个任务提交一次；做完后由另一家的 suborc 只读审查整个分支，实现者修复审查意见；rootorc 核对验收证据后报告 Human。推送和开 PR 要先问 Human。

---

## 二、P1 模型目录：全局约束

本期每个任务都默认包含以下要求。

- Python ≥3.11，零运行时依赖（0010 §3，Human 2026-11-19 决定升版本）。人要改的文件（标签、规则、映射表、静态模型表）用 TOML，用 `tomllib` 读，代码不写这些文件。TOML 没有 null，可省字段一律用"省略"表示。外部格式（AA 响应、Codex 缓存）仍是 JSON。
- 全部测试：`python -m unittest discover -s tests -v`；另跑 `python tests/check_package.py`。已有测试必须保持通过。
- 私有路径：数据目录 `~/.local/share/opena2a/`（0700），数据库 `opena2a.sqlite`（0600）；配置目录 `~/.config/opena2a/`（0700），里面有 `secrets.env`（0600，`AA_API_KEY=`）、`labels.toml`、`private-markers.txt`。环境变量 `OPENA2A_DATA_DIR` 和 `OPENA2A_CONFIG_DIR` 可以覆盖这两个目录。测试只能用这两个变量指向临时目录，不能碰真实 home。
- AA：地址 `https://artificialanalysis.ai/api/v2/language/models/free?page=N`，请求头 `x-api-key`，免费档每 24 小时 100 次；本工具自己限 90 次。只要输出里有 AA 的数字，就必须带一行出处：`Artificial Analysis (https://artificialanalysis.ai)`。
- 不打印、不记录 AA key 和请求头。错误信息只给错误码。
- AA 的原始数字不进仓库：测试数据一律用编造的数字，提交说明里也不写真实分数。
- 仓库里只出现账号占位符（`<agy-ultra>`、`<codex-plus>` 等），不出现真实账号名或邮箱。
- 测试不联网，也不真正调用任何 CLI：抓取函数注入 `opener`，适配器注入 `runner`。
- 对其他 Agent 只读：只运行 `agy models`、`grok models`、`cursor-agent models`，每个限时 30 秒，不传 stdin；`~/.codex/models_cache.json` 只读 `fetched_at` 和 `models` 两个字段，忽略 `identity`。
- Agent 的 id 固定为：`antigravity`、`codex`、`claude`、`grok`、`cursor`、`dsh`。
- effort 从低到高：`low < medium < high < xhigh < max < ultra`。
- CLI 输出用英文，与现有 `opena2a` 一致。
- 分支：从 `feat/agent-os-v1`（已含 0010、0011、手册和 V1 前期文档的提交）在 Orca worktree 里开 `feat/runtime-catalog`。`docs/planning/0010`、`0011` 由 rootorc 在主 checkout 维护，实现者只改任务 7 指定的那一句。

## 三、P1 审查重点

以下五类情况，0010 没有写明，但最可能坑到使用者，按可能性排序。每条的测试已经加进负责它的任务。

1. **AA 出错**：key 没配、返回 401/403/429、网络断了。应当给出明确的错误码，信息里没有 key，也不留下半份快照。由任务 3 负责。
2. **AA 改版**：缺 `evaluations` 或 `pagination` 字段，或者模型数比上一份快照少一半以上。应当拒绝保存，继续用旧快照，并给出提示。由任务 3 负责。
3. **某个 CLI 不可用**：没装、超时、没登录（比如 agy 输出登录提示而不是模型列表）。只把这一家标为失败，继续用它上一次成功的清单并标出过期，其他几家照常。由任务 4 负责。
4. **标签文件写错**：TOML 语法错、取值或原因不在枚举里、标签指向本机没有的模型。格式错误要报出文件名和第几条；指向不存在模型的只给警告，不崩。由任务 5、6 负责。
5. **AA 改了 slug**：映射表里的 slug 在最新快照里找不到。这个组合应当显示 `unknown` 档并给警告，不能悄悄落进低档。由任务 6 负责。

## 四、P1 文件结构

| 文件 | 职责 |
|---|---|
| `scripts/privacy_scan.py`、`.githooks/pre-commit` | 提交前和 CI 中扫描私有标记 |
| `opena2a/paths.py` | 私有目录、数据库路径、读取 secrets |
| `opena2a/store.py` | 打开数据库、迁移、备份 |
| `opena2a/catalog/aa.py` | AA 抓取、规范化字段、保存快照 |
| `opena2a/catalog/inventory.py` | 各家 CLI 模型清单适配器，保存清单 |
| `opena2a/catalog/labels.py` | 标签、默认值、专长：读取、校验、解析、历史 |
| `opena2a/catalog/tiers.py` | 档位阈值、拐点判断 |
| `opena2a/catalog/build.py` | 把清单、事实、映射和标签合成目录 |
| `opena2a/cli_models.py` | `opena2a models refresh-aa / inventory / list` |
| `opena2a/data/aa-map.toml` | 公有：组合到 AA slug 和额度池的映射（我们自己的数据，不含 AA 数字） |
| `opena2a/data/static-models.toml` | 公有：没有只读模型列表命令的 Agent（claude、dsh）的模型，以及不列 effort 的 Agent（grok）的 effort |
| `opena2a/data/rules/tiers.toml` | 公有：档位阈值、拐点参数、过期天数 |
| `opena2a/data/labels.toml` | 公有标签，初始为空（见第六节 b 项） |

---

## 五、P1 任务

### 任务 1：隐私守门与 Python 3.11 基线

**文件：**
- 新建：`scripts/privacy_scan.py`、`.githooks/pre-commit`、`tests/test_privacy_scan.py`
- 修改：`.gitignore`（加 `.env`、`secrets*`、`*.sqlite`）、`.github/workflows/ci.yml`（在单元测试前加一步 `python scripts/privacy_scan.py --all`；Python 矩阵从 `'3.10', '3.13'` 改为 `'3.11', '3.13'`）、`pyproject.toml`（`requires-python = ">=3.11"`）、`CONTRIBUTING.md`（加一行：`git config core.hooksPath .githooks`）

**接口：**
- 产出：`scan_text(text: str, markers: list[str]) -> list[tuple[int, str]]`，返回（行号，类别）。类别有：`aa-key`（`aa_` 加 32 位字母数字）、`openai-key`（`sk-` 加 20 位以上）、`github-token`（`ghp_` 加 36 位）、`email`、`private-marker`。
- 邮箱白名单：`noreply@anthropic.com`、`*@users.noreply.github.com`、`*@example.com`。
- 私有标记从 `config_dir()/private-markers.txt` 读，一行一个，不分大小写按子串匹配；文件不存在就当没有标记（CI 就是这种情况）。
- `main(argv) -> int`：`--staged` 用 `git diff --cached --name-only` 取文件，用 `git show :<path>` 读暂存内容；`--all` 用 `git ls-files`。有命中返回 1，只打印 `path:line kind`，永远不打印命中的原文。

- [ ] **步骤 1：写会失败的测试**

```python
def test_finds_aa_key(self):
    self.assertEqual(scan_text('key=aa_' + 'A' * 32, []), [(1, 'aa-key')])
def test_marker_is_case_insensitive(self):
    self.assertEqual(scan_text('x\nswitch to FooBar', ['foobar']), [(2, 'private-marker')])
def test_allowlisted_email_passes(self):
    self.assertEqual(scan_text('Co-Authored-By: Claude <noreply@anthropic.com>', []), [])
def test_staged_output_never_echoes_secret(self):
    # 在临时 git 仓库里暂存一个含 key 的文件，运行 main(['--staged'])
    # 断言：返回 1；stdout 含 'leak.txt:1 aa-key'；stdout 不含 key 原文
```

- [ ] **步骤 2：运行测试，确认失败**：`python -m unittest tests.test_privacy_scan -v`，预期 `ModuleNotFoundError` 或导入失败。
- [ ] **步骤 3：实现** `scripts/privacy_scan.py`，并写 `.githooks/pre-commit`（内容是 `exec python3 scripts/privacy_scan.py --staged`）。测试通过 `importlib` 按路径加载这个脚本。
- [ ] **步骤 4：运行测试，确认通过**；再运行 `python scripts/privacy_scan.py --all`，预期退出码 0。如果命中已有文件，先看是不是误报：是误报就扩白名单，并在提交说明里写明原因。
- [ ] **步骤 5：rootorc 在本机写 `~/.config/opena2a/private-markers.txt`**（0600，内容是真实账号名、邮箱和 profile 名，不进仓库），然后运行 `git config core.hooksPath .githooks` 和 `python scripts/privacy_scan.py --all`，预期退出码 0。
- [ ] **步骤 6：提交**：`git add scripts/privacy_scan.py .githooks/pre-commit tests/test_privacy_scan.py .gitignore .github/workflows/ci.yml pyproject.toml CONTRIBUTING.md`，提交说明 `feat: guard commits against private markers`。

### 任务 2：私有路径与 SQLite 存储

**文件：** 新建 `opena2a/paths.py`、`opena2a/store.py`、`tests/test_store.py`

**接口：**
- 产出：`data_dir() -> Path`、`config_dir() -> Path`、`db_path() -> Path`（`data_dir() / 'opena2a.sqlite'`）。
- 产出：`read_secret(name: str) -> str | None`。同名环境变量优先，其次读 `config_dir()/secrets.env` 里的 `KEY=VALUE` 行；忽略空行和 `#` 注释，去掉值两边的引号。
- 产出：`open_db(path: Path | None = None) -> sqlite3.Connection`。
  - 父目录不存在就按 0700 建；文件先用 `os.open(..., 0o600)` 建出来再连接。
  - 设置 `row_factory = sqlite3.Row`、`PRAGMA foreign_keys=ON`、`journal_mode=WAL`。
  - 按 `PRAGMA user_version` 依次执行 `MIGRATIONS` 里还没跑过的迁移（AC `migrations.py` 的做法）。
  - 库的版本比代码新时，抛 `StoreError('schema_newer')`。
- 产出：`copy_database(source, destination) -> None`，从 AC `backup.py` 原样复制，错误码 `not_found / same_file / target_exists / failed` 不变，docstring 注明出处。
- 产出：`MIGRATIONS[0]`，后续任务要用的表如下：
  - `aa_snapshots(id INTEGER PK, fetched_at TEXT, ii_version INTEGER, model_count INTEGER)`
  - `aa_models(snapshot_id → aa_snapshots, slug, name, ii, cost_per_task, price_in, price_out, price_cache_hit, price_cache_write, tok_per_sec, ttft_s; PK(snapshot_id, slug))`
  - `aa_requests(at TEXT, status INTEGER)`
  - `inventory_runs(id INTEGER PK, agent, observed_at, ok INTEGER, error, source)`
  - `inventory_models(run_id → inventory_runs, model, effort NULL, cli_model_id)`
  - `label_history(id INTEGER PK, label_key, change CHECK IN ('set','removed'), payload TEXT, changed_at)`

- [ ] **步骤 1：写会失败的测试**：
  - `test_creates_private_files`：目录权限 `0o700`，文件权限 `0o600`。
  - `test_migrations_idempotent`：连开两次后 `user_version == len(MIGRATIONS)`。
  - `test_newer_schema_refused`：先把 `user_version` 设成 99，再 `open_db`，抛 `StoreError`，`code == 'schema_newer'`。
  - `test_copy_refuses_existing_target`：抛 `BackupError`，`code == 'target_exists'`。
  - `test_read_secret`：文件里有 `# c` 和 `AA_API_KEY="x"` 两行时得到 `'x'`；文件不存在时得到 `None`；同名环境变量优先。
- [ ] **步骤 2：运行** `python -m unittest tests.test_store -v`，预期失败。
- [ ] **步骤 3：实现** `paths.py` 和 `store.py`。
- [ ] **步骤 4：运行**，预期通过；再跑全部测试，确认原有的仍然通过。
- [ ] **步骤 5：提交**，说明 `feat: add private SQLite store with migrations and backup`。

### 任务 3：AA 抓取与快照

**文件：** 新建 `opena2a/catalog/__init__.py`（空文件）、`opena2a/catalog/aa.py`、`tests/test_catalog_aa.py`、`tests/fixtures/aa_page1.json`、`tests/fixtures/aa_page2.json`。两个 fixture 都是编造数据：第一页 3 个模型，`pagination.total_pages = 2`；第二页 1 个模型。

**接口：**
- 消费：`open_db`、`aa_*` 三张表。
- 产出：`AA_URL`；`class AAError(Exception)`，带属性 `code`，取值为 `no_key`、`http_<status>`、`network`、`schema`、`budget`、`shrunk`。
- 产出：`fetch_models(api_key: str, *, conn: sqlite3.Connection, opener=urllib.request.urlopen, now=None) -> tuple[int, list[dict]]`，返回 `(ii_version, 原始行)`。
  - 从第 1 页循环到 `total_pages`；每次请求在发出前写一行 `aa_requests`，返回后补上状态码（一次请求只算一行）。
  - 请求前如果最近 24 小时已经有 90 行，抛 `budget`，并且不再调用 `opener`。
  - `api_key` 为空时抛 `no_key`。
- 产出：`normalize(row: dict) -> dict`，各字段来源如下，缺失的填 `None`；缺 `slug` 或 `name` 时抛 `schema`。
  - `ii` ← `evaluations.artificial_analysis_intelligence_index`
  - `cost_per_task` ← `artificial_analysis_intelligence_index_cost.cost_per_task.total_cost`
  - `price_*` ← `pricing.price_1m_input_tokens / output / cache_hit / cache_write`
  - `tok_per_sec` ← `performance.median_output_tokens_per_second`
  - `ttft_s` ← `performance.median_time_to_first_token_seconds`
- 产出：`save_snapshot(conn, ii_version: int, rows: list[dict], fetched_at: str) -> int`。在一个事务里写入；行数少于上一份快照 `model_count` 的一半时抛 `shrunk`。
- 产出：`latest_snapshot(conn) -> tuple[dict, dict[str, dict]] | None`，返回 `({id, fetched_at, ii_version, model_count}, slug → 规范化后的事实)`。

- [ ] **步骤 1：写会失败的测试**：
  - `test_fetch_all_pages`：假 `opener` 依次返回两页，得到 4 行；请求的 URL 以 `?page=1` 和 `?page=2` 结尾；请求头里有 `x-api-key`。
  - `test_http_error_hides_key`：`opener` 抛 `HTTPError(403)`，得到 `code == 'http_403'`，并且 `key not in str(err)`、`key not in repr(err)`。
  - `test_budget_blocks_before_request`：预先插入 90 行 `aa_requests`，抛 `budget`，`opener` 调用次数为 0。
  - `test_missing_pagination_is_schema_error`。
  - `test_normalize_missing_cost_is_none`。
  - `test_shrunk_snapshot_refused`：上一份 100 条，这次 10 条，抛 `shrunk`，`aa_snapshots` 行数不变。
  - `test_latest_snapshot_returns_newest`。
- [ ] **步骤 2：运行** `python -m unittest tests.test_catalog_aa -v`，预期失败。
- [ ] **步骤 3：实现** `aa.py`。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交**，说明 `feat: fetch and snapshot Artificial Analysis model facts`。

### 任务 4：本机模型清单适配器

**文件：** 新建 `opena2a/catalog/inventory.py`、`opena2a/data/static-models.toml`、`tests/test_catalog_inventory.py`、`tests/fixtures/cli/agy_models.txt`、`grok_models.txt`、`cursor_models.txt`、`codex_models_cache.json`。fixture 从真实输出各截几行；codex 的 fixture 只保留 `fetched_at` 和两个模型，其中一个 `visibility: "hide"`，再放一个假的 `identity` 字段用来测试忽略。

**接口：**
- 产出：`CliModel = NamedTuple('CliModel', agent=str, model=str, effort=str | None, cli_model_id=str)`；`EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')`；`class InventoryError(Exception)`，带属性 `code`。
- 产出：各家解析函数如下。

  | 函数 | 输入格式 | 解析规则 |
  |---|---|---|
  | `parse_agy(text)` | 每行 `<id>\t<显示名>`，没有制表符的行跳过 | id 最后一段 `-xxx` 属于 `EFFORTS` 时，它就是 effort，剩下的部分是 model；否则 model 就是整个 id，effort 为 `None` |
  | `parse_grok(text)` | 形如 `^\s*[-*]\s+(\S+)` 的行 | 去掉 `(default)`；每个模型按 `static-models.toml` 里 `[grok] efforts` 展开 |
  | `parse_cursor(text)` | 每行 `<id> - <显示名>`，跳过表头和 `auto` | model 就是 id，effort 为 `None` |
  | `parse_codex_cache(obj)` | `models` 数组 | 只取 `visibility == 'list'` 的；`supported_reasoning_levels` 里每个 effort 生成一行；cli_model_id 取 `slug` |

- 产出：`static_models(agent: str) -> list[CliModel]`，给 `claude` 和 `dsh` 用，模型和 effort 从 `static-models.toml` 读。
- 产出：`run_command(argv: list[str]) -> str`，超时 30 秒，`stdin=DEVNULL`。错误映射为：`FileNotFoundError` → `not_installed`，超时 → `timeout`，非零退出码 → `exit_<n>`。异常信息里不带 stdout。
- 产出：`collect(conn, *, runner=run_command, agents: list[str] | None = None, now=None) -> dict[str, str]`，返回 agent → `'ok'` 或错误码。
  - 每家写一行 `inventory_runs`；成功的连同模型一起写入。
  - 解析出 0 个模型算作 `empty` 错误。
  - 某一家失败不影响其他几家。
- 产出：`latest_inventory(conn) -> dict[str, dict]`，返回 agent → `{models: list[CliModel], observed_at: 最近一次成功的时间, last_error: 更新的失败码或 None, last_error_at}`。

- [ ] **步骤 1：写会失败的测试**：
  - `test_parse_agy_effort_and_orchestrator`：`gemini-4-neon-high` → `('antigravity', 'gemini-4-neon', 'high', 'gemini-4-neon-high')`；`gemini-pro-orchestrator-neon` → model 是整个 id，effort 为 `None`。
  - `test_parse_grok_strips_default_marker`。
  - `test_parse_cursor_skips_header_and_auto`。
  - `test_parse_codex_ignores_hidden_and_identity`：结果里没有隐藏模型，任何字段都不含假 `identity` 的值。
  - `test_collect_isolates_failures`：grok 的 runner 抛 `not_installed`，结果是 `{'grok': 'not_installed', 'antigravity': 'ok', ...}`。
  - `test_empty_output_keeps_previous`：第一次 agy 成功；第二次输出 `"Please log in"`，状态为 `empty`；`latest_inventory` 里 agy 的 models 仍是第一次的，`last_error == 'empty'`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `inventory.py`，写 `static-models.toml`。
  - claude：`opus`、`sonnet`、`haiku`、`fable`，effort 为 `low` 到 `max`。
  - dsh：`deepseek-flash`、`deepseek-v4-pro`。
  - grok 的 effort 先填 `low`、`medium`、`high`、`xhigh`，依据是 dogfood 报告里引用的公开文档；实现者用 `grok --help` 复核，复核不了就在文件的 `note` 字段里写明。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交**，说明 `feat: read each agent CLI's model list into a local inventory`。

### 任务 5：标签、默认值与专长

**文件：** 新建 `opena2a/catalog/labels.py`、`opena2a/data/labels.toml`（内容只有 `schema_version = 1`）、`tests/test_catalog_labels.py`

**标签文件格式**（公有的 `opena2a/data/labels.toml` 和私有的 `config_dir()/labels.toml` 格式相同）：

```toml
schema_version = 1

[[labels]]
id = "L-001"
agent = "antigravity"
model = "gemini-pro-orchestrator"   # 省略 effort = 作用于这个模型的所有 effort
value = "forbidden"
reason = "cache-miss"
evidence = "…"
source = "measured"
set_by = "human"
set_at = 2026-11-19                 # TOML 日期，tomllib 读成 datetime.date
premise = "…"                        # 省略 expires = 不过期

[[defaults]]
agent = "antigravity"
model = "gemini-4-neon"
effort = "high"

[[specialties]]
agent = "antigravity"
model = "gemini-4-carbon"
tags = ["security"]
```

枚举（0010 §12.2，另加 `superseded` 和 `other`）：
- `value`：`forbidden`、`discouraged`、`recommended`
- `reason`：`lazy`、`cache-miss`、`overpriced`、`knee`、`superseded`、`other`
- `source`：`human`、`measured`、`aa`

**接口：**
- 产出：`Label`（冻结的 dataclass，字段同上）；`LabelSet`（`labels: tuple[Label, ...]`、`defaults: frozenset[tuple[str, str, str]]`、`specialties: dict[tuple[str, str], tuple[str, ...]]`）；`class LabelError(Exception)`，带属性 `code`、`path`、`index`。
- 产出：`load_labels(paths: list[Path]) -> LabelSet`。
  - 文件不存在就跳过。
  - 后面文件里 `id` 相同的标签替换前面的，所以私有文件放在后面。
  - 同一个（agent, model）有两个默认 effort 时报 `duplicate_default`。
  - 其他错误码：`toml`、`schema_version`、`value`、`reason`、`source`、`field`。
- 产出：`resolve(ls: LabelSet, agent, model, effort, today: date) -> Resolution`，返回 `Resolution(status, applied, expired, is_default, specialty)`。
  - effort 为 `None` 的标签作用于该模型的所有 effort。
  - `expires < today` 的标签不生效，放进 `expired`。
  - 状态优先级：`forbidden` > `discouraged` > `recommended` > `unlabeled`。
- 产出：`sync_history(conn, ls: LabelSet, now: str) -> int`，返回写入的行数。
  - 以 `id` 为键，payload 是按键排序的 JSON。
  - 与该键最新一行不同就写一行 `set`。
  - 最新一行是 `set`、但现在已经没有这个标签的，写一行 `removed`。

- [ ] **步骤 1：写会失败的测试**：
  - `test_model_level_forbidden_beats_effort_recommended`
  - `test_expired_label_ignored_and_reported`
  - `test_later_file_overrides_by_id`
  - `test_invalid_value_reports_path_and_index`：`err.code == 'value'`，`err.index == 0`，`str(path) in str(err)`。
  - `test_duplicate_default_rejected`
  - `test_history_set_once_then_removed`：同一份标签同步两次，依次写入 1 行和 0 行；删掉标签后再同步，写入 1 行，`change == 'removed'`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `labels.py`。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交**，说明 `feat: load model labels, defaults and specialties with history`。

### 任务 6：分档与目录合成

**文件：** 新建 `opena2a/catalog/tiers.py`、`opena2a/catalog/build.py`、`opena2a/data/rules/tiers.toml`、`tests/test_catalog_build.py`

`rules/tiers.toml`：

```toml
schema_version = 1
scale = "aa_intelligence_index_v5"
tiers = [
  {id = "frontier", min = 60},
  {id = "high", min = 56},
  {id = "medium", min = 47},
  {id = "low"},                 # 没有 min：接住其余
]

[knee]
min_gain = 1.0
min_cost_increase = 0.40

[stale_days]
aa = 7
inventory = 1
```

阈值来自 dogfood 里用智力指数兜底的区间，原来几档的区间互相重叠，这里改成不重叠的下限；Human 已认可（第六节 a 项）。拐点参数用 dogfood 的草案，属于数字规则，按 0010 §11 迭代。

`aa-map.toml` 的格式：`schema_version = 1`，然后每条一个 `[[entries]]`，字段 `agent`、`model`、`effort`（可省略）、`aa_slug`、`pool`。本任务只放测试用的条目，真实映射在任务 7 填。

**接口：**
- 消费：`latest_snapshot`、`latest_inventory`、`LabelSet`、`resolve`、`sync_history`。
- 产出：`TierRules`；`load_tier_rules(path) -> TierRules`；`tier_for(ii: float | None, rules) -> str`，按顺序取第一个满足 `min <= ii` 的档，没有 `min` 的接住其余，`ii` 为 `None` 时返回 `'unknown'`。
- 产出：`knee_flags(rows: list[dict], rules) -> set[tuple[str, str, str | None]]`。
  - 按（agent, model）分组，按 `EFFORTS` 排序，跳过 ii 或 cost 为空的行。
  - 每一行都和前面最近一个**没被标记**的行比较：智力提升小于 `min_gain`，并且成本涨幅不低于 `min_cost_increase`，就标记为拐点。
- 产出：`build_catalog(conn, *, labels: LabelSet, mapping: list[dict], rules: TierRules, today: date, include_unmapped: bool = False) -> Catalog`，返回 `Catalog(rows, warnings, aa_meta, inventory_meta)`。
  - 每一行的键：`agent, model, effort, cli_model_id, pool, aa_slug, tier, ii, cost_per_task, price_in, price_out, tok_per_sec, status, is_default, specialty, flags, labels, facts_as_of`。
  - 映射按（agent, model, effort）精确匹配。没有映射的模型默认不列；`include_unmapped=True` 时列出，档位为 `unmapped`。
  - 被禁用的组合照样列出并算档位，`status` 显示为 `forbidden`。
  - 拐点只放进 `flags = ['knee']`，不改 `status`，由 P3 的规则决定怎么用。
  - 警告字符串的前缀固定：`aa_snapshot_missing`、`aa_snapshot_stale:<天数>`、`inventory_failed:<agent>:<code>`、`inventory_stale:<agent>:<天数>`、`aa_slug_missing:<slug>`、`label_target_unknown:<id>`、`label_expired:<id>`。
  - 每次合成都调用一次 `sync_history`。

- [ ] **步骤 1：写会失败的测试**：
  - `test_tier_boundaries`：60 → frontier，59.9 → high，56 → high，47 → medium，46.9 → low，None → unknown。
  - `test_knee_chain_compares_to_last_kept`：用编造的四行（low 40/$1.0，medium 50/$1.2，high 50.5/$2.0，xhigh 51.0/$3.0）。只有 high 被标记：xhigh 和 medium 比，提升 1.0 不小于 1.0，所以不标记。
  - `test_forbidden_row_listed_with_tier`
  - `test_missing_slug_unknown_with_warning`：`tier == 'unknown'`，warnings 里有 `'aa_slug_missing:x-slug'`。
  - `test_stale_snapshot_warning`：快照比 today 早 10 天，出现 `'aa_snapshot_stale:10'`。
  - `test_failed_agent_keeps_previous_rows_with_warning`
  - `test_label_target_unknown_warning`
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `tiers.py` 和 `build.py`。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交**，说明 `feat: compute tiers and build the model catalog`。

### 任务 7：`opena2a models` 命令、真实映射与首次实跑

**文件：**
- 新建：`opena2a/cli_models.py`、`tests/test_cli_models.py`
- 修改：
  - `opena2a/__main__.py`：`argv` 第一个参数是 `models` 时转给 `cli_models.main(argv[1:])`，其余参数仍走原来的解析。
  - `pyproject.toml`：`packages` 加 `opena2a.catalog`，package-data 加 `data/*.toml` 和 `data/rules/*.toml`。
  - `tests/check_package.py`：检查 wheel 里有这些数据文件。
  - `opena2a/data/aa-map.toml`：填真实映射。
  - 0010 §8.1：最后一条后面加一句"分档用 `opena2a models list` 现算"。

**命令：**

| 命令 | 正常输出 | 出错时 |
|---|---|---|
| `opena2a models refresh-aa` | `saved <n> models (II v<k>) from Artificial Analysis (https://artificialanalysis.ai)` | stderr 输出 `aa_<code>`，退出码 2；没有 key 时提示 `aa_no_key: put AA_API_KEY in ~/.config/opena2a/secrets.env`；不打印调用栈 |
| `opena2a models inventory [--agent A]...` | 每家一行：`<agent>: ok (<n> models)` 或 `<agent>: <code>` | 至少一家成功时退出码 0，否则 2 |
| `opena2a models list [--json] [--agent A] [--tier T] [--all]` | 见下 | 警告写到 stderr，每行以 `warning: ` 开头 |

`list` 的文本表列出 `agent model effort tier II $/task status default flags`，最后一行是 `Intelligence and price data: Artificial Analysis (https://artificialanalysis.ai), snapshot <fetched_at>`。加 `--json` 时输出 `{"rows": [...], "warnings": [...], "aa_snapshot": {...}, "attribution": "Artificial Analysis (https://artificialanalysis.ai)"}`。`--all` 表示把没有映射的模型也列出来。标签从 `[包内 labels.toml, config_dir()/labels.toml]` 两处读。

- [ ] **步骤 1：写会失败的测试**（用临时的 `OPENA2A_DATA_DIR` 和 `OPENA2A_CONFIG_DIR`，用 patch 注入 runner 和 opener）：
  - `test_models_list_does_not_start_server`：`main(['models', 'list', '--json'])` 返回 0，`create_server` 没有被调用。
  - `test_list_json_has_attribution`
  - `test_text_footer_has_attribution`
  - `test_refresh_without_key_exits_2_without_traceback`：stderr 含 `aa_no_key`，不含 `Traceback`。
  - `test_legacy_demo_still_parses`：`main(['--demo', '--no-open'])` 走原来的路径（patch 掉 `serve_forever`）。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `cli_models.py`，修改 `__main__.py`、`pyproject.toml`、`check_package.py`。
- [ ] **步骤 4：运行全部测试和** `python tests/check_package.py`，预期通过。
- [ ] **步骤 5：在本机实跑**：`opena2a models refresh-aa`（用掉当天 100 次里的 4 次），然后 `opena2a models inventory`。
- [ ] **步骤 6：填 `aa-map.toml`**。把 AA 快照里的 `name`（如 `Gemini 4 Neon (High)`）和各家 CLI 的显示名一一对上。注意 AA 里每个模型最高一档的 slug 不带后缀（如 `gemini-4-neon` 指 Xhigh，`gpt-6-2-sol` 指 Max），所以不能靠拼字符串推出 slug。范围是 agy 全部、codex 当代和上一代、claude、grok、cursor 的 Cursor Models 池（Grok 4.7/4.6/4.5、Composer 2.5）、dsh。`pool` 按 0010 §7.2 填：agy 的 `gemini` 或 `claude-gpt`，cursor 的 `cursor-models` 或 `other`，其余填 `default`。对不上的条目不填，在交付报告里列出来。
- [ ] **步骤 7：rootorc 写私有标签** `~/.config/opena2a/labels.toml`（0600），内容是 0010 §12.2 的首批标签：

  | 种类 | agent / model / effort | 标签取值与依据 |
  |---|---|---|
  | 禁用 | codex `gpt-6.2-astra` low、medium（各一条） | reason `lazy`，source `human` |
  | 禁用 | antigravity 三种 Orchestrator 的模型 id，effort 为 `null` | reason `cache-miss`，source `measured`，证据写"agentsview 实测缓存命中极低，见私有 dogfood 报告" |
  | 禁用 | antigravity `gemini-3.8-flash`，effort 为 `null` | reason `overpriced`，source `aa` |
  | 不建议 | antigravity `gemini-4-neon` xhigh | reason `knee`，source `aa` |
  | 不建议 | codex `gpt-6.1-sol` max | reason `superseded`，source `human`，见第六节 c 项 |
  | 默认 | antigravity `gemini-4-neon` high | — |
  | 专长 | antigravity `gemini-4-carbon` | `["security"]` |

- [ ] **步骤 8：验收**：运行 `opena2a models list`，逐条核对：
  - agy Neon high：`default` 为是，档位由数据算出；
  - 三种 Orchestrator、Gemini 3.8 Flash 的全部 effort、Astra low/medium：都是 `forbidden`；
  - Neon xhigh：`discouraged`；
  - cursor Grok 4.7：`low`；
  - 映射过的条目没有 `aa_slug_missing` 警告。

  再和私有区的 dogfood `tiers.json` 逐条对比档位。阈值改了，有差异是正常的，把差异列进交付报告。报告写到私有区 `~/.local/share/opena2a/dogfood/p1-catalog/report.md`，因为里面有 AA 数字。
- [ ] **步骤 9：提交**，说明 `feat: add opena2a models commands and public AA mapping`。提交前预提交钩子必须通过。推送和开 PR 先问 Human。

---

## 六、取舍与 Human 的决定（2026-11-19）

- **a. 档位只看 AA 智力指数，下限不重叠**（超高 ≥60，高 ≥56，中 ≥47，其余为低）：Human 认可。档位是动态的：新模型推出时 Human 告诉 rootorc，rootorc 刷新数据后档位现算；另有被动发现兜底（0010 §8.1）。Coding Agent 指数要解析网页，放到 P9。
- **b. 标签暂不公开**：Human 还没定标签算公有还是私有，先一律放私有区，公有的 `labels.toml` 起步为空。
- **c. `gpt-6.1-sol` max 标为"不建议"，原因 `superseded`**：Human 同意。
- **d. AA 请求自限每天 90 次**：Human 同意。
- **e. Python 基线升到 3.11，人要改的文件用 TOML**：Human 决定（项目还在早期），取代原先"用 JSON、保持 3.10"的提议。
- **执行方式**：Human 认可"一个 suborc 实现、另一家 suborc 审查、rootorc 只派活和验收"。

## 七、自查记录

- **覆盖**：P1 覆盖 0010 的 §7.1（AA 的免费 API 部分）、§8.1（统一尺度、拐点、每家 CLI 一个清单适配器、Cursor Models 池）、§12.0、§12.1 第 1、3、4、5 项、§12.2 全部。§12.1 第 2 项（生成公共快照的代码打不开私有库）等 P3 有公共快照导出时再做，第 6 项（转公开要人确认）由第六节 b 项暂时代替。
- **类型一致**：`CliModel`、`LabelSet`、`Resolution`、`TierRules`、`Catalog` 的名字和字段在任务 4 到 7 中一致。
- **篇幅**：P1 部分只写了接口、测试名和断言，没有写函数体。
