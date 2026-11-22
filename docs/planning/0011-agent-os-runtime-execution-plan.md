# Agent OS 运行层执行计划（0011）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标：** 按 [0010 设计](0010-agent-os-runtime-design.md) 分九期把 AR、AC、AH 并进 OpenA2A。本文先给九期路线，再把每一期展开到可以直接动手的程度：第二至七节是 P1"模型目录"（已于 2026-11-20 合并），第八至十三节是 P2"额度事实"（已于 2026-11-20 合并，`a361824`），第十四至十九节是 P3"推荐"（已于 2026-11-20 合并，`e29376b`），第二十至二十六节是 P4"常驻服务与告警"（已于同日合并，`1bda6d2`；服务还没有启用）。P1 做完后，`opena2a models list` 能用 AA 数据、本机模型清单和标签现算出每个组合的智能档。P2 做完后，`opena2a quota show` 能列出每个账号、每个池的用量、重置时间和消耗预测。P3 做完后，Agent 派活前用 `opena2a recommend` 一次拿到组合、启动命令和理由，并用 `opena2a report` 记录派活、完成和池容量样本。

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
| P5 手册与 a2aops | P-codex-switch、P-grok-switch、P-agy-auth-repair，最后做 P-agy-global-switch（JAR-51：不关会话切换。先做实验，实验可提前）；DSH 持久会话；`events show / resolve / escalate` | Codex 撞限后自动切账号并发"继续"，Human 只看汇总 | JAR-36（手册）、JAR-37、JAR-44、JAR-51 | P4 |
| P6 迁 AH、会话搬迁与 rootorc 交接 | `sessions` / `handoff` 模块；会话搬迁（先 Claude，其他家逐个加）；额度到 90% / 95% 时拉起备份；Registry 改指向备份 | 会话能带着上下文换目录；rootorc 撞限时任务不断 | JAR-31、JAR-38、JAR-49 | P4、P5 |
| P7 自己补的统计 | 速度、DSH、cursor 的 token、会话所属账号 | 速度异常能看到；DSH 和 cursor 的用量也能统计 | JAR-45（剩余部分）、JAR-35（速度） | P6 的 `sessions` |
| P8 实际成本 | 实购价、套餐实际包含的额度、复用 AC 的 M0–M7 | 每个组合"对我实际多贵" | JAR-47、JAR-32（只迁算法部分） | P2、P7 |
| P9 收尾 | MCP；旧仓库归档（0010 §14）；术语表；AA Coding Agent 指数网页解析；可选的 Jev 分类评估；自主阶段 B/C | 一个仓库、一份术语表 | JAR-29、JAR-39、JAR-40、JAR-41、JAR-42 | 前面各期 |

排序依据：Human 定的范围顺序是"先做 suborc 选择和撞限后切换或猛蹬的判断，worker 先用固定规则"，所以 P1 到 P3 先把选择链路打通；P4、P5 解决 dogfood 里最痛的"撞限没人看见"。AC 有一万行代码，本计划不整体搬：P1 只复用它的迁移和备份写法，M0–M7 算法到 P8 再迁，公网 API 和 Docker 发布链路不迁（0010 §2、§14）。

**分工（每期通用）：** rootorc（Claude Pro）只派活、看汇报、和 Human 沟通，不自己写代码。实现交给一个 suborc（按 R-daily-medium，派活时用 `opena2a models list` 在中档和高档组合里选，再看各池额度，哪个池松用哪个；常用的是 Codex `gpt-6.2-sol` high 和 agy `gemini-4-neon-high`），在 Orca worktree 里按任务顺序做 TDD，每个任务提交一次；做完后由另一家的 suborc 只读审查整个分支，实现者修复审查意见；rootorc 核对验收证据后报告 Human。推送和开 PR 要先问 Human。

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

---

## 八、P2 额度事实：全局约束

P2 交付 `opena2a quota`：一条命令看到所有账号、所有池的用量、重置时间和"按当前速度多久用完"（0010 §7.2、§7.3、§8.2，JAR-35 额度部分、JAR-45 agentsview 部分、JAR-48、JAR-50）。第二至七节的 P1 约束继续适用，本期另加以下几条。

- **分支**：从合并 P1 之后的 `feat/agent-os-v1`（`dbb4aba`）在 Orca worktree 里开 `feat/runtime-quota`。0010、0011 由 rootorc 维护，实现者不改。
- **账号配置**：私有文件 `config_dir()/accounts.toml`（0600），由 rootorc 写。仓库里只放 `opena2a/data/accounts.example.toml`，里面只有占位符。
- **只读调用**：只允许下面这几条命令，每条限时 120 秒，stdin 为 DEVNULL。
  - Orca：`<orca> account list --json`。可执行文件先取环境变量 `ORCA_CLI_COMMAND`，没有就用 `orca-ide`。Linux 上绝不用裸 `orca`，那是 GNOME 读屏程序；只有 macOS 和 Windows 才回落到 `orca`。
  - `codex-auth refresh-usage --all`：只在缓存超过 10 分钟时运行，stdout 直接丢弃。
  - `agy-auth usage --all --json`
  - `grok-switch list --json --offline`〔2026-11-20 改，原为不带 `--offline`〕：不带 `--offline` 时，`list` 会联网查额度。遇到令牌过期或 401，它还会静默刷新令牌，并把新令牌写回快照。xAI 的 refresh token 只能用一次，和本机的定时刷新撞上，会导致整个会话被吊销。`--offline` 只读本地文件，`quotas` 为空，只用它的 `activeAccountId`。
  - `agentsview usage daily --json --breakdown --since <YYYY-MM-DD> --no-sync`
  - 绝不运行会改账号状态的子命令：`switch`、`use`、`login`、`rotate`、`refresh`（grok-switch 的）、`refresh-tokens`、`touch`、`add`、`remove`。
- **只读文件**：只读 `$CODEX_HOME`（默认 `~/.codex`）下的 `accounts/current_profile`、`accounts/profiles/<profile>/usage.json`、`sessions/**/*.jsonl`。绝不打开 `auth.json` 和 `meta.json`。
- **私有字段**：来源里的 email、user_id、account_id、providerAccountId、alias、displayName、profile 名、teamId 一律不入库、不打印，也不写进错误信息和警告。入库和输出只用占位符。
  - 警告格式固定为三种：`code`、`code:<placeholder>`、`code=<n>`。
  - 工具里有、配置里没有的账号只计数，不点名。
- **时间**：入库一律是 UTC 的 `YYYY-MM-DDTHH:MM:SSZ`。各来源的单位不同：
  - Orca 的时间戳是毫秒；
  - codex-auth 和 Codex 日志的重置时间戳是秒；
  - agy-auth 和 grok-switch 给 ISO 字符串。
- **用量**：统一存"已用百分比"，是 0–100 的实数。agy-auth 给的是剩余百分比，入库前换算 `used = 100 - remaining_percent`。超出 0–100 的值跳过，并警告 `percent_out_of_range`。
- **池和周期**：
  - 池 id：`default`（单池的 Agent）；agy 的 `gemini`、`claude-gpt`、`argon`；cursor 的 `cursor-models`、`other`。
  - 周期 id：`5h`、`weekly`、`monthly`。数据库列名用 `period`，因为 `window` 是 SQL 关键字。
  - 周期按时长判断，不看字段名：300 分钟是 `5h`，10080 分钟是 `weekly`，40320–44640 分钟是 `monthly`。其他时长跳过，并警告 `window_unknown`。
- **阈值**：新鲜度 10 分钟（0010 §7.3），和预测参数一起放在 `opena2a/data/rules/quota.toml`。
- **测试与报告**：
  - 真实额度数字不进仓库。测试夹具一律手写编造，不从真实输出复制；夹具里的邮箱只用 `example.com`。
  - 实现者不直接运行上面几个工具"看看输出"，只通过测试夹具和 `opena2a quota` 命令去碰它们。
  - 实跑报告写到私有区 `~/.local/share/opena2a/dogfood/p2-quota/report.md`。
- **全部测试**：同 P1，`python -m unittest discover -s tests -v`，加上 `python tests/check_package.py` 和 `python scripts/privacy_scan.py --all`。

## 九、P2 审查重点

以下五类情况，0010 没有写明，但最可能坑到使用者，按可能性排序。每条的测试已经加进负责它的任务。

1. **codex-auth 的 `derived.five_hour_*` 名不副实**：2026-11-20 实测，prolite 账号的周窗口出现在 `derived.five_hour_*` 里，因为这组字段是按位置命名的。必须用 `rate_limit.primary_window` 和 `secondary_window` 的 `limit_window_seconds` 判断周期。由任务 10 负责。
2. **某个来源坏了**：工具没装、超时、返回的不是 JSON、某个账号带 `usage_error`（agy 实测有 `forbidden`）、Orca 某家 `status` 不是 `ok`。这时只把这一个来源或这一个账号记为失败，其他照常；`show` 继续显示上一次的数据并标出过期。由任务 9、10、11 负责。
3. **重置已过**：存着的 `resets_at` 早于现在，旧用量已经不对了。显示 `reset_passed`，预测也不用重置前的样本。由任务 11、12 负责。
4. **账号对不上**：
   - 工具里有、配置里没有的账号：不显示，只计数警告；
   - 配置里有、工具里没有的账号：显示 `no_data`；
   - Orca 的激活账号认不出：不入库，警告 `orca_<agent>_unattributed`。

   由任务 8、9、10、11 负责。
5. **样本太少或用量下降**：只有一个样本、样本跨度不到 15 分钟、用量变小（重置了，或者别的来源有出入）。这时预测给 `insufficient`，不能算出负速度，也不能除以零。由任务 12 负责。

## 十、P2 文件结构

| 文件 | 职责 |
|---|---|
| `opena2a/timeutil.py` | `utc_now`、`format_utc`（从 `catalog/aa.py` 移来，aa 改为导入）、`from_epoch`、`parse_iso` |
| `opena2a/runner.py` | `run_command` 和 `CommandError`（从 `catalog/inventory.py` 移来，inventory 改为包一层）；加上 `timeout` 参数 |
| `opena2a/quota/accounts.py` | 读取并校验私有的 `accounts.toml` |
| `opena2a/quota/model.py` | `Observation`、`ResetCredits`、`ParseResult`、`QuotaSourceError`，池和周期的换算 |
| `opena2a/quota/orca.py` | 解析 Orca 的 `rateLimits` |
| `opena2a/quota/switch_tools.py` | 解析 codex-auth 缓存、agy-auth、grok-switch |
| `opena2a/quota/codex_log.py` | 从 Codex 会话日志取最近一次 `rate_limits` |
| `opena2a/quota/collect.py` | 按顺序调用各来源、入库、取最新值、判断过期 |
| `opena2a/quota/forecast.py` | 消耗预测 |
| `opena2a/quota/cache_stats.py` | 读 agentsview 日汇总，算缓存命中率 |
| `opena2a/cli_quota.py` | `opena2a quota refresh / show / cache` |
| `opena2a/data/accounts.example.toml` | 公有示例，只有占位符 |
| `opena2a/data/rules/quota.toml` | 公有：新鲜度和预测参数 |
| `opena2a/store.py` | 加迁移 2 |

## 十一、P2 任务

### 任务 8：公共小工具、账号配置与迁移 2

**文件：**
- 新建：`opena2a/timeutil.py`、`opena2a/runner.py`、`opena2a/quota/__init__.py`、`opena2a/quota/accounts.py`、`opena2a/data/accounts.example.toml`、`tests/test_quota_accounts.py`
- 修改：
  - `opena2a/catalog/aa.py`：改为从 `timeutil` 导入时间函数，并保留原名可导入。
  - `opena2a/catalog/inventory.py`：`run_command` 改为调用 `runner.run_command(argv, timeout=30)`，把 `CommandError` 转成 `InventoryError`，错误码不变。
  - `opena2a/store.py`：`MIGRATIONS` 加第 2 组。
  - `tests/test_store.py`：加迁移测试。

**接口：**
- 产出：
  - `timeutil.utc_now(now=None) -> datetime`、`timeutil.format_utc(now=None) -> str`：与 P1 行为相同。
  - `timeutil.from_epoch(value: int | float, *, millis: bool) -> str`：返回 UTC 的 Z 字符串。
  - `timeutil.parse_iso(value: str) -> str`：任意带时区或 `Z` 的 ISO 字符串转成 UTC 的 Z 字符串；没有时区时按 UTC 处理；格式不对时抛 `ValueError`。
  - `runner.CommandError(code)`；`runner.run_command(argv: list[str], *, timeout: int = 30) -> str`。错误码沿用 P1：`not_installed`、`timeout`、`os_error`、`exit_<n>`。
  - `accounts.Account`，冻结的 dataclass，字段为 `id: str`、`agent: str`、`plan: str | None`、`source_key: str | None`、`expires: date | None`、`tracked: bool`。
  - `accounts.SOURCE_KEYS = {'codex': 'codex_profile', 'antigravity': 'agy_account', 'grok': 'grok_account'}`。
  - `accounts.AccountError(code, path, index)`：形式同 P1 的 `LabelError`。
  - `accounts.load_accounts(path: Path | None = None) -> list[Account]`：默认路径是 `config_dir()/accounts.toml`，文件不存在时抛 `AccountError('missing')`。
  - 迁移 2：

    ```sql
    CREATE TABLE quota_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
      started_at TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT, observation_count INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE quota_observations (run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
      account TEXT NOT NULL, agent TEXT NOT NULL, pool TEXT NOT NULL,
      period TEXT NOT NULL CHECK (period IN ('5h','weekly','monthly')),
      used_percent REAL NOT NULL, resets_at TEXT, observed_at TEXT NOT NULL);
    CREATE INDEX quota_obs_key ON quota_observations(account, pool, period, observed_at);
    CREATE TABLE reset_credits (run_id INTEGER NOT NULL REFERENCES quota_runs(id) ON DELETE CASCADE,
      account TEXT NOT NULL, observed_at TEXT NOT NULL, available INTEGER NOT NULL, expiries TEXT NOT NULL);
    CREATE TABLE cache_stats (date TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL,
      cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, collected_at TEXT NOT NULL,
      PRIMARY KEY (date, model));
    ```

    `quota_observations.source` 不单独存，取所属 `quota_runs.source`。`expiries` 存 JSON 数组，内容是按时间升序的 UTC 字符串。

`accounts.toml` 的格式（示例文件照此写，值全用占位符）：

```toml
[[account]]
id = "<codex-plus>"
agent = "codex"
plan = "plus"
codex_profile = "<profile directory under ~/.codex/accounts/profiles>"

[[account]]
id = "<agy-ultra>"
agent = "antigravity"
plan = "ultra"
agy_account = "<agy-auth alias or id>"

[[account]]
id = "<grok-main>"
agent = "grok"
grok_account = "<grok-switch account id>"
expires = 2026-12-20

[[account]]
id = "<dsh>"
agent = "dsh"
tracked = false
```

校验规则（错误码括在括号里）：
- `id` 必须匹配 `^<[a-z0-9][a-z0-9-]*>$`（`id`），且不能重复（`duplicate`）；
- `agent` 必须在 P1 的 `inventory.AGENTS` 里（`agent`）；
- 来源键只能是本 Agent 在 `SOURCE_KEYS` 里对应的那一个（`source_key`）；
- `expires` 必须是 TOML 日期（`expires`）；
- 未知字段报错（`unknown_key`）；
- claude 和 cursor 没有切换工具，只能靠 Orca 归属，所以各自最多配一个 `tracked` 账号（`single_account`）；
- `tracked` 默认为 `true`。

- [ ] **步骤 1：写会失败的测试**：
  - `test_example_file_loads`：包内示例文件能读，`id` 全是占位符；
  - `test_rejects_bad_placeholder`：`id = "realname"` 报 `id`；
  - `test_rejects_duplicate_id`；
  - `test_rejects_foreign_source_key`：codex 账号写了 `agy_account`，报 `source_key`；
  - `test_rejects_second_claude_account`：报 `single_account`；
  - `test_missing_file`：报 `missing`；
  - `test_parse_iso_and_epoch`：`from_epoch(1763600000000, millis=True) == from_epoch(1763600000, millis=False)`；`parse_iso('2026-11-20T10:37:00+08:00') == '2026-11-20T02:37:00Z'`；
  - `test_migration_2_creates_tables`：新库的 `user_version` 是 2，有四张新表；
  - `test_v1_db_upgrades_and_keeps_data`：先只跑迁移 1、插一条 `aa_snapshots`，再 `open_db`，`user_version` 变成 2，那条数据还在。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现**上面的接口，把两个小工具移过去，并在 P1 的两个调用处改成导入。
- [ ] **步骤 4：运行全部测试**，预期全部通过，P1 的 121 个测试一个不少。
- [ ] **步骤 5：提交** `feat: add account config, shared time and command helpers, and quota tables`。

### 任务 9：Orca `rateLimits` 解析

**文件：**
- 新建：`opena2a/quota/model.py`、`opena2a/quota/orca.py`、`tests/fixtures/quota/orca-account-list.json`（编造）、`tests/test_quota_orca.py`

**接口：**
- 使用：任务 8 的 `Account`、`from_epoch`。
- 产出（`model.py`）：
  - `PERIODS = ('5h', 'weekly', 'monthly')`；`POOLS = ('default', 'gemini', 'claude-gpt', 'argon', 'cursor-models', 'other')`。
  - `period_for_minutes(minutes: float) -> str | None`。
  - `AGY_GROUP_POOLS = {'Gemini Models': 'gemini', 'Claude and GPT models': 'claude-gpt', 'Gemini 4 Argon': 'argon'}`；`CURSOR_BUCKET_POOLS = {'Cursor Models': 'cursor-models', 'Other Models': 'other'}`。
  - `Observation`，冻结的 dataclass：`account`、`agent`、`pool`、`period`、`used_percent: float`、`resets_at: str | None`、`observed_at: str`。
  - `ResetCredits`，冻结的 dataclass：`account`、`observed_at`、`available: int`、`expiries: tuple[str, ...]`。
  - `ParseResult` dataclass：`observations: list[Observation]`、`credits: list[ResetCredits]`、`warnings: list[str]`、`active: dict[str, str]`（agent 到占位符）。
  - `QuotaSourceError(code)`。
- 产出（`orca.py`）：`parse_orca(payload: dict, accounts: list[Account], active: dict[str, str]) -> ParseResult`。

解析规则：
- `payload` 是 `account list --json` 的完整输出。`ok` 不为真或缺 `result.rateLimits` 时抛 `QuotaSourceError('schema')`。只看 `claude`、`codex`、`antigravity`、`grok`、`cursor` 五个键，其他键忽略。绝不读 `systemDefault` 这类带身份的块。
- **归属**：某 Agent 只配了一个 `tracked` 账号，就归给它；否则用传入的 `active[agent]`；都没有时警告 `orca_<agent>_unattributed`，这一家不入库。
- **状态**：某家 `status` 不是 `ok`，警告 `orca_<agent>_unavailable`，这一家不入库。
- **各家的取法**：
  - claude：`session` 记为 `5h`，`weekly` 记为 `weekly`，池是 `default`。`fableWeekly` 和 `extraUsage` 本期忽略。
  - codex：`session`、`weekly`、`monthly` 中不为 null 的都记下，池是 `default`，周期按 `windowMinutes` 判断。`rateLimitResetCredits` 转成一条 `ResetCredits`：`available` 取 `availableCount`，`expiries` 取 `status == 'available'` 的 `expiresAt`，按时间升序。
  - antigravity：只用 `buckets`，不用顶层的 `session` 和 `weekly`，因为顶层是最紧那个桶的重复。池按 `group` 查 `AGY_GROUP_POOLS`，查不到警告 `orca_unknown_bucket`。
  - grok：`weekly`，池是 `default`。
  - cursor：只用 `buckets`，池按 `name` 查 `CURSOR_BUCKET_POOLS`；没有 `buckets` 时警告 `orca_cursor_no_buckets`。
- **时间**：`observed_at` 取 `from_epoch(updatedAt, millis=True)`，`resets_at` 同样换算，为 null 时存 None。

- [ ] **步骤 1：写会失败的测试**（夹具全是编造的，`systemDefault.email` 是 `someone@example.com`）：
  - `test_claude_two_windows`：两条观测，周期是 `5h` 和 `weekly`，`resets_at` 等于夹具换算出的 Z 字符串；
  - `test_agy_buckets_to_pools`：五条观测，池是 `gemini`、`claude-gpt`、`argon`，顶层的 `session` 和 `weekly` 没有重复入库；
  - `test_cursor_monthly_two_pools`；
  - `test_codex_reset_credits`：`available` 为 3，`expiries` 升序，不含已用的那张；
  - `test_unavailable_provider_warns`：把 grok 的 `status` 改成 `error`，得到 `orca_grok_unavailable`，没有 grok 的观测；
  - `test_unattributed_with_two_accounts`：配两个 codex 账号、`active` 为空，得到 `orca_codex_unattributed`；
  - `test_unknown_window_skipped`：`windowMinutes` 为 1440 时得到 `window_unknown`；
  - `test_never_emits_private_fields`：`json.dumps(dataclasses.asdict(result))` 里没有夹具的邮箱和 `providerAccountId`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `model.py` 和 `orca.py`。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交** `feat: parse Orca rate limits into quota observations`。

### 任务 10：切换工具与 Codex 日志解析

**文件：**
- 新建：`opena2a/quota/switch_tools.py`、`opena2a/quota/codex_log.py`、`tests/fixtures/quota/`（codex-auth 的 `usage.json`、agy-auth 输出、grok-switch 输出、两份 Codex 日志，全部编造）、`tests/test_quota_switch_tools.py`、`tests/test_quota_codex_log.py`

**接口：**
- 使用：任务 9 的 `model.py`；任务 8 的 `Account`、`parse_iso`、`from_epoch`。
- 产出：
  - `switch_tools.read_codex_auth(codex_home: Path) -> tuple[dict[str, dict], str | None, list[str]]`：返回 profile 名到 `usage.json` 内容的映射、`current_profile` 和警告。只经过模块内的 `_read_json(path: Path)` 读 JSON，只读 `profiles/*/usage.json`。坏文件警告 `codex_auth_bad_cache`。
  - `switch_tools.parse_codex_auth(usages: dict[str, dict], current_profile: str | None, accounts: list[Account]) -> ParseResult`。
  - `switch_tools.parse_agy_auth(payload: dict, accounts: list[Account]) -> ParseResult`。
  - `switch_tools.parse_grok_switch(payload: dict, accounts: list[Account], now: str) -> ParseResult`。
  - `codex_log.latest_codex_log_limits(sessions_dir: Path, now: str, *, max_age_hours: int = 24) -> CodexLogLimits | None`。`CodexLogLimits` 是 dataclass，字段为 `observed_at: str`、`plan_type: str | None`、`windows: list[tuple[str, float, str | None]]`（周期、已用、重置时间）。

解析规则：
- **codex-auth**：
  - 对每个配了 `codex_profile` 的账号，取 `rate_limit.primary_window` 和 `secondary_window`，周期按 `limit_window_seconds / 60` 判断；`used_percent` 照用；`reset_at` 是秒。窗口为 null 就跳过。
  - **不读** `derived`、`backend_derived`、`email`、`account_id`、`user_id`。
  - 缺 `rate_limit` 时警告 `codex_auth_no_rate_limit:<placeholder>`，这个账号不入库。
  - `observed_at` 取 `parse_iso(fetchedAt)`。
  - `rate_limit_reset_credits.available_count` 存在时，生成 `ResetCredits`，`expiries` 为空元组。
  - `current_profile` 对上某个账号时，记 `active['codex']`。
  - 没配的 profile 合成一条警告 `codex_auth_unconfigured=<n>`。
- **agy-auth**：
  - `schema_version` 不是 1 时抛 `QuotaSourceError('schema_version')`。
  - 账号按 `alias` 或 `id` 等于 `agy_account` 来匹配。
  - 带 `usage_error` 的账号警告 `agy_usage_error:<placeholder>`，其他账号照常。
  - 组名查 `AGY_GROUP_POOLS`，查不到警告 `agy_unknown_group`。
  - 桶的 `window` 为 `5h` 记 `5h`，为 `weekly` 记 `weekly`，其他警告 `window_unknown`。
  - 已用 = `100 - remaining_percent`；缺 `remaining_percent` 时用 `remaining_fraction * 100`。
  - `resets_at` 取 `parse_iso(reset_time)`，`observed_at` 取 `parse_iso(updated_at)`。
  - `active: true` 的账号记 `active['antigravity']`。
  - 没配的账号警告 `agy_unconfigured=<n>`。
- **grok-switch**：
  - `quotas` 的键是账号 id，对应 `grok_account`。
  - `periodType == 'USAGE_PERIOD_TYPE_WEEKLY'` 记为 `weekly`，其他警告 `window_unknown`。
  - 已用取 `usedPercent`，`resets_at` 取 `parse_iso(resetAt)`。它没有观测时间，`observed_at` 用传入的 `now`。
  - `activeAccountId` 对上某个账号时，记 `active['grok']`。
  - 采集时只跑 `--offline`，所以 `quotas` 总是空的。当前 Grok 账号的额度走 Orca，非激活的 Grok 账号本期没有额度，每个这样的账号警告一条 `grok_inactive_untracked:<placeholder>`（2026-11-20 由 `=<n>` 改为点名账号，好让每个 `no_data` 行都有一条点名它的警告）。解析器仍按完整格式实现并用编造样例测试，以后 GrokSwitch 有了不刷新令牌的只读查额度方式，可以直接接上。
- **Codex 日志**：
  - 只看修改时间在 `max_age_hours` 内的 `sessions/**/*.jsonl`，按修改时间从新到旧。
  - 每个文件逐行读，记住最后一条满足条件的行：`type == 'event_msg'`、`payload.type == 'token_count'`、`payload.rate_limits` 是 dict。读到第一个有这种行的文件就停。
  - `primary` 和 `secondary` 各取 `used_percent`、`window_minutes`、`resets_at`（秒）；`plan_type` 取 `rate_limits.plan_type`；`observed_at` 取这一行的 `timestamp`。
  - 解析不了的行跳过。除这几个字段外，日志里的任何内容都不保存、不打印。

- [ ] **步骤 1：写会失败的测试**：
  - `test_codex_auth_uses_window_seconds_not_derived_names`：夹具里 `derived.five_hour_used_percent = 80`，而 `primary_window.limit_window_seconds = 604800`、`used_percent = 80`。结果是一条 `weekly` 观测，没有 `5h`；
  - `test_codex_auth_null_secondary_skipped`；
  - `test_codex_auth_reset_credit_count`；
  - `test_codex_auth_reads_only_usage_json`：临时 codex home 里放 `auth.json`、`meta.json`、`usage.json`。patch `_read_json` 记录路径，断言每个路径都以 `usage.json` 结尾；
  - `test_codex_auth_current_profile_sets_active`；
  - `test_agy_remaining_converted_to_used`：`remaining_percent = 40` 得到 `used_percent == 60.0`；
  - `test_agy_usage_error_isolated`：一个账号出错，得到 `agy_usage_error:<agy-pro>`，另一个账号的观测还在；
  - `test_agy_unconfigured_counted_not_named`：得到 `agy_unconfigured=1`，夹具里的 alias 不出现在任何警告里；
  - `test_grok_weekly_and_active`；
  - `test_codex_log_latest_line_wins`；
  - `test_codex_log_ignores_old_files`：用 `os.utime` 把文件改到 25 小时前，结果是 None；
  - `test_codex_log_bad_lines_skipped`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现**两个模块。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交** `feat: parse codex-auth, agy-auth, grok-switch and Codex log quota data`。

### 任务 11：采集、入库与取最新值

**文件：**
- 新建：`opena2a/quota/collect.py`、`tests/test_quota_collect.py`

**接口：**
- 使用：任务 8 到 10 的全部产出；`runner.run_command`。
- 产出：
  - `SOURCES = ('agy-auth', 'grok-switch', 'codex-auth', 'orca', 'codex-log')`：这也是执行顺序。先跑切换工具，是为了先知道各家的激活账号，再交给 Orca 归属。
  - `SOURCE_PRIORITY = {'orca': 0, 'codex-log': 1, 'codex-auth': 2, 'agy-auth': 2, 'grok-switch': 2}`。
  - `orca_command() -> list[str] | None`：规则见第八节；找不到时返回 None，来源状态记为 `orca_cli_missing`。
  - `CollectResult` dataclass：`statuses: dict[str, str]`（`ok` 或错误码）、`counts: dict[str, int]`、`warnings: list[str]`。
  - `collect_quota(conn, *, accounts: list[Account], runner=run_command, now: str | None = None, sources: list[str] | None = None, codex_home: Path | None = None, max_age_minutes: int = 10) -> CollectResult`。`runner` 的签名是 `runner(argv, timeout) -> str`。`codex_home` 为 None 时先取环境变量 `CODEX_HOME`，再没有就是 `~/.codex`；Codex 日志在它下面的 `sessions/`。测试一律传临时目录。
  - `QuotaRow`，冻结的 dataclass：`account`、`agent`、`pool: str | None`、`period: str | None`、`used_percent: float | None`、`resets_at: str | None`、`observed_at: str | None`、`source: str | None`、`age_minutes: float | None`、`flags: tuple[str, ...]`、`status: str`（取 `ok`、`no_data`、`untracked`）。
  - `latest_quota(conn, accounts: list[Account], now: str | None = None, max_age_minutes: int = 10) -> list[QuotaRow]`。
  - `latest_credits(conn) -> list[ResetCredits]`：每个账号取最新一条。
  - `needs_refresh(conn, accounts: list[Account], now: str | None = None, max_age_minutes: int = 10) -> bool`。

规则：
- **采集**：
  - 每个来源各写一条 `quota_runs`，它的观测和重置卡在同一个事务里写入。
  - 一个来源出错（`CommandError`、`QuotaSourceError`、JSON 解析失败）时，`ok=0`，`error` 记错误码，其他来源照跑。
  - codex-auth：配置里各 profile 的 `fetchedAt` 最新的也超过 `max_age_minutes` 时，先跑一次 `codex-auth refresh-usage --all`。刷新失败只加警告 `codex_auth_refresh_<code>`，照样读缓存。
  - codex-log：`active['codex']` 对应的账号配了 `plan`，且和日志的 `plan_type` 不同，就不入库，警告 `codex_log_plan_mismatch`，因为日志可能是切换前那个账号的。没有激活账号时警告 `codex_log_unattributed`。
- **取最新**：
  - 每个 `(account, pool, period)` 取 `observed_at` 最新的一条；时间相同时按 `SOURCE_PRIORITY` 取优先的来源。
  - `flags`：超过 `max_age_minutes` 加 `stale`；`resets_at` 早于现在加 `reset_passed`。
  - 只输出配置里的账号。没有任何观测的 `tracked` 账号输出一行 `no_data`；`tracked = false` 的账号输出一行 `untracked`。
- **要不要重查**：`needs_refresh` 在任一 `tracked` 账号没有观测、或者它最新的观测超过 `max_age_minutes` 时返回真。

- [ ] **步骤 1：写会失败的测试**（runner 用假的，按 argv 返回夹具或抛 `CommandError`）：
  - `test_one_source_failure_does_not_stop_others`：agy-auth 抛 `CommandError('timeout')`，其他来源照常；`statuses['agy-auth'] == 'timeout'`，`quota_runs` 里有它 `ok=0` 的一行；
  - `test_active_from_switch_tools_feeds_orca`：配两个 codex 账号，`current_profile` 指向其中一个，Orca 的 codex 观测归给它；
  - `test_latest_prefers_newest_then_source_priority`；
  - `test_stale_and_reset_passed_flags`；
  - `test_untracked_and_no_data_rows`；
  - `test_orca_command_never_bare_orca_on_linux`：patch `sys.platform` 为 `linux`，环境里没有 `ORCA_CLI_COMMAND`，`shutil.which` 只认得 `orca`，结果是 None；
  - `test_codex_refresh_only_when_cache_old`：缓存 5 分钟前的不调用 `refresh-usage`，20 分钟前的调用一次；
  - `test_codex_log_plan_mismatch_skipped`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `collect.py`。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交** `feat: collect, store and select the latest quota per account and pool`。

### 任务 12：消耗预测（JAR-48）

**文件：**
- 新建：`opena2a/quota/forecast.py`、`opena2a/data/rules/quota.toml`、`tests/test_quota_forecast.py`

**接口：**
- 产出：
  - `QuotaRules` dataclass：`max_age_minutes: int`、`lookback_hours: float`、`min_span_minutes: float`、`reset_drop_points: float`。
  - `load_quota_rules(path: Path | None = None) -> QuotaRules`：默认读包内的 `rules/quota.toml`。
  - `Forecast` dataclass：`status: str`、`rate_per_hour: float | None`、`exhausts_at: str | None`、`unused_at_reset: float | None`、`basis_minutes: float | None`、`sample_count: int`。
  - `load_samples(conn, account: str, pool: str, period: str, since: str) -> list[tuple[str, float]]`：按时间升序；同一个 `observed_at` 只留一条。
  - `forecast(samples: list[tuple[str, float]], resets_at: str | None, now: str, rules: QuotaRules) -> Forecast`。

`quota.toml` 的初值：

```toml
max_age_minutes = 10

[forecast]
lookback_hours = 3
min_span_minutes = 15
reset_drop_points = 1.0
```

算法（按顺序判断，先命中的先返回）：
1. 最后一个样本的已用 ≥ 100：`exhausted`。
2. `resets_at` 不为空且不晚于 `now`：`reset_passed`。
3. 找到最后一处"比前一个样本少了超过 `reset_drop_points`"的位置，只保留它之后的样本，再去掉早于 `now - lookback_hours` 的样本。剩下不到 2 个，或者首尾跨度不到 `min_span_minutes`：`insufficient`。
4. 速度 = (末样本已用 − 首样本已用) ÷ 跨度小时数。速度 ≤ 0：`idle`。
5. 用完时间 `exhausts_at` = 末样本时间 + (100 − 末样本已用) ÷ 速度。
6. 没有 `resets_at`：`exhausts`。`exhausts_at` 早于 `resets_at`：`exhausts_before_reset`。否则是 `lasts_to_reset`，并算出 `unused_at_reset` = max(0, 100 − (末样本已用 + 速度 × 末样本到重置的小时数))。

- [ ] **步骤 1：写会失败的测试**：
  - `test_exhausts_before_reset`：样本是 10:00 的 40 和 11:00 的 52，`now` 为 11:00，重置在 18:00。结果：速度 12.0，`exhausts_at` 为当天 15:00:00Z，状态 `exhausts_before_reset`；
  - `test_lasts_to_reset_unused`：样本是 10:00 的 40 和 11:00 的 46，`now` 为 11:00，重置在 16:00。结果：`lasts_to_reset`，`unused_at_reset == 24.0`；
  - `test_cuts_at_reset_drop`：样本依次为 90、95、3、6，只用 3 和 6 两个；
  - `test_insufficient_single_sample`；
  - `test_insufficient_short_span`：跨度 10 分钟；
  - `test_idle_flat`；
  - `test_exhausted_at_100`；
  - `test_ignores_samples_older_than_lookback`；
  - `test_reset_passed`；
  - `test_load_samples_dedups_same_time`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现**，并在 `pyproject.toml` 确认 `data/rules/*.toml` 已在 package-data 里。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交** `feat: forecast when each quota pool runs out`。

### 任务 13：agentsview 缓存命中（JAR-45 的 agentsview 部分）

**文件：**
- 新建：`opena2a/quota/cache_stats.py`、`tests/fixtures/quota/agentsview-daily.json`（编造）、`tests/test_quota_cache_stats.py`

**接口：**
- 产出：
  - `CacheRow`，冻结的 dataclass：`date`、`model`、`input_tokens`、`cache_read_tokens`、`cache_write_tokens`。
  - `parse_daily(payload: dict) -> list[CacheRow]`：从 `daily[].modelBreakdowns[]` 取 `modelName`、`inputTokens`、`cacheReadTokens`、`cacheCreationTokens`，忽略 `projects`、`projectBreakdowns`、`machineBreakdowns` 和 `machine_labels`，因为里面有项目名和机器名。
  - `hit_rate(input_tokens: int, cache_read_tokens: int, cache_write_tokens: int) -> float | None`：等于 cache_read ÷ (input + cache_read + cache_write)；分母为 0 时返回 None。这和 0010 §7.4 的"缓存读取 ÷ 全部输入"一致。
  - `collect_cache_stats(conn, *, runner=run_command, days: int = 7, now: str | None = None) -> list[CacheRow]`：`--since` 取本地日期往前 `days - 1` 天；同一天同一个模型的数据覆盖写入。
  - `summarize(rows: list[CacheRow]) -> list[dict]`：按模型汇总这几天的数据，字段为 `model`、`input_tokens`、`cache_read_tokens`、`cache_write_tokens`、`hit_rate`，按全部输入从多到少排序。

- [ ] **步骤 1：写会失败的测试**：
  - `test_hit_rate_formula`：`hit_rate(10, 85, 5) == 0.85`；
  - `test_zero_denominator_none`；
  - `test_parse_ignores_projects_and_machines`：夹具的项目名 `secret-project` 不出现在结果的 `repr` 里；
  - `test_upsert_same_day_replaces`；
  - `test_summarize_sorted_by_input`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现**。
- [ ] **步骤 4：运行**，预期通过。
- [ ] **步骤 5：提交** `feat: read agentsview daily usage for cache hit rates`。

### 任务 14：`opena2a quota` 命令与首次实跑

**文件：**
- 新建：`opena2a/cli_quota.py`、`tests/test_cli_quota.py`
- 修改：
  - `opena2a/__main__.py`：第一个参数是 `quota` 时转给 `cli_quota.main(argv[1:])`。
  - `pyproject.toml`：`packages` 加 `opena2a.quota`。
  - `tests/check_package.py`：检查 wheel 里有 `data/accounts.example.toml` 和 `data/rules/quota.toml`。

**命令：**

| 命令 | 正常输出 | 出错时 |
|---|---|---|
| `opena2a quota refresh [--source S]...` | 每个来源一行：`<source>: ok (<n> observations)` 或 `<source>: <code>` | 警告写到 stderr，每行以 `warning: ` 开头；至少一个来源成功时退出码 0，否则 2 |
| `opena2a quota show [--json] [--agent A]... [--cached]` | 见下 | 没有 `accounts.toml` 时，stderr 提示 `accounts_missing: copy opena2a/data/accounts.example.toml to ~/.config/opena2a/accounts.toml and fill it`，退出码 2 |
| `opena2a quota cache [--days N] [--json]` | 表头 `model input cache_read cache_write hit`，最后一行 `source: agentsview usage daily` | agentsview 失败时 stderr 输出 `agentsview_<code>`，退出码 2 |

`show` 的行为：
- **自动重查**：不带 `--cached` 且 `needs_refresh` 为真时，先在 stderr 打印 `refreshing quota (older than 10 minutes)`，再采集一次。
- **文本表**：
  - 列为 `account agent pool period used reset observed source forecast flags`。
  - `used` 写成 `45%` 这样的整数百分比。`reset` 和 `observed` 用本地时间 `MM-DD HH:MM`。
  - `forecast` 的写法：
    - `exhausts_before_reset` 写 `out ~MM-DD HH:MM (before reset)`；
    - `exhausts` 写 `out ~MM-DD HH:MM`；
    - `lasts_to_reset` 写 `~24% unused at reset`；
    - `idle` 写 `idle`；
    - `exhausted` 写 `exhausted`；
    - `reset_passed` 写 `reset passed`；
    - `insufficient` 写 `-`。
- **表后两类行**：
  - 重置卡：`reset credits <codex-plus>: 3 available, next expires MM-DD HH:MM`；
  - 30 天内到期的订阅：`note: <grok-main> subscription ends 2026-12-20`。
- **JSON**：`{"rows": [...], "reset_credits": [...], "sources": {...}, "warnings": [...], "notes": [...]}`。
  - `rows` 的每一行是 `QuotaRow` 的字段加上 `forecast` 对象；
  - `sources` 是每个来源最近一次 `quota_runs` 的 `at`、`ok`、`error`；
  - 时间一律用 UTC 的 Z 字符串。

- [ ] **步骤 1：写会失败的测试**（临时 `OPENA2A_DATA_DIR` 和 `OPENA2A_CONFIG_DIR`，用 patch 注入 runner）：
  - `test_quota_does_not_start_server`；
  - `test_show_cached_runs_no_commands`；
  - `test_show_refreshes_when_stale`；
  - `test_missing_accounts_exits_2`；
  - `test_show_json_only_placeholders`：`accounts.toml` 的 `codex_profile` 写成 `realname-profile`，夹具里的 alias 写成 `realalias`，这两个字符串都不出现在 stdout 和 stderr 里；
  - `test_refresh_exit_codes`；
  - `test_cache_table_footer`。
- [ ] **步骤 2：运行**，预期失败。
- [ ] **步骤 3：实现** `cli_quota.py`，修改 `__main__.py`、`pyproject.toml`、`check_package.py`。
- [ ] **步骤 4：运行全部测试**，再跑 `python tests/check_package.py` 和 `python scripts/privacy_scan.py --all`，预期都通过。
- [ ] **步骤 5：在本机实跑**（`accounts.toml` 已由 rootorc 写好，实现者不读它的内容）：依次运行 `opena2a quota refresh`、`opena2a quota show`、`opena2a quota show --json`、`opena2a quota cache`，输出存到私有区 `~/.local/share/opena2a/dogfood/p2-quota/`（目录 0700）。
- [ ] **步骤 6：验收**：
  - 每个 `tracked` 账号要么有数据，要么能说明它为什么是 `no_data`〔2026-11-20 改，原来只认 `sources` 里的错误码〕：
    - 整个来源失败时，看 `sources` 里该来源的 `error`；
    - 来源成功、只有个别账号失败时，`sources` 仍记 `ok`，看 `warnings` 里点名该账号的那一条（`code:<placeholder>`，例如 `agy_usage_error:<placeholder>`）。部分失败不写进 `sources.error`。
  - agy Ultra 账号有 `gemini` 和 `claude-gpt` 两个池，各有 `5h` 和 `weekly`；
  - Codex 激活账号的周用量与 Orca 一致，误差在 1 个百分点以内；
  - 隔 15 分钟以上再跑一次 `refresh`，`show` 的 `forecast` 列出现 `insufficient` 以外的结果；
  - `grep -c -F -f ~/.config/opena2a/private-markers.txt <输出文件>` 对每个输出文件都返回 0。这条命令只打印计数，不打印命中的内容。

  结论写进 `report.md`（私有区），同时列出所有警告和处理建议。

### 任务 15：审查后的修复（2026-11-20，rootorc 决定）

起因：只读审查（agy Opus 5.5 high，报告在私有区 `p2-quota/review.md`）认为当时不能合并。编号沿用审查报告。本任务的规则覆盖任务 11、12 里与之冲突的原文。

**文件：** `opena2a/quota/collect.py`、`opena2a/quota/forecast.py`、`opena2a/quota/orca.py`、`opena2a/quota/accounts.py`、`opena2a/cli_quota.py`、`opena2a/runner.py`、`opena2a/store.py`、`opena2a/data/rules/quota.toml`，以及对应的测试。

**要不要重查（I-1，取代任务 11 的原规则）**
- 接口改为 `needs_refresh(conn, now: str | None = None, max_age_minutes: int = 10) -> bool`，去掉 `accounts` 参数。
- 在 `SOURCES` 里逐个来源检查：只要有一个来源在 `quota_runs` 里没有任何记录，或者它最近一条的 `started_at` 早于 `now - max_age_minutes`，就返回真。
- 失败的运行（`ok=0`）也算已尝试。
- 有账号没有观测，不再触发重查；观测旧不旧，继续由行上的 `stale` 显示。
- 只要有一个来源过期，就五个来源全部重跑：Orca 要先靠切换工具知道激活账号。

**警告入库（I-2）**
- 新增迁移 3：`ALTER TABLE quota_runs ADD COLUMN warnings TEXT NOT NULL DEFAULT '[]'`。不改迁移 2，本机的库已经是版本 2。
- 每个来源的警告，以 JSON 数组形式写进它自己那一条 `quota_runs`。
- `show` 不论是否重查、是否带 `--cached`，都输出各来源最近一次运行的警告的并集：JSON 写进 `warnings`，文本模式打到 stderr。

**预测（I-3、I-4、I-5、N-7，取代任务 12 的算法）**
- `quota.toml` 的 `[forecast]` 增加三项：`min_delta_points = 2`、`min_window_minutes = 360`（复审后由 60 改为 360：窗口才开始一小时，平均速度不能代表一周）、`reset_match_minutes = 5`。`QuotaRules` 增加同名字段。
- `load_samples(conn, account, pool, period, since, source: str, resets_at: str | None = None)`：
  - 只取 `source` 这一个来源的样本。`show` 传入最新那一行的来源。
  - `resets_at` 不为空时，只保留重置时间和它相差不超过 `reset_match_minutes` 的样本，这样重置前的样本不会混进来。
- `forecast(samples, resets_at, now, rules, period: str | None = None)`，按顺序判断，先命中的先返回：
  1. `resets_at` 不为空且不晚于 `now`：`reset_passed`。
  2. 末样本已用 ≥ 100：`exhausted`。
  3. 保留原来的"下降超过 `reset_drop_points` 就截断"，作为没有 `resets_at` 时的兜底。
  4. **最近没用就算空闲**〔15:25 补，依据修复后的实跑〕：用 lookback 的样本，样本有 2 个以上、跨度不短于 `min_span_minutes`，而且涨幅 ≤ 0 时，判 `idle`，不论周期是什么。不加这条，窗口开头用得猛、后来不再用的池子，会被窗口平均速度误报为"重置前用完"。
  5. `period` 是 `weekly` 或 `monthly`，并且 `resets_at` 已知时，用窗口平均速度：
     - 窗口起点 = `resets_at` − 周期时长（`weekly` 10080 分钟，`monthly` 43200 分钟）；
     - 末样本距窗口起点不到 `min_window_minutes`：`insufficient`；
     - 末样本已用为 0：`idle`；已用不到 `min_delta_points`：`insufficient`；
     - 速度 = 末样本已用 ÷ 末样本距窗口起点的小时数，`basis_minutes` 记这段时长。
  6. 其他情况（`5h`，或者没有 `resets_at`），用原来的 lookback 速度：
     - 样本不到 2 个，或者跨度不到 `min_span_minutes`：`insufficient`；
     - 涨幅 ≤ 0：`idle`；涨幅不到 `min_delta_points`：`insufficient`。
  7. 用完时间和最终状态的算法同任务 12 第 5、6 步。
- 原来任务 12 的测试值保留，调用时传 `period=None`。

**小问题，一并修**
- **N-1**：只有 claude 和 cursor 用"只有一个候选账号就直接归属"。codex、agy、grok 必须由切换工具给出激活账号，并且这个账号在配置里，否则警告 `orca_<agent>_unattributed`，不入库。
- **N-2**：文本模式的 `show` 把最近一次失败的来源打到 stderr，格式为 `source_<来源>_<错误码>`，来源名里的 `-` 换成 `_`，例如 `source_agy_auth_timeout`。
- **N-4**：重置卡的可用张数，取最新的一条；同一时间的，按 `OBSERVATION_ORDER` 的来源优先级取。下次到期时间，取最新一条带到期信息的记录，并且它和前面那条的时间相差不超过 `max_age_minutes`；否则不显示。
- **N-6**：`load_accounts` 发现同一个 Agent 下有两个账号用了同一个来源键时，报 `accounts_duplicate_source (account entry N)`。
- **P-1**：`run_command` 用 `start_new_session=True` 启动。超时时用 `os.killpg` 杀掉整个进程组，再取输出，抛 `CommandError('timeout')`。stdin 仍为 DEVNULL。
- **R-1**〔复审提出〕：`run_command` 等待子进程时如果收到 `KeyboardInterrupt`，先用 `os.killpg` 杀掉整个进程组，再重新抛出。原因是 `start_new_session=True` 之后，Ctrl-C 不会传到子进程，外部命令会变成孤儿进程。
- **N-5**：在 `quota refresh --help` 里写明，单独 `--source orca` 时，有多个账号的 Agent 无法归属。

**推后**：
- N-3（没有 `ORCA_CLI_COMMAND` 时找不到 `orca-ide`）和 N-8（重复观测、保留策略）归 P4 常驻服务。
- N-9 照旧，只看最新的缓存，在第十二节写明。
- P-2 只做记录。

**测试**（名字是要求，断言照上面的规则写）：
- `test_needs_refresh_ignores_accounts_without_observations`
- `test_needs_refresh_when_one_source_is_stale`
- `test_needs_refresh_counts_failed_runs_as_attempted`
- `test_migration_3_adds_warnings_and_keeps_data`
- `test_show_cached_prints_stored_warnings`
- `test_reset_passed_wins_over_exhausted`
- `test_forecast_uses_only_latest_source`：两个来源交替，差 1 个点，结果不是 `exhausts_before_reset`。
- `test_samples_from_previous_window_are_ignored`
- `test_weekly_uses_window_average`：重置在 3 天后，15 分钟内涨 1 个点，结果不是 `exhausts_before_reset`。
- `test_one_point_step_is_insufficient`
- `test_recent_flat_wins_over_window_average`：周窗口开头涨到 50，最近 3 小时一直是 50，结果是 `idle`。
- `test_orca_single_candidate_needs_active_for_switch_agents`
- `test_show_text_prints_failed_sources`
- `test_reset_credits_prefer_priority_and_recent_expiries`
- `test_duplicate_source_key_rejected`
- `test_timeout_kills_process_group`

**验收**：
- 全部测试、`check_package`、`privacy_scan --all` 通过。
- 隔 15 分钟实跑两轮，每轮依次跑 `refresh` 和 `show`，输出存进私有区：
  - 第二轮的 `show` 不再打印 `refreshing quota`；
  - `show --cached --json` 的 `warnings` 能解释每一行 `no_data`；
  - 周和月窗口不再因为涨了 1 个点就报 `exhausts_before_reset`；
  - 隐私标记的计数为 0。
- 结果补进 `report.md`。
- [ ] **步骤 7：提交** `feat: add opena2a quota commands`。推送和开 PR 由 rootorc 处理。

## 十二、P2 的取舍（2026-11-20，rootorc 决定）

- **不改 P1 的映射表**：`aa-map.toml` 里 agy 的 Argon 记在 `gemini` 池，但 agy-auth 和 Orca 给 Argon 单独的 `argon` 池（<agy-pro> 上实测有）。P2 只按来源如实存池；两边怎么对应，到 P3 做 `recommend` 时再定。
- **Reset Radar 不做**：它只有网页，JAR-50 里这一项留到 P9 跟 AA Coding Agent 网页解析一起做。DSH 按花费计费，本期标为 `untracked`。
- **Codex 日志只作兜底**：日志里没有账号身份，只能靠"激活账号 + `plan_type` 一致"来归属，所以排在 Orca 后面。
- **预测的取舍**〔2026-11-20 审查后〕：
  - 周和月窗口改用窗口平均速度：它把不用的时段也算了进去，对取整也不敏感。代价是窗口刚开始时用得猛，预测会偏悲观。
  - 5h 窗口仍用最近 3 小时的速度。
  - P3 推荐执行者时，主要依据仍是"每个任务用掉多少"（0010 §8.2），预测只用来提示。
  - codex-auth 只在最新的缓存超过 10 分钟时才刷新（审查 N-9）。其他 profile 的缓存可能更旧，这些行会带 `stale`。
- **grok-switch 只跑 `--offline`**〔2026-11-20，P2 实现者提问后 rootorc 核实决定〕：理由见第八节"只读调用"。代价是非激活 Grok 账号本期看不到额度。后续要在 GrokSwitch 里加一个不刷新令牌的只读查额度方式，归 P5 的 P-grok-switch。
- **Orca 的 agy 读数不带账号**〔2026-11-20 核实〕：Orca 在默认 HOME 里跑 `agy -p /usage`，读到的是 `~/.gemini/antigravity-cli/` 里当前登录的账号，它自己不保存 agy 账号。agy-auth 的全局切换改的就是这个文件，所以任务 9 用 `active` 参数把 Orca 的 agy 读数归给 agy-auth 的激活账号。核对时按各窗口的重置时间对，不按百分比：同一时刻不同账号的重置时间不一样。agyw 给每个 profile 单独一个 HOME，从 agyw 启动的 tab 可能用的是另一个账号，Orca 和 agy-auth 都看不到。P2 不跟踪 agyw，记作已知缺口，留到 P7 的"会话所属账号"。
- **分工**：
  - 实现：agy `claude-opus-5-5` high。它在 P1 目录里算出来是中档，所在的 claude-gpt 池几乎没用；同时 Codex 激活账号的周额度快用完了（当天晚些时候重置），Gemini 池的周额度也偏紧。按 R-daily-medium，哪家额度松就派给哪家。
  - 审查：Codex `gpt-6.2-sol` high。到审查时 Codex 已经重置，而且和实现者不是同一家。

## 十三、P2 自查记录

- **覆盖**：P2 覆盖 0010 的这些部分：
  - §7.2 额度快照和重置卡；
  - §7.3 第 0、1、2 项（Orca、本地日志、切换工具）、新鲜度 10 分钟、"拿不到就降一层并写明来源"；
  - §7.4 agentsview 缓存命中；
  - §8.2 的消耗预测。

  §7.3 的第 3、4 项（读屏、让 Agent 自己查）和定时间隔放到 P4 常驻服务。
- **类型一致**：`Observation`、`ResetCredits`、`ParseResult`、`QuotaRow`、`Forecast`、`QuotaRules` 的名字和字段，在任务 9 到 14 中一致；`runner(argv, timeout)` 的签名在任务 11、13、14 中一致。
- **篇幅**：只写了接口、规则、测试名和断言，没有写函数体。

## 十四、P3 推荐：全局约束

P3 交付 `opena2a recommend`、`opena2a report` 和共享 Skill `opena2a`（0010 §6、§8、§9、§11–13，JAR-33、JAR-39 的 Skill 部分、JAR-40 的前提与到期日）。以第八至十三节合并后的接口为基线，冲突处以任务 15 和现有代码为准。

- `recommend` 在 CLI 里一次现算。输入是 P1 目录、P2 SQLite 缓存和本机 TOML，写入只有本次决策。禁止调用模型、外部命令、网络、采集器或 `quota show`。
- `report` 在 start 和 finish 两个阶段都按 D8 检查缓存。`needs_refresh` 为真时先跑一次 P2 全来源采集，再取读数。`--cached` 跳过刷新。刷新失败时照常写结果并给出警告，受影响的窗口不参与容量估算。
- P4 交付常驻采集和服务。MCP 列在第一节的 P9 路线中。
- 新鲜度复用 `QuotaRules.max_age_minutes`，默认 10 分钟。额度读数过期标 `stale`，重置已过标 `reset_passed`。两者仍可显示，均不能作为当前剩余量、撞限或猛蹬的证据。
- 硬过滤包括已核实的认证失效、当前窗口撞限和规则禁止项。P2 的通用来源失败或无数据无法证明认证失效。
- 第八节的隐私要求继续适用。
  - stdout、stderr、SQLite 的账号字段只用占位符。
  - 真实 profile、来源身份、路径、原始工具输出、Human 建议原文和会话内容一律不写进推荐、结果或报错。
  - 私有数值只在本机使用。真实额度数字和 AA 原始数据不进仓库。
  - 测试用手写夹具。邮箱只用 `example.com`。
  - 实跑输出与报告放在 `~/.local/share/opena2a/dogfood/p3-recommend/`。目录权限为 0700，文件权限为 0600。
- 规则、标签、Human 建议和账号以人维护的 TOML 为准。
  - 规则带编号、版本、依据、前提和可选有效期。前提变化时提示复核。
  - rootorc 在私有 `advice.toml` 里为 Human 的建议编号。建议按第 11 节批准后才能变成可执行规则。
  - 推荐至多引用明确关联的建议编号。自由文本留在建议文件，原文不写入决策。
- 第十八节记录 rootorc 已批准的 D1–D8。本期验收命令如下。
  - `python -m unittest discover -s tests -v`
  - `python tests/check_package.py`
  - `python scripts/privacy_scan.py --all`

## 十五、P3 审查重点

下面五类风险由实机审查确认，任务里的夹具测试不覆盖这些现场条件。记录观察结果和影响范围，证据放在私有区。

1. **查完到启动之间有人在另一个 worktree 切了账号**。核对 Codex/Grok 的缓存观测时间和实际激活账号。身份拿不准时先停下派活。调用方核对后重新推荐，以免把选用账号和实际消耗记反。
2. **旧库升级时有另一个进程打开 SQLite**。用 P2 私有库副本同时运行升级和只读查询。核对 WAL、文件权限、失败恢复和旧数据可读性。分别记录首次迁移和热运行的用时。热运行使用已有缓存、数百个组合和正常样本量的副本。
3. **P3 以外的会话或共用账号使用者消耗同一个池**。人工核对一轮安静使用和一轮共用的池读数。只有一个 report 时，读数仍只反映整池用量变化。P7 以前的样本都应显示归属置信度有限。
4. **agy 首次引导和同名目录信任**。在临时终端用获准的测试 profile 完成主题、数据使用和目录信任引导。关闭临时终端。到目标 worktree 确认能开工且没有确认提示阻塞。核对 Orca 启动回执和本机日志的可见范围。
5. **P1 清单与本机套餐、CLI 版本或 Orca 启动能力错位**。核对 Pro 不支持的组合、Cursor 旧套餐的两个池、Grok/DSH 的启动方式和 effort 传参。在目标主机验证命令。仍不可启动的候选要写明原因。Grok 到期日的账号归属仍待 Human 确认。

## 十六、P3 文件结构

| 文件 | 职责 |
|---|---|
| `opena2a/catalog/build.py` | 允许推荐复用目录计算并跳过标签历史写入 |
| `opena2a/store.py`、`opena2a/quota/collect.py`、`opena2a/quota/switch_tools.py` | 迁移 4 与激活账号快照，只存占位符 |
| `opena2a/quota/accounts.py`、`opena2a/data/accounts.example.toml` | 沿用账号级 `expires`，加私有 `agyw_profile` |
| `opena2a/router/rules.py`、`opena2a/data/rules/recommend.toml` | 规则、阈值、前提与私有建议编号 |
| `opena2a/router/records.py`、`opena2a/router/capacity.py` | 决策、结果、起止池读数、有效样本和池容量 |
| `opena2a/router/recommend.py`、`opena2a/router/launch.py` | 候选过滤、排序、额度态度、启动描述与本机解析 |
| `opena2a/cli_recommend.py`、`opena2a/__main__.py`、`pyproject.toml` | CLI 入口、文本和 JSON 输出、打包 |
| `skills/opena2a/SKILL.md`、`skills/opena2a/scripts/launch_route.py`、`README.md`、`README.zh-CN.md` | 共享 Skill、本机启动脚本与安装指引 |
| `tests/test_router_*.py`、`tests/test_cli_recommend.py` | 各任务的编造数据测试，复用 P1/P2 夹具写法 |

## 十七、P3 任务

### 任务 16：激活账号快照、私有 profile 与迁移 4

**文件**：修改 `opena2a/{store.py,quota/accounts.py,quota/collect.py,quota/switch_tools.py,data/accounts.example.toml}` 和 `tests/{test_store.py,test_quota_accounts.py,test_quota_collect.py}`。

**接口**

- 依赖 `open_db(path: Path | None = None) -> sqlite3.Connection`、`load_accounts(path: Path | None = None) -> list[Account]`、`_save_run(conn, source: str, now: str, parsed: ParseResult, error: str | None) -> None` 及 `ParseResult.active: dict[str, str]`。保持 P2 `collect_quota` 现有签名和额度归属策略。
- `Account` 末尾加 `agyw_profile: str | None = field(default=None, repr=False)`。仅 `agent="antigravity"` 可填，且须符合本机 agyw 命名约束。
  - 拒绝控制字符和以 `-` 开头的值。不同账号不能共用 profile。
  - `agyw_profile` 与来源映射 `agy_account` 分开。
  - 沿用可选的 `expires: date | None`。Grok 示例日期写成注释，以免复制时绑定到未经确认的账号。
- `latest_active(conn, accounts: list[Account], now: str, max_age_minutes: int = 10) -> dict[str, ActiveAccount]` 读取各来源最新一轮。Codex、Grok、agy 分别对应 `codex-auth`、`grok-switch`、`agy-auth`。
  - 值含 `account: str | None`、`observed_at: str | None` 和 `status: str`。状态取 `known`、`stale` 或 `unknown`。
  - 同时刻用 `quota_runs.id` 判断最新。账号未配置、停止跟踪、归属冲突或最新尝试失败且无激活证据时返回 `unknown`。
- 迁移 4 追加三张表。任务 18 约定结果和读数的字段。
  - `quota_active_accounts(run_id, agent, account)`。主键 `run_id, agent`，外键到 `quota_runs`。
  - `decisions(route_id, created_at, role, task_kind, rules_version, payload)`。主键 `route_id`。
  - `outcomes(route_id, target_role, candidate_id, account, pool, started_at, finished_at, status, human_rating, start_windows, end_windows)`。主键 `route_id, target_role`，外键到 `decisions`，索引为 `account, pool, started_at`。

- [ ] **步骤 1：写会失败的测试**
  - `test_migration_4_adds_routing_tables_and_keeps_p2_data`：从版本 3 升到 4，原有额度和来源警告可读，没有历史激活账号被推断。
  - `test_agyw_profile_is_private_optional_and_agy_only`：旧配置仍可读，非 agy 或重复 profile 以固定错误码拒绝，`repr` 不含 profile。
  - `test_active_snapshot_survives_no_data_and_ignores_orca_inference`：来源能确认身份却没有用量时仍有激活证据。Orca 的转述、非激活账号更晚的额度和单条旧日志均不能替代。
  - `test_active_snapshot_latest_attempt_wins`：最新一轮未知、失败或多个 agy 被标激活时，结果 `unknown`，旧账号不复活；只有观测老化时保留占位符并标 `stale`。
- [ ] **步骤 2：运行** `python -m unittest discover -s tests -p 'test_quota_*.py' -v` 和 `python -m unittest discover -s tests -p 'test_store.py' -v`，先确认新断言失败。
- [ ] **步骤 3：实现**。
  - 拿到迁移写锁后重读库版本，防止多个进程重复升级。
  - 在 P2 采集的现有事务中写入切换来源自己确认的账号。额度 `no_data` 与身份未知独立处理。
  - agy 有多个激活标记时，按归属冲突处理。
  - 旧库或仅刷新过 Orca 的库初次查询没有激活证据。调用方可单独发起 P2 全来源刷新。
- [ ] **步骤 4：复跑步骤 2**，预期通过。
- [ ] **步骤 5：提交** `feat: retain active quota accounts and add routing storage`。

### 任务 17：角色、用途、到期和前提规则

**文件**：新建 `opena2a/router/{__init__.py,rules.py}`、`opena2a/data/rules/recommend.toml` 和 `tests/test_router_rules.py`。

**接口**

- `load_route_rules(path: Path | None = None) -> RouteRules` 默认读包内规则。返回 `version`、编号与前提元数据、角色允许的 Agent/档位、模型偏好、用途池、worker 顺序、到期提醒和额度态度阈值。字段类型、规则引用和组合 ID 校验失败时只抛固定 `RouteRulesError.code`。
- `load_advice_ids(path: Path | None = None) -> frozenset[str]` 默认读私有 `config_dir()/advice.toml`。缺文件时返回空集合。只解析有编号的 `[[advice]]`，检查规则关联的建议编号是否存在。建议原文、作者和证据留在 TOML 中。
- `account_rule(account: Account, today: date, rules: RouteRules) -> tuple[str | None, tuple[str, ...]]` 返回硬过滤规则编号和警告码。Grok 无日期时返回 `grok_expiry_unknown:<placeholder>`，仍可用。按 P2 的本地日历日显示到期日。生效边界和提醒期见 D5。
- 依赖 `Account.expires` 和 P1 的组合键 `(agent, model, effort)`、标签状态、`specialty`、`is_default`。
- 用显式参数匹配 TOML 中的任务枚举。入池类型包括科研 `research`、前沿 `frontier`、3D `3d`。日常类型包括 `design`、`review`，普通资料调研用 `investigation`。未知值报输入错误，以免误把日常调研归到科研。

**规则初值**

- `R-rootorc-claude` 固定 rootorc 为 Claude。无可用 Claude 时返回无候选和原因。
- `R-daily-medium` 从 Codex Sol 与 agy Neon 的中、高档中选日常 suborc。保留 Neon high 默认。
  - 先过滤规则禁止项、模型级禁用和拐点。档位沿用 P1。
  - 用途满足且档位相同时，按 P1 可用的每任务成本、默认 effort 和稳定键排序。成本未知时标明缺数据。
- `R-super-pool` 只在科研、前沿、3D 等入池任务中考虑 Astra 和 Carbon。超高档默认是 Codex Astra xhigh 或 agy Neon xhigh。
  - Carbon 还须命中 `R-specialty` 的专长条件。只在支持 Carbon 的账号推荐，Pro 不支持。
  - 仅在用途明确允许时考虑 `discouraged` 组合，如 Neon xhigh。额度宽松本身不改变用途限制。
  - 超高档全部不可用时按 D7 给空主荐、排除理由和降档提示。调用方决定是否降档。
- `R-agy-no-orchestrator` 禁用全部 agy Orchestrator 模式。
- `R-worker-order` 优先 Grok，其次 Cursor，再考虑 Codex Luna、Gemini Hydrogen 和 DSH。Cursor 的 CLI 名是 `cursor-agent`，目录和 Orca id 为 `cursor`。
  - 额度充足时按 D4 提示调用方可提前选弱模型。
  - 旧套餐 Cursor Models 池内优先 Grok 4.7，再选 Composer 2.5。Composer 2.5 缺 AA 评测时可按具名规则选入，仍须核对清单、标签和池。
  - suborc 另配 worker。两者各自列出组合、池和理由。
- `R-grok-expiry` 的前提是该激活账号仍在订阅期。到期前提示复核，过期排除。
  - 约在 2026-12-20 到期的账号由 Human 确认。日期填入私有 `accounts.toml` 的相应条目。
  - 规则文件只写前提和阈值。

- [ ] **步骤 1：写会失败的测试**
  - `test_shipped_rules_keep_confirmed_role_and_pool_order`：载入内置规则后检查 Claude 固定、Sol/Neon 偏好、三类入池任务、Orchestrator 禁止和 worker 顺序。
  - `test_grok_expiry_is_per_account`：两个编造账号仅一个填日期，验证临期、到期边界、过期和缺日期行为。
  - `test_advice_content_is_never_returned_and_cannot_change_rules`：私有记录只返回编号；恶意内容无法修改规则。
  - `test_invalid_rules_return_safe_code`：错误不回显私有 TOML 中的值。
- [ ] **步骤 2：运行** `python -m unittest discover -s tests -p 'test_router_rules.py' -v`，预期失败。
- [ ] **步骤 3：实现** TOML 校验和规则元数据。日期比较集中在一处，角色、用途、到期等结构字段由各自逻辑读取，前提文本只用于人审。
- [ ] **步骤 4：复跑步骤 2**，预期通过。
- [ ] **步骤 5：提交** `feat: define role routing rules and subscription review`。

### 任务 18：决策、派活与完成记录，估算池容量

**文件**：新建 `opena2a/router/{records.py,capacity.py}`、`tests/{test_router_records.py,test_router_capacity.py}`。

**接口**

- `save_decision(conn, result: Recommendation, now: str, rules_version: int) -> None` 按任务 20 的白名单持久化。每次成功计算都生成一个 `route_id`，包括没有候选的情况。先入库再返回。`candidate_id` 由该次决策内的序号产生。
- `record_start(conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow]) -> ReportReceipt` 记录派活。
- `record_finish(conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow], status: str, human_rating: str | None = None) -> ReportReceipt` 记录结束。
  - `status` 取 `completed`、`failed` 或 `cancelled`。Human 评价草案为 `positive`、`neutral`、`negative`。
  - 回执包含 `route_id`、`candidate_id`、`phase`、状态和固定警告码。任务 20 合并刷新警告，即使刷新失败而没有任何窗口读数也能给出警告。
- `load_task_deltas(conn, account: str, pool: str, since: str, now: str) -> list[TaskDelta]` 返回通过验证的百分点差、所属周期和状态。
- `estimate_capacity(rows: list[QuotaRow], deltas: list[TaskDelta], rules: RouteRules, now: str) -> PoolCapacity` 按 `(account, pool)` 计算。返回 `tasks_remaining: float | None`、`quality`、逐周期样本数与估计、限制窗口和警告。
- 依赖任务 16 的表和 `latest_quota(conn, accounts: list[Account], now: str | None = None, max_age_minutes: int = 10) -> list[QuotaRow]`。任务 20 按 D8 采集后传入快照。受刷新失败影响的读数带 `refresh_failed` 标记。
- `start_windows` 和 `end_windows` 只保留实际所选账号和池的读数。每个周期的 JSON 白名单为 `period`、`used_percent`、`observed_at`、`resets_at`、`source`、`flags`。没有读数时也写结果，窗口列表为空。

**实现要点**

1. **记录实际派活**。调用方确认选择后，在派活前运行 `report --phase start`，任务结束后运行 `report --phase finish`。两个阶段均由任务 20 按 D8 检查是否需要刷新，再读取窗口。刷新失败时保留可见的旧读数和失败标记，结果仍入库。
   - 每个 `route_id` 的主角色和配套 worker 各可写一条结果。同一角色再次派活时另取 route，以保留最初记录。
   - 事务内校验候选属于该决策、同角色只有一条且起止有序。相同重试保留原记录。选择或终态有冲突时返回错误。并行写入争用要有明确回执。
2. **校验样本**。只使用已完成任务中起止可比的周期。
   - 两端须新鲜、属于同一账号池和周期、来自同一来源。结束观测必须晚于起始观测，且不早于派活时间。
   - 两端重置时刻须在 P2 `reset_match_minutes` 容差内，并且都晚于结束观测。
   - 缺重置时间、跨重置、旧缓存、读数未更新、来源变化或用量未增加时，保留结果，周期不计入估算。任一端带 `refresh_failed` 的窗口也排除。
3. **排除重叠（D2）**。比较同账号同池的报告区间，以及起止读数覆盖的区间。任一区间重叠即排除样本。仍在运行的同池任务也参与比较。
   - 后录入的同池派活可能使先前样本失效，读取时复算。
   - `report` 无法识别未记录的使用。有效样本统一标 `shared_pool_unattributed`，表示它只近似反映池用量变化。P7 有会话归属后再复核方法。
4. **估算容量（D1）**。每个周期从最近 30 天取样本。至少有 3 个有效的正增量时取中位数。用当前剩余百分点除以中位数，得到该周期还够做几次。整池取最紧的窗口。
   - 任一预期窗口缺数据或证据不足时，整池写 `tasks_remaining=null`。仍显示可估的窗口，并标 `insufficient_samples`，避免拿周额度代替 5 小时额度。按套餐维护预期周期，Codex 的 5 小时窗口视套餐而定。
   - 新鲜窗口实测已用 100% 时直接判撞限。缺样本、重置已过或只有旧读数时，剩余百分比不得用于跨池排序。

- [ ] **步骤 1：写会失败的测试**
  - `test_report_fallback_and_paired_worker_have_independent_readings`：按实际选用的 fallback 和配套 worker 捕获各自池的起止，不沿用主荐的池。
  - `test_report_retries_keep_original_samples_and_reject_conflicts`：相同重试保留原记录，换候选、未开始就完成或改终态报错。
  - `test_task_delta_skips_uncertain_windows`：覆盖旧样本、同观测、不同来源、重置变化、用量下降和未完成状态。
  - `test_refresh_failure_keeps_outcome_but_skips_affected_window`：开始或结束一端带 `refresh_failed` 时，保留结果和原读数，受影响周期不计入样本。同一次报告里的可比周期仍可计入。
  - `test_later_report_invalidates_overlapping_sample`：同池已完成样本遇后来记录的重叠即失效，不同账号或池仍有效。
  - `test_capacity_uses_task_delta_and_tightest_window`：编造池 A 剩 90 点、一次 50 点，池 B 剩 30 点、一次 5 点，B 可做更多；5 小时与周两者取更紧的估计。
  - `test_capacity_unknown_when_samples_or_expected_windows_missing`：返回未知、保留局部证据和样本数，新鲜撞限可以独立识别。
- [ ] **步骤 2：运行** `python -m unittest discover -s tests -p 'test_router_records.py' -v` 和 `python -m unittest discover -s tests -p 'test_router_capacity.py' -v`，预期失败。
- [ ] **步骤 3：实现**。
  - 按账号、池和时间批量加载近期结果。同一池只算一次。
  - 只在分母为正时计算比例。排名用原值。显示可取一位小数。
  - 决策和报告均使用参数化 SQL。每次写入用一个短事务。
- [ ] **步骤 4：复跑步骤 2**，预期通过。
- [ ] **步骤 5：提交** `feat: record routing outcomes and estimate task capacity`。

### 任务 19：候选、额度态度与启动描述

**文件**：新建 `opena2a/router/{recommend.py,launch.py}` 和 `tests/{test_router_recommend.py,test_router_launch.py}`。

**接口**

- `recommend(conn, request: RouteRequest, *, accounts: list[Account], rules: RouteRules, quota_rules: QuotaRules, catalog: Catalog, now: str, today: date) -> Recommendation`。请求含 `role`、`task_kind` 和可选的 `specialty`。返回任务 20 定义的结构。此函数只读，任务 20 持久化。调用方用一次时钟读数算 UTC `now` 和本地 `today`。
- `launch_for(candidate: Candidate, *, use_agyw: bool) -> LaunchSpec` 只返回启动方式和已知组合的参数或占位符。
- `launch_argv(spec: LaunchSpec, *, worktree: str, spec_file: str, terminal: str | None = None, account: Account | None = None) -> list[str]` 由 Skill 在本机执行前调用。
  - 通用路径返回派活 argv。agyw 路径未传 `terminal` 时返回建终端 argv，传了时返回派活 argv。
  - 每一步都校验候选与所选账号一致。
- P1 依赖 `build_catalog(conn, *, labels: LabelSet, mapping: list[dict[str, Any]], rules: TierRules, today: date, include_unmapped: bool = False) -> Catalog` 的 `rows`。
- P2 依赖接口如下。
  - `latest_quota` 和 `latest_credits(conn, max_age_minutes: int = 10) -> list[ResetCredits]`
  - `load_quota_rules(path: Path | None = None) -> QuotaRules`
  - `load_samples(conn, account: str, pool: str, period: str, since: str, source: str, resets_at: str | None = None) -> list[tuple[str, float]]`
  - `forecast(samples: list[tuple[str, float]], resets_at: str | None, now: str, rules: QuotaRules, period: str | None = None) -> Forecast`
- P3 依赖任务 16 的 `latest_active`、任务 17 的规则和任务 18 的池容量接口。

**实现要点**

1. **组合、账号和池**。将目录组合与配置账号相连。
   - Codex、Grok 只允许缓存确认的激活账号。身份 `unknown` 时不给启动候选。额度和配置顺序不能替代缺失的激活记录。旧激活证据标 `stale`，由调用方核对。
   - agy 可用已知激活账号，也可用配置了 `agyw_profile` 的其他账号。激活身份未知时只有独立 profile 能绑定身份。非激活账号缺 profile 时给出排除理由。
   - 目录组合与 P2 池的对应关系分开维护。agy Pro 的 Argon 一律查 P2 的 `argon` 池，缺读数时也不借用 `gemini`。其他套餐未确认独立池时用目录映射，并在审查中核对。
2. **过滤和排序**。先应用到期、激活身份、明确不可用、撞限、模型池和禁止规则。再按角色与用途排序。
   - 日常 suborc 主要比较估计可做任务数。未知证据按 D3 排序。日常优先 Sol/Neon，额度紧时在允许档位中选满足用途的较低档。
   - worker 保留 Grok、Cursor、其他的顺序。共用和边际费用可作组内理由。弱模型提前由调用方决定。
   - 组合内部用 P1 的默认 effort 和可用的每任务成本，最后以稳定键破平。两个角色用同一池或共用池时标出共享。整池容量只算一次。
3. **预测和额度态度**。
   - 用 `load_samples`、`forecast` 算候选池的预测。复用任务 15 的同源、同窗口和近期无消耗逻辑。
   - `exhausts_before_reset` 提示准备备选。`lasts_to_reset` 显示预计作废量，供判断是否猛蹬。旧预测随读数标旧。预测变化不改变主荐、顺序或档位。
   - `save`（省着用）、`normal`（正常）和 `push`（猛蹬）采用 D4 的初值。仅在额度充足时考虑新鲜且有效的多张重置卡。
   - 条件满足时输出证据和 `/fast` 提示。全局换账号、使用重置卡、打开 `/fast` 或并行均由调用方决定。
4. **启动模板**。
   - Orca 通用启动传 `--agent`、`--model`、`--worktree` 和 `--spec-file`。本机支持独立档位时传 `--effort`。agy 用 P1 的 `cli_model_id` 携带模型档位。
   - 非激活 agy 按 2026-11-20 实测路径分两步启动。
     1. 建终端并传模型。`orca terminal create --worktree <worktree> --command 'agyw exec <agyw-profile> --model <cli-model-id>' --json`
     2. 在已有终端派活。`orca orchestration worker-start --terminal <handle> --spec-file <spec-file>`。此模式省去 `--agent`、`--model`、`--effort` 和 `--worktree`。
   - Human 或调用方先在临时终端完成首次引导和目录信任。关闭临时终端后再派活。
5. **本机执行（D6）**。
   - 按账号占位符从私有 `accounts.toml` 解析 `<agyw-profile>`。用 argv 和 `shlex.join` 构造 Linux Orca 的 `--command`。真实 profile 和带它的命令不得回显、入库或进入报告。
   - 调用方确认目标终端及派活回执。没有已验证启动方式的候选标 `launch_unverified`，交给调用方核对。
   - 固定 rootorc 由现有 Orca rootorc 会话承接。只输出角色建议，由现有会话继续工作。

- [ ] **步骤 1：写会失败的测试**
  - `test_daily_and_super_pool_route_only_eligible_models`：日常排除 Astra、Carbon、Orchestrator 和 P1 禁用项，保留 Neon high 默认。入池才考虑 Astra。Carbon 还须命中专长且排除 Pro。没有超高档候选时，按 D7 验证空主荐、排除理由和降档提示。
  - `test_fixed_claude_and_worker_order_with_expiry`：无 Claude 时不换 rootorc；Grok 可用优先，过期落到 Cursor，Cursor 旧套餐池内顺序正确。
  - `test_active_account_gates_and_agy_argon_pool`：非激活 Codex/Grok 排除，缺可信身份无主荐；非激活 agy 有独立 profile 才可选，Pro Argon 查询自己的池。
  - `test_capacity_order_does_not_flip_on_forecast_alone`：只变预测的两个状态，主荐、账号和执行参数一致，理由显示两种提示。
  - `test_stale_quota_does_not_claim_exhausted_or_push`：旧的 100% 只标旧，新鲜的 100% 才排除，旧重置卡不触发猛蹬。
  - `test_agy_launch_uses_isolated_home_and_no_model_with_terminal`：合法的编造 profile 作为单个参数传递，模型与 worktree 参数中的空格安全处理，建终端一次携带模型参数，派活只带句柄和任务文件。
  - `test_launch_template_does_not_leak_private_profile`：公开模板、异常和序列化结果均无编造 profile 或路径。
- [ ] **步骤 2：运行** `python -m unittest discover -s tests -p 'test_router_recommend.py' -v` 和 `python -m unittest discover -s tests -p 'test_router_launch.py' -v`，预期失败。
- [ ] **步骤 3：实现**。P2 最新额度、卡和激活快照各批量读一次，预测、池容量对重复候选共用。结合各自窗口的观测时间和来源解释选择，原因用规则编号和固定字段，P1 标签证据只引用规则或标签编号，不转发私有原文。
- [ ] **步骤 4：复跑步骤 2**，预期通过。
- [ ] **步骤 5：提交** `feat: rank eligible routes and describe local launches`。

### 任务 20：CLI、共享 Skill 和首次实跑

**文件**：新建 `opena2a/cli_recommend.py`、`skills/opena2a/SKILL.md`、`skills/opena2a/scripts/launch_route.py`、`tests/test_cli_recommend.py`。修改 `opena2a/catalog/build.py`、`opena2a/__main__.py`、`pyproject.toml`、`tests/check_package.py`、`README.md`、`README.zh-CN.md`。

**接口**

- `opena2a recommend --role {rootorc,suborc,worker} --task <kind> [--specialty <tag>] [--json]` 交由 `recommend_main(argv: list[str] | None = None) -> int`。
  - 用 `load_labels(paths: list[Path]) -> LabelSet`、`load_mapping(path: Path) -> list[dict[str, Any]]`、`load_tier_rules(path: Path) -> TierRules` 和现有包内路径组成 P1 目录。
  - 给 `build_catalog` 增加关键字参数 `record_label_history: bool = True`。推荐传 `False`。原 models 路径继续记录标签历史。
  - 复用任务 19 的推荐和任务 18 的 `save_decision`。
- `opena2a report --route-id <id> --candidate-id <id> --phase {start,finish} [--status {completed,failed,cancelled}] [--human-rating {positive,neutral,negative}] [--cached] [--json]` 交由 `report_main(argv: list[str] | None = None) -> int`。
  - `--status` 仅 finish 必填。`--human-rating` 仅 finish 可用。
  - 依赖 P2 `needs_refresh(conn, now: str | None = None, max_age_minutes: int = 10) -> bool`、`collect_quota(conn, *, accounts: list[Account], runner=run_command, now: str | None = None, sources: list[str] | None = None, codex_home: Path | None = None, max_age_minutes: int = 10) -> CollectResult` 和 `latest_quota`。记录依赖 `record_start`、`record_finish`。
  - 按 `QuotaRules.max_age_minutes` 检查来源缓存。`needs_refresh` 为真时调用 `collect_quota` 一次，使用默认全来源。采集结束后按取读数时刻调用 `latest_quota`。有 `--cached` 时跳过刷新。
  - 刷新失败时仍记录本阶段并给出固定警告码。保留旧读数作为证据，将受影响的窗口标 `refresh_failed`，排除出样本。部分刷新失败时，本轮仍取得可用读数的窗口照常校验。
- 推荐 JSON 保留 0010 §9 的主要字段 `route_id`、`role`、`task_kind`、`posture`、`primary`、`fallbacks`、`excluded`、`warnings`、`facts_as_of`。
  - 无候选时 `primary=null`、`posture=null`，保留排除原因。
  - `facts_as_of` 取主荐及其配套 worker 用到的最早额度观测。缺必需窗口观测或无主荐时为 `null`。每个窗口另列自己的观测时间。
- 候选字段为 `candidate_id`、`agent`、`account`、`model`（P1 模型 ID）、`cli_model_id`、`effort`、`covers`、`posture`、`worker`、`launch`、`reasons`、`quota`。
  - `worker` 是 suborc 配套候选对象或 `null`。
  - `launch` 给出方式及带占位符的步骤。非激活 agy 的第一步走 `agyw exec`。
  - `reasons` 包含 `rule`、`fact`。`quota` 包含池名和各窗口的来源、时间、状态、预测与容量估计。
  - 排除项用公开字段标识组合，并附固定规则编号。文本模式也列首选、备选、命令和要紧的警告。
- 成功计算推荐（含无候选）并写入决策后退出 0。报告成功后也退出 0，包括报告已写入但刷新失败的情况。
- 参数、配置、存储失败或无效报告退出 2。stderr 为固定码，参数解析报错不回显输入原值。
- 时间统一用 UTC Z。wheel 包含 `opena2a.router` 和 `data/rules/recommend.toml`。Skill 从仓库安装。

- [ ] **步骤 1：写会失败的测试**
  - `test_recommend_and_report_roundtrip_without_external_calls`：在临时数据目录生成决策和两条起止读数。下一次推荐可见样本数，标签历史表无新增。只对 `recommend` 断言零外部调用，包括网络、服务和采集器。`report` 用 patch 替换采集器，以编造读数走通流程。
  - `test_report_refreshes_stale_quota_once`：分别检查 start、finish。`needs_refresh` 为真时各调用一次全来源采集，然后记录新读数。新鲜缓存不触发采集。
  - `test_report_cached_skips_refresh`：start 和 finish 在已有缓存过期时均使用 `--cached`。采集器未被调用。保留所读缓存和过期标记，结果仍写入。
  - `test_report_refresh_failure_warns_and_records_outcome`：采集器返回失败时退出 0，回执给出警告。结果照常入库，旧读数不计入容量估算。
  - `test_empty_route_has_reasons_and_is_persisted`：无候选仍关联 `route_id`，`report` 拒绝未知候选。
  - `test_freshness_is_independent_of_latest_source_attempt`：最近才刷新但观测已旧时，`recommend` 仍标 `stale`。stdout 和数据库均有固定原因。来源是否过期都不能触发 `recommend` 调用采集器。
  - `test_text_json_errors_and_db_only_show_placeholders`：测试 stdout、stderr 和 SQLite，私有 profile、来源账号、建议原文、任务路径、来源原始数据均不出现。
  - `test_report_exit_and_retry_contract`：无起始记录、跨 route ID 或错用 phase 参数退出 2，重复提交的成功回执对应原记录。
- [ ] **步骤 2：运行** `python -m unittest discover -s tests -p 'test_cli_recommend.py' -v`，预期失败。
- [ ] **步骤 3：实现** CLI 和 Skill。
  - 随附本机脚本，只执行调用方显式选择的 route 和候选。按 `launch_argv` 构造命令，从终端创建回执的 JSON 里只取句柄。错误只给固定码，不回显发给 Orca 的命令。
  - Skill 写清角色、一次推荐及确认选择的步骤。说明配套 worker、已有终端、无候选和异常报告怎么处理。
  - 写明派活前 `start`、结束后 `finish`，以及两阶段的默认刷新和 `--cached` 行为。
  - 将 Skill 连同脚本放到 `~/.agents/skills/opena2a/`。有需要的 Agent 从自己的 Skills 目录链接过去。
  - 异常沿用现有 Orca 上报方式。事件、交接、常驻监控和账号切换手册留到相应后续期。
- [ ] **步骤 4：复跑步骤 2 和全部验收命令**，预期通过。检查 wheel 包内有路由规则及模块。
- [ ] **步骤 5：首次实跑**。
  - 用私有配置和 P2 缓存实查三种角色。覆盖日常与入池 suborc、worker 和固定 rootorc。
  - 用已获准的目标 worktree 做一轮 agy 隔离 profile 派活及一次配套派活。检查两步 Orca 回执。
  - 用 `report` 记录派活前、完成后的池读数。验证来源缓存过期时默认采集一次，带 `--cached` 时跳过采集。
  - 新旧观测相同或窗口已换时，确认报告成功且该周期不计入估算。
  - 用编造的隔离库验证 Grok 缺日期、临期和过期三个分支。真实账号的到期日由 Human 确认后填。
- [ ] **步骤 6：验收实跑**。
  - 完成第十五节五项审查。记录热运行时间。
  - 验证推荐期间没有刷新或外部调用。核对同一次派活的两端读数。
  - 对私有区的文本、JSON 和按白名单查询的记录运行 `grep -Fic -f ~/.config/opena2a/private-markers.txt <输出文件>`。匹配数必须为 0。grep 退出 1 表示无匹配，退出 2 表示检查出错。
  - 实跑记录写到私有区 `report.md`。真实数值、命令原文和终端元数据只留在必要的本机证据里。
- [ ] **步骤 7：提交** `feat: expose local recommend and report commands and shared skill`。推送和 PR 由 rootorc 处理。

### 任务 21：审查后的修复（2026-11-20，rootorc 决定）

起因：只读审查（agy Opus 5.5 high，报告在私有区 `p3-recommend/review.md`）认为修完 I1、I2 才能合并。编号沿用审查报告。本任务的规则覆盖任务 16–20 里与之冲突的原文。

**必须修**
- **I1**：`expires` 早于今天的账号，不论哪个 Agent，一律硬排除，规则改名为 `R-subscription-expiry`。缺日期的警告和到期前 30 天的提醒，仍只针对 Grok。
- **I2**：
  - Skill 写明：写了 `report --phase start` 之后，启动失败或放弃时，必须写 `report --phase finish --status cancelled`。
  - 代码兜底：开始超过 `max_open_outcome_hours`（放进 `recommend.toml`，初值 24）还没收尾的记录，按"已放弃"处理，不再参与重叠比较，并警告 `open_outcome_stale:<placeholder>`。
  - `recommend` 在候选的 quota 证据里列出这个池还没收尾的记录数。

**日常档位（N6）**：日常 suborc 不再优先选档位更高的组合。在允许的档位里：先 Sol/Neon；再按 P1 的默认组合；然后按每个任务的成本从低到高；最后按稳定键。容量分组（D3、D10）仍然是第一排序键。

**一并修**
- **N1**：agy 激活证据已过期、账号又配了 `agyw_profile` 时，走 agyw 隔离启动。
- **N2**：容量质量为 `nearly_exhausted` 时，额度态度设为 `save`。
- **N3**：过期读数没有 `resets_at` 时，100% 不做硬排除，排序上按 `nearly_exhausted` 处理。
- **N4**：套餐在窗口表里找不到时，警告 `capacity_windows_unconfigured:<placeholder>`。
- **N7**：文本输出里，agyw 两步分行显示，`--command` 的内容单独一行。
- **N8**：Skill 把 agyw 路径拆成编号步骤：
  1. 不带 `--terminal` 运行脚本，拿到句柄；
  2. 写 `report --phase start`；
  3. 带 `--terminal <handle>` 再运行一次脚本。
  普通路径单独写。
- **N9**：脚本 import `opena2a` 失败时，打印固定错误码 `launch_opena2a_missing` 并退出 2，不打印 traceback；不再 import 私有函数。Skill 写明要用装了 opena2a 的那个 Python 运行。
- **N10**：`report` 先只读检查记录状态。已有同一阶段的记录，或者缺 start 时，不采集。
- **N11**：刷新阶段的任何异常都按 `refresh_failed` 处理，然后用缓存继续记录。
- **N12、N13**：Skill 和 README 写明两点：Linux 上需要 `orca-ide` 或 `ORCA_CLI_COMMAND`；激活核对只看缓存，要确认身份，就用不带 `--cached` 的 start，或者先手动刷新。
- **N15**：重叠查询的下限，改为参与计算的已完成记录中最早的 `started_at` 减去 `max_age`。
- **安装方式**〔rootorc 补〕：把 Skill 用符号链接装到 `~/.agents/skills/opena2a`，指向仓库里的 `skills/opena2a`，这样仓库里的修改会直接生效。现在那份复制品要先移进回收站（`trash`），再建链接。

**复核后补两条**〔17:05，依据修复后的真实缓存〕：修复后的日常首选落在 <agy-pro> 的 gemini 池上，可它的周额度已过八成，而且是 Human 自己在用的池；<agy-ultra> 上同一个组合只排在备选第一。原因是两边容量都未知，其他条件全部打平，最后按稳定键排序。
- **D11**：容量分组、角色偏好、默认、成本都相同时，限制窗口剩余百分比多的排前面，然后才比稳定键。这只用来打破平局，不跨池比较容量。
- **D12**：私有 `accounts.toml` 的账号可以写 `reserved_pools = ["<pool>", ...]`，表示这些池留给 Human 交互使用。
  - 这些池照样可选，但在同一容量分组里排到最后，理由写 `human_reserved_pool`。
  - 示例文件里写一行注释掉的示例。
- 测试：`test_tie_prefers_more_remaining_percent`、`test_reserved_pool_ranks_last_in_group`。
- 验收：在真实缓存上，日常首选不落在 rootorc 标为保留的池上（除非只剩它可用）。

**推后**
- N14（把预计作废量换算成任务数）归 P4 的额度态度。
- P1（没有"已核实的认证失效"）留到来源能给出明确的认证失败码时再接。
- P2（Orca 的终端元数据里会出现真实 profile 名）记进第十五节风险 4。长期做法是让 agyw 从文件或环境变量读取 profile。
- N5：代码的行为是对的。在 D3 里补一句：容量分组排在角色优先级之前。

**测试**
- `test_expired_non_grok_account_is_excluded`
- `test_open_start_older_than_limit_stops_blocking_samples`
- `test_daily_prefers_default_and_cheaper_over_higher_tier`
- `test_stale_agy_identity_with_profile_uses_agyw`
- `test_nearly_exhausted_sets_save_posture`
- `test_stale_full_without_reset_ranks_nearly_exhausted`
- `test_unconfigured_plan_windows_warns`
- `test_report_skips_refresh_for_duplicate_or_missing_start`
- `test_report_any_refresh_error_still_records`
- `test_launch_script_reports_missing_package_without_traceback`

**验收**
- 全部测试、`check_package`、`privacy_scan --all` 通过。
- 在真实缓存上用 `--json` 查一次日常 suborc，主荐不再是 max 或 xhigh 档。
- Skill 已改为符号链接安装。
- 结果补进 `report.md`。

### 任务 22：合并后的跟进（2026-11-20，rootorc 决定）

起因：P3 修复的复审（`review.md` 的"复审（任务 21）"一节）。P3 已于 `e29376b` 合并。

- **R6**：排序的第一键仍是"已知不够做一次"，这一组排最后。第二键改为"是否保留池"：保留池排在所有能用的非保留池之后，然后才按容量分组。原来的做法是：一个池攒到样本以后，"容量已知"会压过保留，保留池又排回前面。
- **R4**：`tracked = false` 的账号不报 `capacity_windows_unconfigured`。
- **R1**：
  - rootorc 已用 `uv tool install -e` 把 `opena2a` 装成全局命令，可编辑安装，指向主仓库。
  - `skills/opena2a/scripts/launch_route.py` import 不到 `opena2a` 时，先找到脚本的真实路径（它通过符号链接指向仓库里的 Skill），把仓库根目录加进 `sys.path` 再试一次；还是不行，才报 `launch_opena2a_missing`。
  - Skill 写明：`recommend` 和 `report` 用全局 `opena2a` 命令；脚本用任意 Python 3.11 以上版本都能运行。
- **记录**：R3（N3 只处理正好 100% 的读数）和 R5（刷新出异常时，部分已经刷新的窗口也会被标记）影响很小，不改，写进第十八节。
- 测试：`test_reserved_pool_ranks_after_usable_unreserved_even_with_samples`、`test_untracked_account_has_no_window_warning`、`test_launch_script_falls_back_to_repo_root`。

## 十八、P3 的取舍

- 独立保存激活身份。P2 来源最新时间、池观测时间和账号激活时间各有自己的状态。仅从 `quota_observations` 推断激活，可能错选批量观测到的非激活账号。
- 复用 P1 的目录、禁用继承、默认和分档。复用 P2 的额度、重置卡和预测算法。P3 增加起止差和选择规则。
- 池容量估算还能做多少同类派活。解释要体现任务工作量不同，以及池用量可能来自未记录的会话。速度、会话订阅归属和 token 留到 P7。实际成本留到 P8。
- route ID 随机生成。时间用 UTC 秒精度。结果有唯一键，观测字段用 JSON 白名单。
- 每个窗口保留起止证据。读取时排除后来发现的重叠。`recommend` 用同一次时钟读数计算输出时间和到期提醒，避免跨过午夜时口径不一致。

### rootorc 的决定（2026-11-20）

D1–D7 采用方案 A。D8 是新增决定。角色、用途限制、worker 顺序、过期过滤和隐私规则继续生效。

| 决策 | 已采用的做法 | 考虑过的其他方案 | 理由 |
|---|---|---|---|
| D1 冷启动和容量估计（已定，rootorc 2026-11-20） | A。缺样本时显示未知。按账号、池和周期取最近 30 天的样本。满 3 个有效样本后取中位数。 | B。为各账号池配置单次任务用量的先验值，标 `configured_estimate`。有实测后再覆盖。 | 避免把缺证据但剩余百分比高的小池当成大池。 |
| D2 P7 前处理并发（已定，rootorc 2026-11-20） | A。排除已知重叠。其余有效样本标 `shared_pool_unattributed`。 | B。按任务数平摊重叠增量，标低置信度。C。只采 Human 明确确认池独占的结果。 | 池读数无法支持平摊。逐次确认独占会使日常采样困难。 |
| D3 陈旧或未知证据的排序（已定，rootorc 2026-11-20） | A。容量分组排在角色优先级之前（任务 21 补注）。同一角色优先级内，已知够做一次的候选按任务数降序。其次是容量未知，最后是已知不够一次。全未知时按角色偏好和稳定键。激活身份已旧时由调用方核对后派活。 | B。把容量未知和已知吃紧的候选并列展示，由调用方选择。 | 默认有可执行的顺序，调用方也看得到证据缺口。新鲜额度撞限和缺激活证据的 Codex/Grok 仍硬过滤。 |
| D4 额度态度与弱模型提示（已定，rootorc 2026-11-20） | A。批准可调阈值初值。容量小于 1 时省着用。猛蹬要求容量至少为 3，还须满足任一条件：限制窗口在 2 小时内重置，或有至少两张有效重置卡。容量足够的弱模型列入提示。 | B。P3 只判已知的紧张事实。猛蹬和弱模型提前由调用方看证据决定。 | `lasts_to_reset` 的预计作废量可除以同窗口的每任务增量，换算成任务数。预测只作提示。猛蹬依赖独立的容量、窗口或卡的证据。 |
| D5 到期日期和提醒（已定，rootorc 2026-11-20） | A。`expires` 是最后可用日。本地次日零点起排除。到期前 30 天开始提醒。缺日期时给警告，仍允许推荐。 | B。`expires` 是第一天不可用，当日零点起排除。提前 7 天提醒。 | 与 P2 的 30 天提醒一致，符合「到期后」的日历语义。约在 2026-12-20 到期的账号由 Human 确认。 |
| D6 启动模板与未验证方式（已定，rootorc 2026-11-20） | A。同一 Skill 按占位符读取私有配置，调用本机 `launch_argv`。执行前确认启动路径已验证。未验证时给人工核对条目。 | B。增加独立的本机 `opena2a launch` 入口，由调用方显式运行。 | P3 保持两个新增 CLI 命令。隔离 agy 可按模板启动。Grok/DSH 的 Orca 启动形式由验收主机验证后再确认可用。 |
| D7 超高模用途池降级（已定，rootorc 2026-11-20） | A。超高档全部不可用时，给出空主荐、排除理由和降档提示。由调用方决定是否降档。 | B。把其他条件合格的高档组合列入普通备选，标明能力降级。 | 入池代表明确的能力需求。调用方可根据理由等额度重置、拆任务或降低需求。 |
| D8 报告时刷新缓存（已定，rootorc 2026-11-20） | `report` 的 start 和 finish 都检查 P2 `needs_refresh`。为真时先跑一次全来源采集，再取读数。`--cached` 跳过采集。刷新失败时仍写结果并加警告，受影响周期排除出样本。`recommend` 只读额度缓存。 | 继续让 `report` 仅读缓存。 | P4 常驻采集上线前，缓存经常超过 10 分钟。刷新能让起止读数有机会形成有效样本，达到 D1 的门槛。 |
| D9 过期读数是下限（已定，rootorc 2026-11-20 16:30，依据 P3 实跑） | 同一窗口内已用百分比只增不减，所以过期读数是当前用量的下限。`resets_at` 晚于 `now` 时，过期的 100% 仍按撞限硬过滤，标 `stale_exhausted`。过期读数照旧不能证明还有余量，也不能作为猛蹬的证据。 | 原规则：过期的 100% 只标旧、不排除。实跑中，月池已满、要 4 天后才重置的 Cursor 被选成了配套 worker。 | 例外：Codex 用重置卡、或者服务方提前重置时，`resets_at` 会变。下次采集会纠正。 |
| D10 容量未知但剩得很少（已定，rootorc 2026-11-20 16:30，依据 P3 实跑） | 容量未知（样本不够）、而新鲜或过期读数剩余不到 `min_unknown_remaining_points`（初值 5）个百分点时，排序上按"已知不够做一次"处理，不当作"未知"。标 `nearly_exhausted`。阈值放 `recommend.toml`。 | 原规则（D3）：容量未知时只看角色偏好。实跑中周额度只剩 1% 的 Grok 会被排第一。 | 这仍是跨池的粗略判断，只用来防止明显不能用的池排在前面。样本攒够以后，以容量估计为准。 |

## 十九、P3 自查记录

- **覆盖**。任务 16 对接 P2 激活身份和账号配置。任务 17 实现 0010 §6、§8.1、§8.3 与 §11 中适用本期的角色、模型规则、前提、到期与 Human 建议。任务 18 实现 §8.2 池容量和 §9 决策、反馈。任务 19 将 P2 的预测带到 §8.2 的额度态度，并落实 §8.5 的调用边界。任务 20 对齐 §9 输出和 §13 共享 Skill。
- **接口一致**。`Account.expires` 沿用 P2，新增 `agyw_profile`。激活来源事实由任务 16 入库，任务 19 消费。结果通过 `route_id` 与 `candidate_id` 回到实际选择，池容量按账号、池和周期的起止观测计算，预测仍走任务 15 的签名。
- **证据**。每项实现任务有测试名、断言、运行命令与提交点。实机场景由第十五节和任务 20 验收。第十八节记录 D1–D8 的批准结果。Grok 到期账号仍待 Human 确认。本节记录计划自查，执行结果由后续实现者在私有区记录。

## 二十、P4 常驻服务与告警：全局约束

P4 交付本机单实例的 systemd 用户服务、定时额度采集、心跳、事件检测和投递梯子。范围见第一节、0010 §5.2、§7.3、§8.2、§10.1、§10.4、§10.6，以及 JAR-34、JAR-35（报错与空转）、JAR-36（事件与投递）、JAR-43。

- 服务在 Orca 会话之外运行。Orca 暂不可用时仍写心跳，并记录组件降级。
- 采集和判定复用 P2 的五个来源、来源优先级和 10 分钟新鲜度。Orca 证实没有活跃 Agent 会话时，后台采集间隔放宽到 60 分钟。P3 的决策、报告、容量和到期规则继续生效。
- 事件分为自动处理、上报 rootorc、只有 Human 能处理。自动处理限于采集、判定、去重和失效清理。P5 手册对应的撞限和认证异常在本期上报 rootorc。权限确认仍须由有权的人处理。重置卡由 Human 使用。
- 已核实的账号级事件通知所有受影响的 rootorc。会话级事件只通知该会话所属的 rootorc。身份和归属以 A-O Registry 与 Orca 当前 Run 为准。
- 采集沿用第八节的只读命令、参数及文件边界。新增 Orca 观察允许读 Registry、Run、邮件状态、worker 和终端。任务 26 单独列出投递写操作。
- 读屏仅匹配固定提示模式。终端原文、邮件原文、来源身份、真实 profile 和绝对路径不得进入日志、SQLite、通知或夹具。
- 日志和 SQLite 的身份字段只接受占位符。本机内部使用服务生成的事件编号和不可逆关联键。额度、时间、固定状态码沿用第八节口径。
- systemd 单元和 `--once` 由实现者验收。只有 rootorc 向 Human 确认后，才运行 `systemctl --user enable --now opena2a.service`。
- 自动切换账号、认证修复、发“继续”、a2aops 和事件操作手册归 P5。备份与交接归 P6。会话统计、七天速度基线和完整订阅归属归 P7。MCP 归 P9。
- Python ≥3.11，零新增 Python 运行时依赖。新增测试使用编造数据。实跑只写固定状态、耗时和计数到私有目录 `data_dir()/dogfood/p4-daemon/`。
- 第二十五节记录 rootorc 的 D13–D19 决定。长期 Human 通知渠道待 Human 确定。

## 二十一、P4 审查重点

1. **有停止信号但缺完成信号**。Orca 给协调者发了 `escalation`，`stopReason=finished`。该值只表示回合结束。以同一 Dispatch 缺 `worker_done` 和 agy 的 `Individual quota reached ... Resets in ...` 固定标记确认撞限。终端已回收时保留“结束未报告、原因未知”。检查迟到的 `worker_done` 能关闭事件。
2. **健康会话等人回答**。识别目录信任、工作区外读取和命令执行确认。核对 `worker-show` 的 `waitingOnHuman` 及版本化的 `observation.agentWait`。提示被处理后应结束等待事件。验证没有向 worker 写入任何响应。
3. **Codex 开工慢**。用仍在输出或已有进度的 `start_unknown` / `turn_start_unobserved` 验证零故障告警。相同状态下，缺进度证据应保留未知。检查旧进度和新进度按同一 Dispatch 区分。
4. **401 与空闲**。agy 401、明确认证失败、暂时不可用分别核对。用明确空闲和活跃两类样本验证 15 分钟边界。Orca 不可达、终端读不到、状态欠缺时不能计为空闲或 tab 消失。
5. **投递在后台任务时卡住**。复现 JAR-43 的信箱入队与未处理状态。用测试替身覆盖 15 分钟后终端提醒、仍无回应、账号级多收件人和单一会话归属。在获准的测试目标上核对逐收件人回执、Human 私有告警文件和图形通知。
6. **常驻服务与 P2/P3 并用**。验证没有 `ORCA_CLI_COMMAND` 的 systemd 环境、v4 副本迁移、同一观测重刷、报表同时刷新、删除首批旧数据、一个来源超时和服务重启。核对有活跃会话、无活跃会话和 Orca 状态未知时的采集间隔。首跑按来源记录峰值耗时和联网次数。核对心跳以及未完成投递状态。
7. **隐私边界**。用编造的邮箱、路径、凭证片段、提示正文和伪造指令作为负例。对 stdout、stderr、日志、通知正文和白名单导出的新表扫描，命中数为 0。

## 二十二、P4 文件结构

| 文件 | 职责 |
|---|---|
| `opena2a/runner.py`、`opena2a/quota/collect.py` | 共用 Orca 路径解析、只读命令执行和 P2 采集入口 |
| `opena2a/store.py`、`opena2a/quota/retention.py`、`opena2a/cli_recommend.py` | 迁移 5、重复观测、保留策略和 `report` 本次取证 |
| `opena2a/daemon/orca.py`、`opena2a/directory.py` | 读取当前 Runtime 与 Registry，过滤 Orca 状态，核对会话和 rootorc 归属 |
| `opena2a/daemon/events.py`、`opena2a/daemon/delivery.py`、`opena2a/store.py` | 固定模式、事件分级、迁移 6、收件人状态与投递 |
| `opena2a/router/recommend.py` | 窗口预计作废任务数，沿用 P3 的 CLI 现算 |
| `opena2a/daemon/__init__.py`、`opena2a/daemon/service.py`、`opena2a/cli_daemon.py`、`opena2a/__main__.py` | 调度、单实例、心跳、前台运行、健康检查与投递回执 |
| `opena2a/data/rules/quota.toml`、`opena2a/quota/forecast.py`、`opena2a/data/rules/daemon.toml`、`opena2a/data/systemd/opena2a.service`、`pyproject.toml` | 额度采集间隔、服务阈值、通知配置、systemd 用户单元与 wheel 包装 |
| `skills/opena2a/SKILL.md`、`README.md`、`README.zh-CN.md` | rootorc 回合检查、安装、启用审批、停用和卸载 |
| `tests/test_daemon_*.py`、`tests/test_quota_*.py`、`tests/test_router_recommend.py`、`tests/test_cli_recommend.py`、`tests/test_store.py`、`tests/check_package.py` | 编造夹具、回归、CLI 和打包验收 |

## 二十三、P4 任务

每个任务先执行本任务的命令验证新增断言会失败。实现后用同一命令复跑，预期通过，再提交。任务 29 跑全量验收。

### 任务 23：Orca 可执行文件、只读观察与归属

**文件**。修改 `opena2a/runner.py`、`opena2a/quota/collect.py`、`opena2a/directory.py`、`tests/test_quota_collect.py`。新建 `opena2a/daemon/__init__.py`、`opena2a/daemon/orca.py`、`tests/test_daemon_orca.py`。

**接口**

- `runner.resolve_orca() -> str | None` 返回已校验的可执行文件。保留 `quota.collect.orca_command() -> list[str] | None` 的 argv 合同。
- `observe_runtime(registry_config, *, runner, now) -> RuntimeSnapshot` 产出范围、完整性、结构化 worker/Run/终端状态和匿名目标键。真实目标句柄只在本轮内存传给适配器。快照区分有 live worker 或 Agent 终端、已证实都没有、未知。
- `recipients_for(event, snapshot, *, active_accounts) -> tuple[Recipient, ...]` 按 scope 找当前在任 rootorc。账号级事件仅读 P2 核实过的激活账号。返回受影响的唯一 canonical 身份集合，由投递器发送前重验。

**测试**

- `test_resolves_orca_ide_in_user_install_without_login_path`：未设环境覆盖，PATH 不含 Orca，仍可找到用户安装目录的 `orca-ide`。
- `test_override_is_authoritative_and_linux_never_uses_gnome_orca`：未知覆盖给固定错误。拒绝 Linux 下的裸 `orca` 和 GNOME 系统路径。
- `test_observation_uses_non_consuming_mail_and_exact_local_dispatch`：跨页查询同一已配置 Runtime。只用 `inbox` 或 `check --peek`。投影丢弃草稿、自由文本及非白名单字段。
- `test_partial_or_replaced_runtime_cannot_prove_absence_or_route`：缺页、运行时 ID 已变和终端实例已换都中止该范围的判断或发送。
- `test_runtime_distinguishes_empty_live_and_unknown`：任一 live worker 或 Agent 终端算有活跃会话。成功完整查询均为空才算无活跃会话。超时或缺页保留未知。
- `test_account_fanout_uses_verified_p2_active_identity`：两项目确实使用已核实的激活账号时各得一封。账号快照已旧或启动方式不明时无法证明账号归属。
- `test_isolated_agyw_alert_routes_only_to_its_session_owner`：隔离 agyw 即使和全局激活账号的 Agent 类型相同，也只通知会话所属 rootorc。

**实现**

- N-3 在现有代码只覆盖了 `shutil.which('orca-ide')`。本期共用解析顺序为显式 `ORCA_CLI_COMMAND`、PATH 的 `orca-ide`、Orca 用户安装目录的 `orca-ide`（默认 `~/.config/orca/cli/bin/orca-ide`）。显式配置失效时返回 `orca_cli_missing`。保留 macOS 和 Windows 的原有回落规则。
- 用 `worker-list --full --json` 遍历已配置范围及游标，用 `worker-show --dispatch <id> --full --json` 读取可疑 Dispatch。用 `agent list --json`、当前终端清单和 `terminal show` 核对 Agent 终端的存在性。用非消费邮件查询关联 `escalation`、`worker_done` 和 Dispatch。
- 复用 `directory.read_directory` 的 Registry 范围及 Project/Run 投影。投递前按 Registry-first 规则核对 Runtime、工作区和终端实例。缺配置、过期、归属冲突或校验失败时记录固定原因码。
- 服务从 `config_dir()/daemon.toml` 读取私有配置。配置指定现有 Registry 目录配置文件和 Orca 环境。
- 默认 HOME 已被当前实例的结构化证据确认时，才采用 P2 的新鲜激活身份。账号级的生效范围按账号及可识别的池判定。隔离 agyw 与账号归属未知的会话只作会话级告警。会话账号关联留到 P7。服务不新增手工绑定表。
- 只对需要判别的目标调用 `terminal read --terminal <handle> --screen --limit <n> --json`。优先渲染屏幕，缺渲染用同一 Dispatch 范围内的有界新输出。只向事件层传匹配码、可核验时间和进度信号。
- 新增 Orca 观察限制为每条 5 秒、屏幕最多 80 行及 64 KiB。读取每轮有总预算，按游标轮转。超时、截断和 schema 未知标为不完整。复用 runner 的 DEVNULL、无 shell 和固定错误码。

**验证**。运行 `python -m unittest discover -s tests -p 'test_daemon_orca.py' -v` 和 `python -m unittest discover -s tests -p 'test_quota_collect.py' -v`。

**提交**。`feat: resolve the Orca CLI and observe scoped runtime state`。

### 任务 24：额度观测去重与保留策略（N-8）

**文件**。修改 `opena2a/store.py`、`opena2a/quota/collect.py`、`opena2a/cli_recommend.py`、`tests/test_store.py`、`tests/test_quota_collect.py`、`tests/test_cli_recommend.py`。新建 `opena2a/quota/retention.py`、`tests/test_quota_retention.py`。

**接口**

- 迁移 5 清理 v4 既有的完全重复观测并加去重查询索引。保持数据库路径和权限规则。
- `CollectResult` 加一个有默认值的本轮读数键集合，键为 `(source, account, pool, period, observed_at, resets_at, used_percent)`。`statuses`、`counts`、`warnings` 保持原有合同。
- `prune_quota_history(conn, *, accounts, now, retention_days, forecast_lookback_hours) -> PruneResult` 返回删除计数。按 D14 默认保留 45 天。

**测试**

- `test_migration_5_collapses_identical_rows_and_preserves_v4_routes`：旧观测重复项收敛为一条。决策、结果、来源状态和最新读数仍可读。
- `test_concurrent_replays_keep_one_observation_and_both_runs`：同一来源、账号、池、周期、观测时间、重置时间和已用点数完全相同，只写一条读数。两个来源尝试仍各有一条运行记录。用量相同但时间更新时写新样本。
- `test_pruning_preserves_latest_stale_and_forecast_evidence`：保留语义上的最新读数、来源状态、激活快照和有效重置卡。缺配置时跳过清理。超期历史被删，近期预测样本完整。
- `test_report_uses_collector_receipt_for_deduplicated_rows`：成功重见同一观测不被标为刷新失败，也不改原观测时间。其他进程入库的行不能凭 run ID 或相同观测时间算成本轮成功。
- `test_pruning_and_report_can_share_wal_database`：清理时并发的读取和报告可以完成，前后证据与外键一致。

**实现**

- 观测去重包含来源和 `observed_at`。保留同值的新观测用于预测的平稳区间。迁移留最新的完全重复行。对不同来源或时间相同但值不同的读数沿用已有来源优先级。
- 在每个来源的短写事务中先插 `quota_runs`，再做观测去重、重置卡与激活快照写入。用 `BEGIN IMMEDIATE` 将相同观测的检查和插入串行化。外部调用在事务之外。
- 返回本轮成功解析的读数键。P3 `report` 用它核对最新读数，保留第十八节 D8 对失败来源的标记。新添读数键只能证明读到过该观测，预测和起止差仍按原时间校验。
- 每天清理一次。先按观测时间删超期子记录，再删超期且无保留用途的运行。保留每来源最新状态、每个已配置账号池周期当前会读到的最新项、重置卡的有效到期证据和最近一次激活快照。只清缓存采集历史。决策、结果和 P1 目录不参与清理。
- 清理窗口至少覆盖 P2 预测回看范围。保留有活跃证据的旧读数按原算法显示 `stale`。分批提交，不在服务循环里运行 `VACUUM`。

**验证**。运行 `python -m unittest discover -s tests -p 'test_quota_*.py' -v`、`python -m unittest discover -s tests -p 'test_store.py' -v` 和 `python -m unittest discover -s tests -p 'test_cli_recommend.py' -v`。

**提交**。`feat: deduplicate quota observations and prune collection history`。

### 任务 25：事件检测、分级与恢复

**文件**。新建 `opena2a/daemon/events.py`、`tests/test_daemon_events.py`。修改 `opena2a/daemon/orca.py`、`opena2a/store.py`、`tests/test_store.py`。

**接口**

- `detect_events(conn, snapshot, quota_rows, *, now, rules) -> list[Event]` 更新事件并返回待路由事件。事件含编号、固定代码、处理级别、账号或会话范围、证据种类、首次和最近观察时间。
- 迁移 6 新增 `daemon_events` 与 `daemon_deliveries`。按事件、收件人生成唯一投递行。记录每级的时间与回执状态。该结构由任务 26 使用。
- `prune_closed_events(conn, *, now, retention_days) -> int` 删除过期且已收尾的事件与对应投递行。

**测试**

- `test_finished_without_done_and_agy_quota_marker_reports_limit`：在同一 Dispatch 用 `escalation`、`stopReason=finished` 和 agy 固定文本发现撞限。无文本时报告原因未知。有 `worker_done` 时不产生同类结束告警。
- `test_confirmation_wait_covers_trust_external_read_and_command`：三类固定提示和结构化 wait 都能触发。缺字段为未知。识别到等待就抑制启动和空转告警。
- `test_codex_start_unknown_with_progress_does_not_alert_stuck`：新进度、工具活动或转为 running 可解除启动观察。启动后先观察 10 分钟。之后连续两次未发现可靠进度时只上报启动未证实。
- `test_agy_401_and_explicit_auth_failure_have_safe_scope`：agy 401 和明确认证失败分别建事件。日志中引用的 401 和其他域的 401 无触发。通用工具失败只降级。隔离 agyw 的失败保持会话级。P4 的认证事件只用于提醒。
- `test_idle_requires_positive_evidence_for_over_fifteen_minutes`：正好 15 分钟无告警。连续可确认空闲并超过 15 分钟则上报。忙碌、提示等待和未知状态会打断计时。
- `test_tab_loss_requires_complete_repeated_observations`：已登记的应在场终端在同 Runtime 连续缺失才上报。正常关闭或任务完成时收尾。Orca 断连时缺失只算未知。
- `test_event_lifecycle_survives_restart_without_copying_screen_or_mail`：反复观察只更新现有事件。恢复后关闭。下一独立事件另获编号。日志和数据库中找不到夹具原文、账号身份、Orca 句柄和令牌。
- `test_closed_event_retention_keeps_active_delivery`：只清除超过保留期且所有投递都已收尾的已关闭事件。
- `test_severity_distinguishes_reset_recovery_rootorc_and_human`：已确认重置自动关闭旧窗口事件。撞限按现有账号证据上报 rootorc。使用重置卡的人工事项标为 Human 处理。

**实现**

- 将提示词按 Agent 和支持的输出版本维护。匹配 agy 限额句型、401/认证失败及三类确认提示。用位置、Agent 和当前回合的结构化状态缩小匹配范围。只提取固定代码。可解析重置时间时只保留规整的时间值。
- 终端文本只在内存参与匹配。对可信 Dispatch/终端实例等标识作带本机私有密钥的不可逆映射。密钥文件 0600。数据库中不得写回原始关联字段。Agent 的文本与草稿都不作为指令执行。
- 同一事件按范围及生命周期去重。账号撞限按账号、池、重置窗口合并。会话提示按当前实例及等待周期合并。重置或账号明确恢复时关闭对应账号事件。会话明确恢复或收到迟到的 `worker_done` 时关闭对应会话事件。单次读屏失败不解除事件。
- 只有新鲜、归属可核验的额度达到 100% 或可核验的来源账号错误才支持账号级告警。按 D17，隔离 agyw 与其他孤立的终端报错按会话上报。停止回合的症状与已核验账号级证据指向同一事件时合并提醒。按 D19，认证提醒不进入推荐硬过滤。
- 空转、卡住和 tab 消失参考持续的结构化进度与运行状态。没有可靠进度来源时，上报可核验的现象。重复工具模式只使用 Orca 已有的结构化签名或固定代码。留待 P7 的统计不得由读屏文本推断。

**验证**。运行 `python -m unittest discover -s tests -p 'test_daemon_*.py' -v` 和 `python -m unittest discover -s tests -p 'test_store.py' -v`。

**提交**。`feat: detect and persist scoped runtime alerts`。

### 任务 26：Orca 邮件、终端提醒与 Human 通知

**文件**。新建 `opena2a/daemon/delivery.py`、`tests/test_daemon_delivery.py`。修改 `opena2a/daemon/orca.py`、`opena2a/daemon/events.py`。CLI 在任务 28 接线。

**接口**

- `advance_delivery(conn, event, recipients, *, now, transport, dry_run=False) -> DeliveryResult` 推进逐收件人投递。传输提供邮件发送、只读状态查询、终端提醒和可替换的 Human 通道。
- `ack_delivery(conn, receipt_id, *, now) -> AckResult` 只收服务生成的回执号。只确认该收件人已看到事件，重复确认幂等。
- 私有配置 `config_dir()/daemon.toml` 的 `human_channel` 初始支持 `auto`（默认）和 `file`。两者均写 Human 告警文件。`auto` 在有图形会话时追加 `notify-send`。后续可增补 Human 选定的通道。

**测试**

- `test_mail_acceptance_is_not_delivery_and_nudge_waits_past_fifteen_minutes`：入队回执并不终止梯子。超过 15 分钟且未确认时才提醒一次。收件人确认后停止该收件人的梯子。
- `test_unacknowledged_or_unreachable_escalates_to_human`：终端提交后超过 15 分钟仍无回执时写 Human 告警文件。新鲜验证确认 rootorc 无可用端点时直接写。邮件入队或终端提交本身均不会停止梯子。
- `test_human_channel_auto_writes_private_file_and_adds_graphical_notice`：无图形环境时只写私有文件。有 `DISPLAY` 或 `WAYLAND_DISPLAY` 时也尝试 `notify-send`。桌面提交失败只记录固定状态，已写告警仍可查看。
- `test_human_file_channel_is_configurable_private_and_idempotent`：显式 `file` 跳过桌面通知。告警文件权限为 0600，只含固定代码、事件号、UTC 时间和占位符。进程重启后同一事件仍只写一条。写入失败时投递仍待处理。
- `test_account_recipients_advance_independently_and_human_notice_is_coalesced`：两个 rootorc 的投递状态互不影响。同一事件需要通知 Human 时合并为一次。
- `test_restart_late_ack_and_ambiguous_send_prevent_duplicate_input`：进程重启沿用投递时钟。迟到确认可停止下一跳。未知终端提交结果不会触发第二次输入。
- `test_dry_run_publishes_no_messages_and_uncertain_target_gets_no_input`：演练不发邮件、不写 Human 告警文件、不弹窗。终端换绑、shell、确认菜单、未提交草稿或当前终端不可核验时均无输入。

**实现**

- 第一跳用 `orca orchestration send --type escalation --to <verified-mailbox>`。内容仅含固定标题、事件编号、匿名范围和回执号。优先用已核实的 rootorc Run 邮箱。保存首试时间、入队状态和匿名关联键。禁止消费 rootorc 的邮件。
- 第二跳在第一跳超过 15 分钟且该收件人仍未明确回执时进行。rootorc 用任务 28 的 `opena2a daemon --ack <receipt-id>` 确认看到事件。每次重验 Registry 归属和当前终端。用固定的一行事件提醒和同一回执号。发送面须先验证为当前 Agent 输入区。
- 终端提醒是 0010 §10.6 的窄例外。按当前 Orca 版本核验 composer 提交通道，再对获准的测试端点验收。老版仅能向 PTY 写字节、提示正待确认或存在草稿时跳过输入，记录原因并进入 Human 通知条件。提醒不能包含 shell 命令、确认答复或“继续”。
- 终端提醒后超过 15 分钟仍无明确回执时走第三跳。终端已接受提交与收件人已看到分别记录。rootorc 无端点时可直接写 Human 告警。第一跳逾时且终端提醒无法安全尝试时也写。只有 Human 能处理的事项仍交所属 rootorc 接力，断路时由服务通知 Human。
- 默认写入 `data_dir()/human-alerts.jsonl`。目录用 0700，文件用 0600。以事件号去重，在服务锁下原子更新。文件只写事件号、固定代码、UTC 时间和占位符。写入成功只记为告警已记录。
- `auto` 检查服务环境中的 `DISPLAY` 或 `WAYLAND_DISPLAY`。有任一变量时追加一次 `notify-send`。命令只传固定标题和事件号。工具缺失、D-Bus 不可达或提交失败均记录固定状态。长期通知渠道由 Human 决定。
- 在发送前短事务认领一跳，发送后记录结果。可复用 Orca 请求 ID 时按同一请求恢复。进程重启遇到不确定提交，先查回执及事件编号。无法核验时保留未知并进入超时升级。日志只写固定的状态码。每轮发送前重读事件和回执。

**验证**。运行 `python -m unittest discover -s tests -p 'test_daemon_delivery.py' -v`。

**提交**。`feat: deliver runtime alerts through Orca and Human fallback`。

### 任务 27：预计作废量换算成任务数（N14）

**文件**。修改 `opena2a/router/recommend.py`、`opena2a/cli_recommend.py`、`opena2a/daemon/events.py`、`tests/test_router_recommend.py`、`tests/test_cli_recommend.py`、`tests/test_daemon_events.py`。

**接口**

- `WindowEvidence` 给文本和 JSON 增加 `unused_tasks_at_reset: float | None`。JSON 保留原有 `forecast.unused_at_reset`、`median_points`、`sample_count` 和窗口身份。
- 按 D18，`recommend` 继续由 CLI 现算。服务维护额度事实。每次调用生成独立 `route_id` 并记录一次决策。

**测试**

- `test_unused_tasks_uses_same_account_pool_period_median`：周窗口预计剩 18 个点、周窗口每任务 6 个点时显示约 3 个任务。5h 窗口中位数不参与。
- `test_unused_tasks_is_unknown_without_comparable_fresh_evidence`：少于 D1 所需样本、并发污染、读数已旧或已重置、预测不足且无剩余估计时返回空。
- `test_unused_tasks_does_not_change_posture_or_order`：排序与 D4 猛蹬条件完全由原证据决定。换算为 0 时显示 0。
- `test_unused_quota_notice_deduplicates_by_reset_window`：同账号、池、周期与重置时间只提示一次。缺可靠预测时不生成预计作废提示。
- `test_recommend_renders_unused_tasks_and_persists_new_route`：文本和 JSON 提示可读，决策可供 `report` 查回。CLI 没有外部调用。
- `test_runtime_auth_alert_does_not_hard_filter_recommendation`：新增认证类告警只作运维提醒，现有 P3 推荐过滤不因此改变。

**实现**

- 使用同一账号、池、周期的 P3 有效起止差。直接复用 `WindowCapacity.median_points` 与样本数。
- 当前窗口有 `lasts_to_reset` 预测、剩余点数和正中位数时，按“预计剩余点数 ÷ 每任务中位点数”计算。保留实数，文本标“约”。周和 5h 分别显示，不跨窗口求和。
- 保留 D1、D2、D4、D9、D10 的门槛。说明任务工作量及共享池带来的局限。
- 为服务暴露同一窗口证据。D4 给出 `limiting_reset_near` 且预计作废点数为正时，事件层向受影响的 rootorc 提示距重置多久、会剩多少，以及任务数是否可估。按重置窗口去重。并行度由 rootorc 决定。

**验证**。运行 `python -m unittest discover -s tests -p 'test_router_recommend.py' -v`、`python -m unittest discover -s tests -p 'test_cli_recommend.py' -v` 和 `python -m unittest discover -s tests -p 'test_daemon_events.py' -v`。

**提交**。`feat: estimate tasks in quota expected to expire unused`。

### 任务 28：调度、前台运行与健康检查

**文件**。新建 `opena2a/daemon/service.py`、`opena2a/cli_daemon.py`、`opena2a/data/rules/daemon.toml`、`tests/test_daemon_service.py`、`tests/test_daemon_cli.py`。修改 `opena2a/__main__.py`、`opena2a/cli_quota.py`、`opena2a/cli_recommend.py`、`opena2a/data/rules/quota.toml`、`opena2a/quota/forecast.py`、`tests/test_quota_forecast.py`。

**接口**

- `opena2a daemon` 前台循环，由 systemd 托管。
- `opena2a daemon --once [--dry-run]` 跑一轮调度。演练模式仍采集和判定，只记录模拟投递结果。实跑演练使用隔离数据库。
- `opena2a daemon --health [--json]` 只读心跳和最近组件状态。成功退出 0。未启动、仅有单次记录或心跳过期退出 1。参数和无法读取状态等错误退出 2。
- `opena2a daemon --ack <receipt-id>` 明确确认该收件人已看到该条告警。按任务 26 的回执接口写入。
- `QuotaRules.max_age_minutes` 继续从 `quota.toml` 读 10 分钟，供新鲜度和常态调度使用。同一文件新增 `inactive_poll_minutes`，默认 60 分钟，只供已证实无活跃会话的后台调度使用。
- `run_cycle(..., now, runner, transport) -> CycleResult` 可注入时钟和来源。调度使用单调时钟。持久证据用 UTC。

**测试**

- `test_cycle_checks_needs_refresh_and_collects_full_batch_once_when_due`：有 live worker 或 Agent 终端时，缓存完整且未超过 10 分钟不采，缺来源或超门槛才采。一次调用传齐来源。失败按最近尝试计频。
- `test_cycle_uses_sixty_minutes_only_when_no_live_agents_are_proven`：已证实没有活跃会话时，完整来源在 60 分钟内不重采。超门槛后采集。发现 live 会话或状态未知时恢复正常 10 分钟门槛。新会话出现时下一轮即按 10 分钟检查。
- `test_inactive_interval_only_changes_daemon_scheduling`：无活跃会话时，后台才放宽轮询。读数仍按 10 分钟判旧。`quota show`、`report` 和 codex-auth 的新鲜度逻辑照常。两种调度间隔由 `quota.toml` 控制。
- `test_heartbeat_and_delivery_continue_during_slow_quota_source`：外部采集超时或 Orca 失联时，心跳和其他可用组件仍有进展。进程停止后心跳过期。外部命令不随退出遗留。
- `test_daemon_and_cli_skip_duplicate_scheduled_collection`：常驻采集和 `quota show`、`report` 争同一个采集锁。拿到锁后重查 P2 新鲜度。跳过时按既有缓存、旧证据和错误口径显示。
- `test_once_and_health_keep_modes_distinct`：`--once --dry-run` 退出后能读到本次结果。仅有单次结果时健康检查不能声称常驻在线。健康检查不创建库、不联网。
- `test_daemon_ack_updates_only_matching_receipt`：明确回执只确认一位收件人。重复执行返回同一结果。未知回执号不改变任何投递状态。
- `test_service_lock_and_cleanup_are_idempotent`：同一数据目录只允许一个服务实例。每天最多清理一次。重启不重复已记录的清理或投递。
- `test_daily_catalog_check_uses_cached_inputs_only`：使用现有本机库存和 AA 快照，发现新增未映射项或曾映射 slug 消失时交给事件层。相同变化只提示一次，无联网或标签写入。

**实现**

- 每 60 秒从任务 23 的活跃会话状态选择 `needs_refresh` 的调度门槛。已证实没有 live worker 或 Agent 终端时用 60 分钟。有活跃会话或状态未知时用 10 分钟。缺来源仍触发初次采集。选定门槛只传给调度检查。
- `needs_refresh` 为真时调用一次全来源 `collect_quota`，仍传 10 分钟的新鲜度。单来源常态上界约每小时 6 次批调用，证实无活跃会话时约每小时 1 次。慢轮次不补跑漏掉的轮次。来源失败仍以最近尝试限频。
- 按 P2 顺序采集激活账号，再解析 Orca 读数。首跑按来源记录耗时、成功或失败及联网调用次数。工具内部请求数若不可见，单独标未知。各来源成本如下。

| 来源 | 一轮到期采集的成本 |
|---|---|
| `agy-auth` | 一次 `usage --all --json`。可能给所有配置账号联网查用量。P4 记录整批耗时，供应商请求数留本机实测。 |
| `grok-switch` | 一次 `list --json --offline`。只查本地激活态，无网络和 token 刷新。 |
| `codex-auth` | 先读本地 `usage.json`。没有可用缓存或最新的 `fetchedAt` 超门槛时，最多一次 `refresh-usage --all`。该命令联网，stdout 丢弃。 |
| Orca | 一次 `account list --json` 的本地 CLI/IPC。Orca 自己更新读数的网络成本由 Orca 决定。服务记录来源观测时间。 |
| Codex 日志 | 一次已有的有界本地会话日志搜索。没有网络。 |

- P2 外部命令保持每条最多 120 秒。服务健康检查、事件轮询和投递逾时推进各用有预算的工作步骤。额度采集走一个独立的在途批次。Orca 状态循环默认为 60 秒，不等待额度工具返回。
- 心跳每分钟原子替换私有状态文件。状态只含服务模式、最近迭代时间、最近来源尝试及固定降级码。健康检查以心跳 3 分钟为进程门槛。组件滞后单独显示。
- 用私有数据目录中的锁保护循环和 `--once`。采集另设跨进程锁，默认自动刷新入口在锁内重查是否到期。`opena2a quota refresh` 允许强制重采，但与其他批次串行。写事务内不运行外部命令。
- 每天调用任务 24 和 25 的清理接口。清理上次完成时间持久化。故障恢复后继续清理。
- 处理 SIGTERM，停止接单并关闭 SQLite。系统服务负责清除超时的剩余子进程。每天从缓存做一次目录变化检查，复用 `build_catalog` 且传 `include_unmapped=True` 与 `record_label_history=False`。
- 服务默认不定时调用 agentsview、AA 下载、Reset Radar、Agent 自查或模型。只提供本地 CLI 健康和回执接口。

**验证**。运行 `python -m unittest discover -s tests -p 'test_daemon_*.py' -v`、`python -m unittest discover -s tests -p 'test_cli_quota.py' -v`、`python -m unittest discover -s tests -p 'test_cli_recommend.py' -v` 和 `python -m unittest discover -s tests -p 'test_quota_forecast.py' -v`。

**提交**。`feat: schedule quota collection and expose daemon health`。

### 任务 29：systemd 用户单元、共享 Skill 与首次实跑

**文件**。新建 `opena2a/data/systemd/opena2a.service`。修改 `pyproject.toml`、`tests/check_package.py`、`tests/test_daemon_cli.py`、`skills/opena2a/SKILL.md`、`README.md`、`README.zh-CN.md`。

**接口**

- 打包单元 `opena2a.service`，按用户服务安装到 `~/.config/systemd/user/`。使用前台的 `opena2a daemon`。
- rootorc 的共享 Skill 在回合开始运行一次 `opena2a daemon --health --json`。服务已启用却超过心跳门槛时，向 Human 汇报固定状态。若启用服务前收到单次演练状态，仅注明演练时间。
- Skill 写明 rootorc 从自己的 Orca 邮箱或终端提醒读取事件。看到后运行 `opena2a daemon --ack <receipt-id>`。处理结果仍按 Orca 原有流程上报。

**测试**

- `test_wheel_contains_daemon_package_rules_and_unit`：由 `tests/check_package.py` 直接运行。wheel 有服务 Python 包、规则和 unit，安装后能执行 `opena2a daemon --help`。
- `test_once_smoke_with_synthetic_runtime_and_external_sources`：隔离数据区走通五个来源、一个事件、模拟梯子、心跳和退出。测试期间没有调用 systemd、网络或真实 Orca。
- `test_daemon_health_and_unit_use_sanitized_environment`：非交互环境下可以解析安装路径。不将真实账号、凭证、开发 worktree 和 session 环境写进 unit 或健康输出。

**实现**

- 单元采用 `Type=simple`、`Restart=on-failure`、退避、`UMask=0077`、受限关闭等待和 `KillMode=control-group`。默认 ExecStart 指向 `%h/.local/bin/opena2a`。用私有 drop-in 配置实际安装入口、工具 PATH 和当前 Orca Runtime。单元不依赖任何 Orca 会话。
- README 写出安装位置与校验。说明从私有告警文件查看 Human 告警，以及如何用 `human_channel` 选默认的 `auto` 或仅文件的 `file`。图形通知取决于服务环境及桌面通知是否可达。
- 先验证绝对 ExecStart 指向已安装版本，再运行 `systemd-analyze --user verify opena2a/data/systemd/opena2a.service`。若主机的用户管理器不可用，记录结构校验结果及实际 manager 验证缺口。
- 实现者将 `OPENA2A_DATA_DIR` 指向权限为 0700 的私有隔离目录，使用经核对的私有配置跑 `opena2a daemon --once --dry-run`。执行第二十一节审查并记录组件是否可用。实机投递用已获准的测试目标独立验收。
- rootorc 请 Human 确认后把 unit 放进用户目录，运行 `systemctl --user daemon-reload` 与 `systemctl --user enable --now opena2a.service`。随后用 `systemctl --user status opena2a.service` 和 `opena2a daemon --health --json` 核对。开机即运行等额外系统设置不随安装更动。
- 暂停用 `systemctl --user stop opena2a.service`。停用并取消自启用 `systemctl --user disable --now opena2a.service`。卸载先停用，再移除本单元与它的专用 drop-in，运行 `systemctl --user daemon-reload`。用户数据和 P2/P3 CLI 继续可用。

**验证**。运行 `python -m unittest discover -s tests -v`、`python tests/check_package.py`、`python scripts/privacy_scan.py --all` 和 unit 校验。核对 `--once --dry-run` 退出码、健康检查的单次模式、迁移号和私有标记扫描的 0 命中。实现验收以单次运行通过和 unit 就绪为终点。

**提交**。`feat: package the user daemon service and document foreground acceptance`。

### 任务 30：审查后的修复（2026-11-20，rootorc 决定）

起因：只读审查（agy Opus 5.5 high，报告在私有区 `p4-daemon/review.md`）认为修完 I1、I2 才能合并，I3 不解决不能启用服务。编号沿用审查报告。

- **I1 空闲误报**：
  - 空闲、卡住、启动未证实这几类检测，只针对有 Dispatch 的 worker 终端。
  - Human 自己开的 agent 终端、rootorc 自己的终端，都不做空闲检测，也不会往它们的输入框里打字提醒。
  - 会话级事件找不到所属 rootorc 时，只记录到库里，标 `owner_unknown`，不升级到 Human。
  - 账号级事件照旧，按 D17、D20 处理。
- **I2 意外异常**：
  - 常驻循环的每一轮单独捕获异常，记下固定错误码 `cycle_failed:<code>` 和健康状态，然后继续下一轮。
  - unit 的写法：`Restart=on-failure`、`RestartSec=60`、`StartLimitIntervalSec=600`、`StartLimitBurst=5`，并对配置错误的退出码设 `RestartPreventExitStatus=2`。
- **I3 部署**：
  - 全局 `opena2a` 是可编辑安装，指向主仓库。P4 合并后会自动读到新代码。
  - 启用服务之前，rootorc 先确认 `opena2a daemon --help` 和 `opena2a daemon --health` 都能用。本任务不改代码。
- **N1**：找不到发信终端（`orca_sender_missing`）时，直接升到下一级，不再等 15 分钟。
- **N2**：已关闭的事件也按 D14 的 45 天清理。
- **N3**：Human 告警文件改成原子写入：先写临时文件，再改名。
- **N4**：agy 的横幅和提示文字（例如"Introducing ..."、"esc to dismiss"）不算进展。
- **N5、N6**：
  - 读屏幕只读可见的一屏，算已知限制；
  - `--ack` 和 `--health` 依赖默认数据目录，写进 Skill 和 README。
- 测试：
  - `test_idle_rules_only_watch_dispatched_workers`
  - `test_unowned_session_event_is_recorded_not_escalated`
  - `test_cycle_exception_is_recorded_and_loop_continues`
  - `test_unit_limits_restarts_and_skips_config_errors`
  - `test_sender_missing_escalates_without_waiting`
  - `test_closed_events_are_pruned_after_retention`
  - `test_human_alert_file_is_written_atomically`
  - `test_agy_banner_is_not_progress`

## 二十四、P4 的取舍

- P4 优先交付能值守的命令行和用户服务。保留已有 V1 目录 HTTP 服务。新的告警 HTTP API 和 WebUI 依第一节范围留待后续排期。
- 使用同一个私有 SQLite。把“尝试时间”“观测时间”“心跳时间”作为独立证据。事件仍能在额度采集故障期间推进。
- 选择给 Orca 读操作短超时和有限读屏。只在明确需要终端诊断时读取。失败时保留未知状态。
- 同一账号事件保留单条事件和逐收件人投递记录。终端提醒使用一次性短文案。Human 告警默认写入私有文件。图形会话可用时加发系统通知。
- 选择将预计作废任务数附在对应窗口。容量、猛蹬、P3 推荐排序继续按 D1–D12。每天从本机缓存检查模型映射变化。
- 选择每分钟心跳和 3 分钟健康阈值。代码实现验收落在前台演练与 unit 校验。长期运行和通知可见性由 rootorc 在启用后核对。

## 二十五、P4 rootorc 的决定

| 决策 | 已采用的做法 | 理由 |
|---|---|---|
| D13 定时采集频率（已定，rootorc 2026-11-20） | 采用 A，加无活跃会话例外。每分钟按 P2 `needs_refresh` 判定是否采集全来源。有活跃会话或状态未知时用 10 分钟门槛。Orca 证实没有 live worker 或 Agent 终端时用 60 分钟。两值都在 `quota.toml`。首跑按来源记录耗时和联网次数。 | 保持 10 分钟新鲜度和同批激活归属。没有活跃会话时减少联网采集。 |
| D14 额度缓存与事件保留（已定，rootorc 2026-11-20） | 采用 A。观测、来源尝试和已关闭事件默认保留 45 天。最新必要证据和未完成投递保留。 | 支持 30 天实跑比较和月窗口回看。任务样本继续从 `outcomes` 计算。 |
| D15 送达回执与 Human 通道（已定，rootorc 2026-11-20） | 回执采用 A。rootorc 看到事件后运行 `opena2a daemon --ack <receipt-id>`。邮件和终端提醒各等待 15 分钟，逾时仍无回执则升级。Human 渠道通过 `human_channel` 配置。默认写私有 Human 告警文件。有 `DISPLAY` 或 `WAYLAND_DISPLAY` 时追加 `notify-send`。可增补配置值，最终渠道待 Human 决定。 | 邮件入队与终端提交只证明 Orca 接受请求。默认渠道适用于无图形界面的主机。 |
| D16 启动未知与空转宽限（已定，rootorc 2026-11-20） | 采用 A。启动先观察 10 分钟。之后连续两次无可靠进度才上报启动未证实。仅在结构化进度明确停滞时报告空转。 | 慢启动、确认等待和超过 15 分钟空闲各有自己的判据。 |
| D17 账号级告警归属（已定，rootorc 2026-11-20） | 采用 B。账号级告警只用 P2 核实的激活账号。隔离 agyw 等会话只发会话级告警。rootorc 无需维护绑定表。完整会话账号关联交 P7。 | 全局激活身份不能证明隔离会话使用哪个账号。 |
| D18 `recommend` 现算（已定，rootorc 2026-11-20） | 采用 A。P4 由 CLI 现算推荐，服务维护额度事实。预计算留待后续排期。 | P4 先交付值守与告警，也保留 P3 每次请求的决策记录。 |
| D19 认证失败影响（已定，rootorc 2026-11-20） | 采用 A。P4 的认证失败只分类和提醒。后续有可识别且可证明账号归属的失败码时，再考虑推荐硬过滤。 | agy 终端的 401 足够告警。当前通用 `agy_usage_error` 缺少拦截所需的证据。 |
| D20 没有 Registry 配置时的收件人（已定，rootorc 2026-11-20 17:50，依据 P4 实现时的提问） | `daemon.toml` 支持一份静态的 `recipients` 列表，每项写 canonical 名字和 Run 邮箱（例如 `run:<run-id>`）。没有配置 Registry 目录时，用这份列表，并警告 `registry_unconfigured`。账号级事件发给列表里的所有人。配了 Registry 之后，以 Registry 为准，静态列表不再使用。 | 原计划只认 Registry。本机目前没有 Registry 目录配置，V1 的那份已经不在了。 | 演练用的配置放在私有区的 dogfood 目录，用 `--config` 传入。正式的 `~/.config/opena2a/daemon.toml` 在启用服务时由 rootorc 写。 |
| D21 服务的 Orca 发信身份（已定，rootorc 2026-11-20 18:15，依据 P4 实机验收） | 服务专门拥有一个 Orca 终端：普通 shell，不跑 agent，标题固定为 `opena2a-daemon`。用 `--from <该终端句柄>`、`--type status` 发邮件，不用 escalation（escalation 只允许受派人发）。每次投递前按标题现查一次，并核对终端还连着、可写。找不到时不自动新建，警告 `orca_sender_missing`，沿梯子往上走。 | 实测：没有终端身份时，Orca 返回 `no_active_sender_terminal`；用 escalation 时返回 `sender_not_assignee`。 | 正式的服务终端在启用服务时由 rootorc 建。演练时，实现者可以临时建一个 `opena2a-daemon-drill` 终端，用完关掉。 |
| D17 补充（2026-11-20 17:50） | Orca 当前版本的只读接口证明不了一个会话用的是默认 HOME 还是隔离 HOME。这种会话记 `account_home_unknown`，只发会话级告警。只有拿到结构化的证据时，才把账号级告警扇出到相关会话。 | — | — |

待 Human 确定长期告警渠道。服务启用由 rootorc 另向 Human 确认。

## 二十六、P4 自查记录

- **范围**。任务 23–29 覆盖第一节 P4、JAR-34 的值守与心跳、JAR-35 的报错与空转、JAR-36 的事件投递及 JAR-43 的未送达绕法。按 D18，本期 `recommend` 继续由 CLI 现算。
- **现场证据**。第二十一节和任务 25 分别覆盖未发 `worker_done` 的 agy 撞限、确认提示、慢启动、401/认证失败、空闲超 15 分钟。任务 26 覆盖每跳的条件和多 rootorc 归属。
- **前期缺口**。任务 23 补 N-3 的非登录 PATH，任务 24 接 N-8，任务 27 接 N14。任务 28 按活跃会话状态选择 10 或 60 分钟门槛，再检查最近来源尝试。报告用本轮返回的观测键，保留真实观察时间。
- **决定同步**。D13、D15、D17 已落实到活跃会话判定、调度、回执、Human 私有文件及账号级路由测试。D14、D16、D18、D19 对应保留期、启动宽限、CLI 现算和认证只提醒。
- **隐私与验收**。每个任务有文件、接口、测试名、关键断言、验证命令与提交点。任务 29 的实现交付止于 `--once` 及 unit 就绪。本文记录计划与审查要求，实机实施和回执验证由后续实现者记录。

## 二十七、P5 手册与 a2aops：全局约束

P5 接入五本操作手册、一个由服务托管的 DSH 持久会话和三个事件命令。目标是 Codex 撞限后自动切到还有额度的账号，在符合 D24 的原交互会话发“继续”，由 rootorc 向 Human 汇总结果。账号写权限按第三十二节执行。范围见第一节、0010 §5.2、§10.1–10.4、§11，以及 JAR-36、JAR-37、JAR-44、JAR-51。

- 五本手册都随仓库与安装包交付。每本写明编号、版本范围、前置检查、步骤、事后验证、失败处理和回滚方法。版本未知、超出范围、配置结构变化或事后验证失败时停止并上报。
- 服务按 P4 的事件号认领处理。账号级事件只处置一次，结果送给所有受影响的 rootorc。会话级事件只送给所属 rootorc。身份与投递沿用 D15、D17、D20、D21。无法核实账号归属时保留会话级处理权限。
- 可识别的已知事件由服务代码按手册及获准权限处理。需要推理的新问题交给 a2aops。涉及任务取舍、证据不足或手册外的操作交给 rootorc。权限提示、数据使用选择、重置卡和登录交给 Human。
- Human 从 P4 的 Human 通道每天收到一次 rootorc 汇总。Human 未定渠道时写私有告警文件。Human 专属事项即时上报。P4 兜底告警和心跳独立于 DSH。
- 采集沿用第八节只读边界。新增只读检查限于工具版本、经核验的账号状态摘要、Orca 当前 Run 与会话状态、Grok 刷新单元状态、代理依赖结构的检查结果。含真实身份的字段只在本机内存中比对。
- 手册、日志、CLI 输出、夹具、通知和 DSH 输入都不得带凭据、账号来源标识、真实 profile、原始 argv、原始读屏、会话内容或私有路径。DSH 提示只含事件编号。DSH 读取的事件视图只含固定状态码、匿名范围和手册编号。
- 私有运行记录用原 SQLite 和仓库外目录。文件 0600，目录 0700。明文恢复参数只在确需恢复的受限记录中保存。OpenA2A 不读取、复制或回写凭据文件。外部工具管理自身凭据。JAR-51 的实验只在实验 HOME 中核对写入时间和账号占位符。
- 采集与 `recommend`、`report` 沿用 P2–P4。演练用夹具和隔离环境。`daemon --once --dry-run` 允许 P4 的观测入库，跳过 P5 处置、处置回执和 DSH 调用。Python ≥3.11，零新增 Python 运行时依赖。

**P5 新增写操作清单**

- `events resolve` 写结案结果和时间。
- `events escalate` 写升级理由和待投递状态，由服务使用 P4 梯子投递。
- 服务写手册运行记录、处置步骤状态、授权记录和汇总游标。
- 每日汇总经 P4 的 Human 通道发出。渠道未定时写私有 Human 告警文件。
- 服务登记并续接 DSH 会话。DSH 将会话历史写入受限的私有存储。
- `codex-auth switch` 写激活凭据及账号快照，并由它调用 Codex daemon restart。
- 服务用 Orca 邮件给核验过的 Codex 或 agy Run 发“继续”。回放已确认未送达的工作消息时复用原请求标识。
- 邮件明确未能续跑且切换已验证时，按 D24 的例外对已核验的 Dispatch worker 输入框提交一次“继续”。每个事件最多一次。Human 自开的 tab 和 rootorc 自己的终端只通知。
- `grok-switch run` 可让隔离进程刷新并回写目标快照。
- `grok-switch switch` 或 `use` 写全局 Grok 凭据。回滚也走同一协调流程。
- 人工维护窗口可暂时停止 Grok 刷新 timer，窗口结束按原运行状态恢复。修改刷新单元以接入共用锁的授权见第三十二节。
- `repair-agy-access` 可写代理 mixin、fallback 排序及脚本历史，并重载 mihomo。`--check` 也可能因订阅内容变化而写配置及重载。
- agyw 首次引导会写 profile 的登录、主题、数据使用和目录信任状态。正常启动会写该 profile 的会话历史，并可回写隔离凭据。
- agyw 启动和 JAR-51 演练可创建临时 Orca 终端、启动 worker 并关闭本次创建的临时终端。
- JAR-51 方案 A 可写私有恢复清单。在获批的范围内，向允许自动操作的默认 HOME agy 输入 `/exit`，执行 `agy-auth switch --target cli`，并在原 tab 启动恢复命令。Human 自开的 tab 和 rootorc 自己的终端由其操作者处理。
- `rotate`、显式 `refresh`、`refresh-tokens`、`login` 及回滚切换均属于账号写操作。当前采集器继续跳过这些命令。现有 Grok 定时刷新保持其独立职责。

## 二十八、P5 审查重点

1. **Codex 内建的空闲等待**。先核实 D23 要求的命令和参数。用获准的测试会话覆盖忙、空闲、未知和等待期间新开的会话。验证 codex-auth 只在全部相关会话空闲后重启共享 daemon。
2. **切换成功与续跑成功**。分别记录 Orca 邮件入队、送达和恢复进度。验证已确认的邮件失败只允许符合 D24 的 Dispatch worker 收到一次终端续跑输入。用服务重启、两个同事件 worker、回执未知和保护终端覆盖重复输入与误投。
3. **Grok 刷新互斥**。测试 timer 已触发、休眠补跑、手动刷新、普通会话刷新和隔离进程抢同一个账号的情况。以测试换票端点的请求计数验证同一 refresh token 只使用一次。
4. **代理脚本副作用**。在隔离环境覆盖依赖结构变化、脚本退出码、冷却和重载失败。验证认证修复失败时其余工作可继续。
5. **agy 隔离和原 tab 恢复**。用两个测试账号核对 profile 的目录信任与凭据写入范围。方案 A 的四项实验和一小时观察独立记结果。
6. **DSH 权限和故障**。验证同一持久会话按顺序接收事件。实际尝试手册白名单以外的工具或参数并确认 harness 拒绝。让 DSH 缺失、超时或异常退出，确认心跳、已知手册与投递仍独立推进。

## 二十九、P5 文件结构

| 文件 | 职责 |
|---|---|
| `opena2a/data/playbooks/index.toml`、`opena2a/data/playbooks/P-*.md` | 手册版本范围、操作标识和五本手册正文 |
| `opena2a/cli_playbook.py`、`opena2a/ops/playbooks.py`、`opena2a/__main__.py`、`pyproject.toml` | 手册索引校验、CLI 和安装包资源 |
| `opena2a/store.py`、`opena2a/daemon/events.py`、`opena2a/cli_events.py` | P4 事件扩展、运行记录及事件读写入口 |
| `opena2a/ops/codex.py`、`opena2a/ops/grok.py`、`opena2a/ops/agy.py` | 各工具的前置检查、固定 argv、验证与恢复 |
| `opena2a/router/launch.py`、`skills/opena2a/SKILL.md` | 补齐 P3 的 agyw 启动流程及 rootorc 汇总入口 |
| `opena2a/ops/a2aops.py`、`skills/opena2a-a2aops/SKILL.md` | DSH 持久会话、harness 权限与事件回写约定 |
| `opena2a/daemon/service.py`、`opena2a/daemon/orca.py`、`opena2a/daemon/delivery.py` | 认领、调度、运行时核验、邮件及汇总所需的证据 |
| `tests/test_ops_*.py`、`tests/test_cli_events.py`、`tests/test_cli_playbook.py`、现有路由和 daemon 测试 | 夹具验收、迁移、故障和幂等性回归 |
| `data_dir()/dogfood/p5-handbooks/` | 私有实跑报告和 JAR-51 实验证据 |

## 三十、P5 任务

任务 38 的隔离实验可在 P3、P4 之前开展。方案 A 的实现按任务 40 排在其他手册之后。以下提交标题是实现阶段的分界。

### 任务 31　手册索引和 CLI（JAR-36）

**文件**。新建 `opena2a/ops/__init__.py`、`opena2a/ops/playbooks.py`、`opena2a/cli_playbook.py`、`opena2a/data/playbooks/index.toml` 和 `tests/test_cli_playbook.py`。修改 `opena2a/__main__.py`、`pyproject.toml` 和 `tests/check_package.py`。

- `opena2a playbook` 与 `opena2a playbook list` 列出编号、标题和版本范围。`opena2a playbook show <id>` 显示正文。文本和 `--json` 使用同一索引。
- 索引由 `tomllib` 加载，正文用安装包资源读取。按索引中的固定操作标识调用服务代码。操作标识须匹配代码中的白名单。
- 选择用最小闭区间记录首轮验证版本。升级后经测试再扩范围。本机读到的版本可作为验收起点，只有实测通过的组合才可启用。
- 测试无配置可查看、未知编号、重复编号、版本范围边界、文件路径越界和已安装 wheel 中的手册资源。

**验证**。运行 `python -m unittest discover -s tests -p 'test_cli_playbook.py' -v` 和 `python tests/check_package.py`。

**提交**。`feat: index and display versioned runtime playbooks`。

### 任务 32　事件查看、结案与升级（JAR-36、JAR-37）

**文件**。新建 `opena2a/cli_events.py` 和 `tests/test_cli_events.py`。修改 `opena2a/__main__.py`、`opena2a/store.py`、`opena2a/daemon/events.py`、`opena2a/daemon/delivery.py` 和 `tests/test_store.py`。

- 在 P4 的 `daemon_events` 上新增处置结果和升级状态。用 `playbook_runs`、`a2aops_runs` 记匿名的认领、步骤、结果、时间和请求标识。`daemon_deliveries` 继续保存逐收件人投递与回执。
- `events show <event-id> [--json]` 显示分级、匿名范围、固定证据码、对应手册、处置结果与投递摘要。用只读 SQLite 连接读取已存在的库。DSH 权限下只返回全局约束规定的最小视图。
- `events resolve <event-id> --code <结果码>` 表示经验证的结案。服务发出需投递的结果后仍能推进逐收件人回执，结案不吞掉未投递结果。
- `events escalate <event-id> --code <理由码>` 保留事件开放，并安排类似 P4 的投递。Human 级事件沿用 P4 路由。升级后已有回执继续保留，新处置结果使用自己的投递状态。
- 写入只接受固定枚举。短事务校验事件状态与当前认领。相同写入幂等。冲突、未知事件和过时认领返回固定状态。P4 的 `daemon --ack` 仍只表示收件人已看到。沿用 D14 保留期，保留尚有步骤或投递未完成的事件。
- 测试 P4 库升级、读取不创建或迁移库、重复写入、并发结案和升级、迟到回执及关停后尚待投递的处置结果。

**验证**。运行 `python -m unittest discover -s tests -p 'test_cli_events.py' -v`、`python -m unittest discover -s tests -p 'test_store.py' -v` 和 `python -m unittest discover -s tests -p 'test_daemon_delivery.py' -v`。

**提交**。`feat: expose runtime event disposition and escalation`。

### 任务 33　P-codex-switch（JAR-36、JAR-44）

**文件**。新建 `opena2a/data/playbooks/P-codex-switch.md`、`opena2a/ops/codex.py` 和 `tests/test_ops_codex.py`。修改手册索引和 `opena2a/daemon/orca.py`。

- 从可验证的撞限信号进入手册。检查 `credits.has_credits`，可扣 credits 或状态未知时交 rootorc。复用 P2 新鲜额度和 P3 的兼容性及排序逻辑，比较原模型所需的池和所有生效窗口。没有已知剩余额度的兼容账号时上报。
- D23 采用 codex-auth 自己的空闲等待与重启。实现先查 `codex-auth --help` 和 switch 的帮助，核实具体命令、参数及版本。本机初查只见脚本写凭据后调用 `codex app-server daemon restart`，尚未核实等待所在环节。命令或参数核实不到时，用 Orca `orchestration ask` 提交已查证据给 rootorc，暂停这条实现路径。服务侧等待或另行重启均须另行决定。
- 记录旧账号占位符和经核验的受影响会话。先核对切换后的新鲜激活身份和 daemon 可用状态，再从测试回合或恢复后的会话日志核对 `plan_type`。非预期账号或 daemon 状态未知时停止后续操作。同套餐的账号以激活身份区分。
- 切换验证成功后，用 D21 服务身份优先向符合 D24 的原交互 Run 邮寄“继续”。原回合可能写过文件时，续跑前需先核对 `git status`。只回放有可靠证据证明未送达的消息，并保留其 nonce。入队后检查原会话是否真正恢复活动。
- 邮件明确未能续跑时，用 D24 的终端例外。重新核验当前 Dispatch、终端身份及可提交的输入框。每个事件最多提交一次“继续”，写前认领并记录提交状态。邮件结果未知、原 Run 失效、终端换绑、有草稿或待确认时交 rootorc。Human 自开的 tab 和 rootorc 自己的终端只通知。
- 已退出的 `codex exec` 由 rootorc 决定是否按原任务重新派遣。
- 回滚由已核实的 codex-auth 命令切回旧 profile，沿用 D23 的等待及切换后身份检查。中断后先核对当前账号及提交状态。验证失败时报告已切换到哪一步。
- 测试目标额度不足、尚有 credits、等待期间仍有未空闲会话、未核实命令时停在 ask、脚本成功但 daemon 未就绪、退出的 `codex exec` 和 nonce 去重。覆盖邮件成功、确认失败和结果未知。以有 Dispatch 且可提交的输入框、换绑终端、带草稿或待确认的输入框、Human tab 和 rootorc 终端验证 D24。验证同事件并发和重启后最多提交一次。用测试会话核对 JAR-44 的邮件唤醒及 Orca `account select` 的作用域。

**验证**。运行 `python -m unittest discover -s tests -p 'test_ops_codex.py' -v`。在获准的测试账号和会话上验收切换及回滚。本机读到的验收起点为 codex-auth 0.11.1、Codex CLI 0.169.1 和 Orca 1.4.263。

**提交**。`feat: recover quota-stopped Codex sessions through the switch playbook`。

### 任务 34　P-grok-switch 与只读额度（JAR-36）

**文件**。新建 `opena2a/data/playbooks/P-grok-switch.md`、`opena2a/ops/grok.py` 和 `tests/test_ops_grok.py`。修改手册索引。第十二节的 GrokSwitch 只读查额度需在 GrokSwitch 源码仓库单独交付。

- 按 D25 先只给建议。只读额度和同账号互斥均通过验证后，才可按 D22 批准隔离 `grok-switch run <目标账号> -- <原任务所需参数>`。只接受已知额度充足的非全局账号。手册列出人工维护窗口的全局 `switch <目标账号> --offline` 路径。全局切换前确认普通 Grok 旧进程已退出。
- 保留 GrokSwitch 自带的文件锁和账号会话锁。以共享的互斥机制覆盖 timer 的 `refresh --all --json`、手动刷新和 OpenA2A 操作。每四小时的刷新还有随机抖动及休眠补跑，读取下次运行时间只作诊断。
- 若使用人工维护窗口，先暂时停止 timer，等已触发的 service 完成，再确认无同账号普通或隔离进程持有旧凭据。恢复 timer 的原运行状态。OpenA2A 的私有锁无法约束外部进程时，只出建议。
- 只读额度接口须通过过期、临期和 401 三组测试，证明零换票请求、零凭据回写。GrokSwitch 提供并验证该接口前，P2 保持 `list --json --offline`。额度未知的目标账号不上自动切换候选。
- 验证隔离进程绑定目标账号且全局账号未变，或验证全局账号确已生效并可重开。失败后只通过工具切回经核验的旧账号。遇到 `invalid_grant` 或 `reauthRequired` 时上报并由 Human 决定重登。旧快照不得用于恢复已轮换的 refresh token。
- 用临时 `GROK_HOME`、伪造认证和换票服务测试争抢、单次换票、timer 恢复、未知额度和账号不可用。验证两项证据缺任一项时仍只给建议。本机读到的验收起点为 GrokSwitch 0.5.0 和 Grok 1.0.89。

**验证**。运行 `python -m unittest discover -s tests -p 'test_ops_grok.py' -v`。若对接新版只读额度接口，验证其上游测试及本仓库采集回归。

**提交**。`feat: document and guard Grok account recovery`。

### 任务 35　P-agy-auth-repair 与 401 处理（JAR-36）

**文件**。新建 `opena2a/data/playbooks/P-agy-auth-repair.md`、`opena2a/ops/agy.py` 和 `tests/test_ops_agy.py`。修改手册索引和 `opena2a/daemon/events.py`。

- 按 D26 由服务给出 `repair-agy-access` 建议，rootorc 执行现有 `repair_agy_access.py` 并按退出码回报结果。脚本路径由私有配置解析。脚本按已验收修订识别。代理配置、`agy可用出口` 分组、候选订阅和依赖结构先检查。0010 记载的结构漂移要重验，检查缺项时标待复核。
- 在拿到有效令牌前的换票失败、未登录和令牌过期走 `--route`。已有有效令牌或已确认为地区限制时走无参探测。无参脚本读到的认证身份必须与事件范围一致。隔离 profile 无法证明匹配时交 rootorc。
- 退出码 0 表示出口可用。用已失败操作的结果做事后验证，有剩余重试预算时至多重试原操作一次。延迟取脚本摘要。1 表示线路不通或命令失败，2 表示地区探测全部失败，3 表示仍在冷却，4 表示认证不可用，5 表示额度耗尽。1–5、未知退出码和超时均停止本次修复，记固定理由并交 rootorc。保留脚本自己的回退路径，恢复失败时由 rootorc 走已核验的本机代理恢复流程。
- 确认 agy tab 停在明确的 401 后，优先用 Orca 邮件发“继续”，受 D24 的保护终端约束。每个 tab 最多三次，计数跨事件和 daemon 重启保留。401 本身不满足切换验证条件，不能触发终端提交。预算用尽仍失败时把修复建议交 rootorc。修复后同一 tab 仍受三次上限约束。
- `Eligibility check failed … loadCodeAssist: EOF` 属于启动资格检查路径，按 0010 §10.3 单独上报。已退出或等待 Human 确认的 tab 不进入 401 续跑。
- 测试退出码 0–5、超时、依赖漂移和真实身份字段过滤。验证建议模式不会调用脚本。验证 tab 重绑、新事件及重启后仍遵守每 tab 三次上限，Human tab 和 rootorc 终端只通知。按 D30 验证认证失败只记录及上报，推荐仍沿用 D19。

**验证**。运行 `python -m unittest discover -s tests -p 'test_ops_agy.py' -v` 和 `python -m unittest discover -s tests -p 'test_daemon_events.py' -v`。

**提交**。`feat: integrate the agy access repair playbook`。

### 任务 36　P-agyw-launch 与 P3 两步启动（JAR-36、JAR-44、JAR-51）

**文件**。新建 `opena2a/data/playbooks/P-agyw-launch.md`。修改手册索引、`opena2a/router/launch.py`、`skills/opena2a/SKILL.md` 和 `tests/test_router_launch.py`。

- 复用 P3 的 `agyw_profile` 私有映射和两步启动。版本从 agyw 0.3.0 和已验收的 agy、Orca 组合起步。Linux 行为按本机验证结果启用。
- 新 profile 在临时终端依次完成主题、服务条款与数据使用、目录信任。数据收集默认勾选，选择权归 Human。目录信任按目录记录，换目录时在目标目录重新走信任。引导完成后关闭那一个临时终端。
- 新开实际派活的终端，因为 Orca 在引导终端的历史读到信任提示时会报 `agent_prompt_blocked`。选择复用任务 19 的 argv 构造，启动命令为 `agyw exec <profile> --dangerously-skip-permissions --model <model>`，按实测支持的组合附加 `--effort <effort>`。派活用 `orchestration worker-start --terminal <handle> --spec-file <spec-file>`。`--model` 不能与 `--terminal` 同传。
- 按 D28 通过私有文件或环境引用向启动端传入 profile。实际执行 `agyw exec` 时在本机解析引用。Orca 记录的创建命令和终端元数据只含占位符。
- 验证 Orca 把新终端识别为 agy worker，验证它实际开工并使用预期的隔离账号。保留默认 HOME 的账号核对结果。跨 profile 的已有对话通过 rootorc 交接。
- 启动失败时，只收回本次新建且无工作进展的临时或派活终端。保留 profile 及已有历史。
- 测试未完成引导、换目录、带 effort、派活参数互斥及公开输出的占位符。实机确认第二个终端越过历史提示误判，并检查第十五节风险 4 涉及的 Orca 终端元数据。

**验证**。运行 `python -m unittest discover -s tests -p 'test_router_launch.py' -v`，用获准的测试 profile 核对 JAR-51 评论所述的步骤。本机读到的验收起点为 agyw 0.3.0、agy 1.5.13 和 Orca 1.4.263。

**提交**。`docs: add the isolated agyw launch playbook`。

### 任务 37　服务托管 DSH 持久会话（JAR-37、JAR-44）

**文件**。新建 `opena2a/ops/a2aops.py`、`skills/opena2a-a2aops/SKILL.md` 和 `tests/test_ops_a2aops.py`。修改 `opena2a/daemon/service.py`、`opena2a/cli_events.py`。

- 服务维护本机唯一的 a2aops 会话，固定 DSH。把首个待处理事件编号交给受限 headless 配置创建会话，从结构化输出识别会话 ID，再以 0600 保存。`--session-id` 只接受已有会话。
- 每次运行 `dsh --profile headless --session-id <私有会话号> --json "<事件编号>"`。串行处理事件，按事件记录认领与结果。服务重启或 DSH 进程退出后续同一个会话。原会话缺失或不明时上报，由 rootorc 核对后决定是否重建。
- 在 harness 层限制可用工具和参数。只暴露当前事件的 `events show`、对应手册查看及受绑定的 `events resolve|escalate`。手册明确授权的其他步骤须通过服务已有的受控入口执行。回写由服务校验事件号、认领和结果码。
- 演练实际拒绝任意 shell、文件读取、凭据操作、其他事件号、其他参数和自由文本。若当前 DSH 无法在 harness 层执行约束，保持服务的已知手册与告警路径。DSH 可用性验收从本机 0.2.2-rc.3 开始。
- 验收 DSH WebUI 查看运行记录和 Orca 中只读打开同一 DSH 会话。原生入口缺失时记录能力缺口交 rootorc。DSH 无常驻终端，也无 subops。不可用时服务单独上报，需要推理的新问题交所属 rootorc。后续版本才开放可配置 Agent。
- 测试首建、复用、串行、超时、旧结果回写、拒绝越权、DSH 进程崩溃以及原会话丢失时只上报。用获准的 DSH 测试会话投喂两个虚构事件，观察同一会话 ID 和两个独立结果。

**验证**。运行 `python -m unittest discover -s tests -p 'test_ops_a2aops.py' -v` 和 `python -m unittest discover -s tests -p 'test_daemon_service.py' -v`。

**提交**。`feat: run a2aops in one constrained persistent DSH session`。

### 任务 38　JAR-51 四项隔离实验

**文件**。在 `opena2a/data/playbooks/P-agy-global-switch.md` 记验收方法和经脱敏的结论。实验证据写入 `data_dir()/dogfood/p5-handbooks/agy-global/`。

- 只使用临时 agyw HOME、两个获准的测试账号和临时 Orca tab。单独验证文件回退路径、keyring 隔离、软链和可能指向真实 HOME 的环境变量。所有解析后的凭据路径都须位于隔离区。Human 正在用的会话与默认账号保持原状。
- 实验 1：让旧进程在测试 HOME 发生令牌刷新。比较凭据文件修改时间和写入前后账号占位符，验证旧进程能否写回原账号。
- 实验 2：在同一测试 HOME 切到不同 `project_id` 的账号。用 `--conversation <id>` 恢复，观察新账号是否能续上原上下文。
- 实验 3：核实 Orca 的空闲判据，测试原 tab 退出后能否用原参数重开，并核对自定义命令的 worker 识别。JAR-51 评论已证实 `terminal create --command …` 加 `worker-start --terminal …` 可派活，空闲判定和原 tab 重开仍待测。
- 实验 4：在尚有回合执行的测试 tab 请求切换。验证服务会等待、超时交回 rootorc，并按已完成的实际步骤恢复已退出的关联会话。记录有草稿、待确认和未知状态时的处理。
- 方案 A 需证明至少两个原本在运行的会话能安全退出，在原 tab 恢复原上下文，并且切换后一小时凭据没有被旧账号写回。实验未通过、能力未知或观察不足时，按任务 40 的方案 B 交付。

**验证**。私有报告保存每项实验的版本、前置条件、预期、观察和结论。记录至少两个测试 tab 的恢复结果与一小时凭据检查。

**提交**。`docs: record isolated agy account switch experiments`。

### 任务 39　接入 daemon 与 Human 汇总

**文件**。修改 `opena2a/daemon/service.py`、`opena2a/daemon/delivery.py`、`opena2a/cli_daemon.py`、`skills/opena2a/SKILL.md`、`tests/test_daemon_service.py` 和 `tests/test_daemon_delivery.py`。

- 按 P4 观测、分级、投递顺序接入处置。短事务认领事件和将执行的外部步骤。长操作独立推进，心跳和 P4 投递仍按原频率。访问同一全局凭据存储的切换串行。
- 命令完成后验证外部状态再结案。进程异常后按已执行步骤核实状态。外部结果不明时保留待人工核对，避免重复切换、重复换票或重复发信。
- 按 D22 先演练并记录人工处置。建议包含目标账号占位符、支持证据和待执行步骤。rootorc 核验人工处置后可用事件命令结案。
- Codex switch、验证和“继续”端到端验收通过后，预授权服务按手册自动执行。Grok 和 agy 的 switch/use、rotate、显式 refresh 等账号写操作逐项批准。login 一律交 Human。记录批准、结果和撤销。开放依据是验收结果。
- P5 复用 P4 投递梯子时先应用 D24 的保护终端规则。Human 自开的 tab 和 rootorc 自己的终端只走通知渠道。无法安全输入时继续按既有条件推进通知。
- rootorc 每日汇总一次自动完成数、持续失败及需 Human 决定项。经 P4 的 Human 通道发出。Human 未定渠道时写 `data_dir()/human-alerts.jsonl` 的私有汇总记录。用本地日期和持久游标去重。需 Human 决定的事项即时上报。P4 投递兜底和 DSH 失效告警仍独立推进。
- 测试验收前仅建议、验收后经预授权自动执行、撤销权限、其他账号操作逐项批准、login 交 Human，以及 DSH 缺失、Orca 缺失、工具版本变化、终端保护和 dry-run。测试每日仅送一次、重启后按日期去重、渠道未定时只写私有文件和 Human 决定项即时送达。
- 实跑用两个获准的测试账号验证 Codex 撞限、切换及邮件续跑。另在测试 Dispatch 中复现邮件失败，验证 D24 的一次终端提交。独立验收每日汇总。JAR-44 其余 CLI 的 headless 参数只记已核验的能力，作为后续启动工作证据。

**验证**。运行 `python -m unittest discover -s tests -v`、`python tests/check_package.py` 和 `python scripts/privacy_scan.py --all`。把实跑结果记入私有验收报告。

**提交**。`feat: connect playbook recovery and summaries to the daemon`。

### 任务 40　P-agy-global-switch 的实验决策与过渡（JAR-51）

**文件**。完成 `opena2a/data/playbooks/P-agy-global-switch.md`。修改手册索引、`opena2a/ops/agy.py`、`opena2a/daemon/orca.py` 和 `tests/test_ops_agy.py`。

- **方案 A 的启用条件**。任务 38 通过，工具版本已核验，本次账号写操作按 D22 获批，且能完整辨认使用默认 HOME 的 agy。Orca 仍返回 `account_home_unknown` 时，按 D17 只进行会话级处理。
- **方案 A 的前置检查**。核对目标账号的所需额度池。保存所有默认 HOME tab 的 worktree、启动参数、conversation id 和先前工作状态。恢复清单只在私有目录存 0600 文件。等待这些会话全部空闲。调用前重查集合，并阻止已知启动入口在切换期间拉起新进程。
- **方案 A 的执行**。在匹配当前 tab 和进程身份后，按本手册的 `/exit` 例外退出可自动操作的会话，保留 Orca tab。Human 自开的 tab 和 rootorc 自己的终端只通知，退出、重开和继续由其操作者完成。确认没有旧进程后才执行 `agy-auth switch --target cli <目标账号>`。用 `agy-auth current` 和 `agy models` 对照账号及模型，再以原 argv 加 `--conversation <id>` 在原 tab 恢复。只向原任务未完成且已确认恢复成功的会话按 D24 续跑。
- **方案 A 的验证与回滚**。逐 tab 验证上下文和进度。复查切换后至少一小时内的账号状态。部分退出失败时按原账号恢复已退出的 tab。部分恢复失败时根据清单交 rootorc 核对，保留未恢复项。需切回旧账号时先安全退出新账号进程，再用同样的 CLI 切换与恢复流程。保留 Human 授权的 `/exit` 例外，仅用于本手册核验过的默认 HOME agy。
- **方案 B 的交付**。实验失败、未完成或现场前提不成立时，将全局手册标待复核并报告失败项。按 D27 沿用 P3 的 `recommend` 和任务 36 的显式 agyw 两步启动。原 tab 继续原账号。rootorc 对新会话做交接，用 P3 的 `report` 记录新派遣。
- 测试四项实验中任一未通过时均可走方案 B，且不会触发全局写入。覆盖忙或未知、会话清单变化、未获批、保护终端未退出、部分退出、切换后验证失败、恢复失败和回滚。复核方案 B 仅涉及新会话。

**验证**。运行 `python -m unittest discover -s tests -p 'test_ops_agy.py' -v`、`python -m unittest discover -s tests -v`、`python tests/check_package.py` 和 `python scripts/privacy_scan.py --all`。按任务 38 的证据验收启用条件及降级路径。

**提交**。`feat: gate agy global switching on isolated recovery evidence`。

## 三十一、P5 的取舍

- 选择把手册正文存 Markdown，版本和操作标识存相邻 TOML。程序按固定操作标识执行。仓库内容供 Human 和 rootorc 审阅。
- 选择沿用同一个私有 SQLite。P4 事件、处置记录和收件人回执继续用原事件号关联。P3 的 `route_id` 仍只关联选用和派遣结果。
- 优先使用实际剩余额度和已核验的账号范围。D30 延续 D19，认证失败只记录及上报。
- JAR-51 方案 A 的选择由实验决定。方案 B 复用 P3。方案 C 的防写回守护仍有竞态窗口，旧进程也仍用旧账号，因此本期不排入任务。
- 配置审查、手册升级和自动权限变化按 0010 §11 走现有审查。P6 接手一般会话搬迁和 rootorc 交接。

## 三十二、P5 rootorc 的决定

| 决策 | 已采用的做法 |
|---|---|
| D22 账号写操作的权限（已定，rootorc 2026-11-20） | 采用 C。先演练并记录人工处置。Codex switch、验证和发“继续”端到端验收通过后，预授权服务按 P-codex-switch 自动执行。Grok 和 agy 的 switch/use、rotate、显式 refresh 等账号写操作逐项批准。login 一律交 Human。验收结果是开放门槛，本期无需累计十次批准。记录批准、结果及撤销。 |
| D23 Codex 全空闲的实现（已定，rootorc 2026-11-20） | 采用 A。Human 提供的行为是 codex-auth 会等全部会话空闲再重启 daemon。实现者先用 `codex-auth --help` 和 switch 的帮助核实命令、参数与版本。核实不到就通过 Orca `orchestration ask` 问 rootorc。改用服务侧等待须另行决定。 |
| D23 补充（2026-11-20 19:45，实现时核实） | 本机 codex-auth 0.11.1 没有"等全部会话空闲"的参数：它写入目标凭据后，直接调用 `codex app-server daemon restart`。`restart` 的帮助也没有提到等待空闲。所以本期 P-codex-switch 只交付建议：条件不满足就不动手（fail-closed），"继续"用测试替身；真实切换列为待 rootorc 实机验收。D22 的自动切换，要等实机验收确认两件事后再开放：`daemon restart` 对正在运行的会话有什么影响；本服务能否用结构化证据确认全部 Codex 会话都已空闲。 | — | Human 提到 codex-auth 会等全部空闲，rootorc 需要向 Human 确认，是否指更新的版本或别的工具。 |
| D24 Orca 邮件唤醒失败（已定，rootorc 2026-11-20） | 邮件优先。切换并验证成功后，仅对有 Dispatch 的 worker，在已核验的输入框提交一次“继续”，每个事件最多一次。agy 401 后的“继续”每个 tab 最多三次。Human 自开的 tab 和 rootorc 自己的终端只通知。已退出的 `codex exec` 采用 C，由 rootorc 决定是否重新派遣。 |
| D25 Grok 切换和定时器（已定，rootorc 2026-11-20） | 先采用 C，只给建议。只读额度和同账号互斥均验证通过后，才可按 D22 批准 A 的隔离 `run`。全局切换由 rootorc 在维护窗口处理。 |
| D26 agy 认证修复的代理写权限（已定，rootorc 2026-11-20） | 先采用 A。服务给修复建议，rootorc 运行脚本。 |
| D27 JAR-51 方案 B 的默认入口（已定，rootorc 2026-11-20） | 采用 A。沿用 P3 推荐及显式 agyw 启动。 |
| D28 Orca 终端元数据中的 agyw profile（已定，rootorc 2026-11-20） | 采用 B。使用私有文件或环境引用传入 profile。验收 Orca 命令与终端元数据只含占位符。 |
| D29 DSH 持久会话丢失（已定，rootorc 2026-11-20） | 采用 A。由 rootorc 核对原会话后决定是否重建。 |
| D30 认证失败影响推荐（已定，rootorc 2026-11-20） | 采用 A。延续 D19，只记录及上报。 |
| D31 Human 汇总时机（已定，rootorc 2026-11-20） | 采用 A。每日汇总一次，经 P4 的 Human 通道发出。Human 未定渠道时写私有 Human 告警文件。需 Human 决定的事项即时上报。 |
| D32 审查后的修复（已定，rootorc 2026-11-20 22:00，依据 P5 审查 `p5-handbooks/review.md`） | 合并前必须修：**I2**，DSH 会话第一次创建没拿到合法的会话 id 时（超时、中断、异常），要删掉 `starting` 占位文件，否则会永远卡在 `a2aops_session_unknown`。一并修：**N3**，`daemon --summary` 允许配合 `--config`，按配置里的 `human_channel` 发送；**N4**，在手册的维护说明里写明，工具升级后要先验收，再在 `index.toml` 里调高版本区间；**N5**，Human 告警文件改成追加写入，文件权限保持 0600。**I1**（P-agy-global-switch 缺今晚实机的 6 条规则）由 `feat/agy-seamless-switch` 分支的文档任务负责。 | P6 不改代码：服务器上在 `daemon.toml` 里显式设 `human_channel = "file"`，启用服务时由 rootorc 设置。 | — |
| D23 再补充（2026-11-20 22:30，Human 说明） | Human 确认：codex-auth 的 switch 会等所有活跃的 Codex 会话都停下，再自动切换凭据，全程自动。Codex 有后台 app-server daemon，等待很可能发生在 daemon 重启这一环，不在 codex-auth 脚本里。实机验收的重点改为：在有活跃会话时运行一次 switch，观察它会不会等会话停下、什么时候切换、会话之后能不能继续。验证通过后，按 D22 开放 Codex 的自动切换。 | — | — |
| D33 Human 通道用飞书（已定，Human 2026-11-20） | `human_channel` 增加 `feishu`：用飞书群的自定义机器人 webhook 发送。webhook 地址和可选的签名密钥放在私有的 `secrets.env`（`FEISHU_WEBHOOK_URL`、`FEISHU_SECRET`），不进配置文件，也不出现在日志和报错里。消息只写占位符、事件代码、回执号和确认命令。发送失败时写 Human 告警文件，并警告 `human_channel_feishu_failed`。每日汇总走同一通道。 | 在 Human 提供 webhook 之前，服务用 `file`。 | 消息会发到飞书服务器，因此只写占位符。 |
| D34 订阅详情表（已定，rootorc 2026-11-20，起因是 Human 问"没有准确时间记录吗"） | 新增 `opena2a accounts show [--json]`：每个账号列出 Agent、套餐、状态（激活、`paused_until`、`expires`）、各池和窗口的已用量、最后记录的重置时间、按周期推算的下一次重置（来源暂时查不了时也能看到）、重置卡，以及可选字段 `renews_on`（订阅续费日，私有 `accounts.toml` 里手填）。推算时，5h 加 5 小时，weekly 加 7 天，monthly 按上一个窗口的长度，并标 `projected`。 | — | 价格和实际额度归 P8。 |

## 三十三、P5 自查记录

- **范围**。任务 31–40 对应第一节和 JAR-36、JAR-37、JAR-44、JAR-51。五本手册含版本检查、事后验证及回滚。P3 的 agyw 启动和 P4 的事件、分级、投递、回执与心跳有对应接续点。
- **来源**。核对了 0010 §5.2、§10、§11，0011 第八、十二、十五节及 P2–P4 接口。本机工具帮助、已安装的 Codex 切换脚本、GrokSwitch README 和 OPS 手册、agyw 0.3 README 与 repair-agy-access Skill 提供行为依据。[JAR-36](https://linear.app/jarvanai/issue/JAR-36) · [JAR-37](https://linear.app/jarvanai/issue/JAR-37) · [JAR-44](https://linear.app/jarvanai/issue/JAR-44) · [JAR-51 与实测评论](https://linear.app/jarvanai/issue/JAR-51)
- **实测边界**。JAR-51 已有隔离 worker 证据，整体方案 A 需完成四项实验及一小时观察。Codex 全空闲与邮件唤醒、Grok 只读额度与锁覆盖、DSH harness 权限和代理结构均列为实施验收。
- **决定同步**。D22–D31 已落入第三十二节和对应任务。任务 33 保留 D23 的命令核实与 ask 路径。任务 33、35、39、40 写明 D24 的续跑和保护终端范围。任务 39 覆盖 D22 分阶段授权和 D31 每日汇总。
- **实现选择**。手册采用 Markdown 和 TOML，首版范围用闭区间，复用 P3 argv 和 P4 SQLite，汇总按本地日期去重。
- **验收**。本次交付实施计划。账号状态、Human 正在用的会话与 Linear 工单未做写操作。实现者执行各任务的夹具和隔离验收，再核对整体验收。

## 三十四、agy 无感切换自动化（JAR-51）

2026-11-20 的方案 A 首次实机切换恢复了八个原 tab，回答了实验 2、3、4 在该批会话里的问题。实验 1 和完整的一小时凭据观察仍待验收。命令负责能可靠核验和执行的步骤。涉及交互画面、输入内容或 Orca 拦截且脚本无法可靠处理时，交付 `skills/agy-global-switch/SKILL.md`，由获准的 agent 按步骤操作并调用子命令。两种执行方式沿用同一份计划、状态和检查点。版本、权限或证据缺失且无法安全交接时，走任务 40 的方案 B。[实机复盘](../runbooks/2026-11-20-agy-global-switch.md)

### 任务 41　只读盘点、计划和确认

**文件**。新增 `opena2a/cli_agy.py`、`opena2a/ops/agy_switch.py`、`skills/agy-global-switch/SKILL.md` 和对应测试。复用 `opena2a/daemon/orca.py` 的 Runtime、Run 和终端归属证据。

**接口**。

- `opena2a agy switch --to '<agy-free>' --plan [--scope default-home|all-agy] [--json]` 只读预览。默认 `default-home`。输出匿名 tab 序号、各状态及阻塞原因、受影响的 HOME 和路由范围、需要获批的写操作及恢复顺序。
- 去掉 `--plan` 后，前台进程盘点并等待空闲，出具带有效期的计划 ID 后停在检查点 A。已核验的 rootorc 或持有 Human 明确同意的执行方按 D36 调用 `opena2a agy switch --confirm <plan-id>`，沿可信控制通道把确认交给原进程。批准绑定当前计划的 Runtime、目标、范围、终端集合、账号配置版本及步骤。
- `opena2a agy switch --plan-id <plan-id> --step <step> [--tab <tab-ref>] --json` 使用同一执行器和当前计划分步执行。只接受任务 41–46 声明的步骤。用 `status` 读取匿名 tab 引用、固定状态码和当前可执行步骤。命令遇到需人工判读的状态时停在当前步骤并给出交接原因，Skill 处理后调用对应的 `check-idle`、`check-exit` 或 `check-restore`。步骤走原进程的可信控制通道。需要操作者观察的证据经同一通道只传固定状态及经核验的操作者身份。执行器仍独立复核能机器验证的前置条件，结果不明时继续暂停。回执附计划 ID、步骤、匿名 tab 和结果，供 Skill 接续及重试前核对。

**实现**。

- 按进程实际 HOME 归类默认与隔离会话。按 PID 和启动时间、父链、前台进程组、原 shell 和 Orca tab 核对绑定。从 argv、agy 或 Orca 记录核验对话 ID。待确认提示、状态不明和 `account_home_unknown` 均阻塞受影响的全局范围。盘点只用已核验无副作用的接口和缓存。额度不足以出计划时列缺项，交获准阶段补查。
- 命令用单调时钟等待活跃回合，默认上限 30 分钟。结构化状态不足时，Skill 按画面判据区分真忙、撞限停住、后台定时器及待确认提示。仅有 agent 定时器时须另有空闲提示符、无活跃回合且无真实待确认的证据。结果交给 `check-idle` 复核终端绑定和最新状态。超时、归属变化或 Orca 失联时停止并列出阻塞项。新计划重新等待并确认。
- 检查点 A 适用于所有会话退出。确认只消费一次。拿到同一凭据存储的互斥锁后重新核验绑定、账号配置和授权，也在每次输入与账号写入前复核。限制已知入口新开受影响会话，手工入口由维护窗口操作者协作。无法限制并核验进程集合时停在检查点。私有记录保留计划 ID、确认和撤销、固定状态码及步骤回执。恢复所需 argv 和对话 ID 仅进仓库外的受限恢复清单。

**测试**。用假时钟、进程树和 Orca 替身覆盖默认及隔离 HOME、父链或 PID 换绑、真忙、仅定时器、超时、归属不明、计划过期、伪造或重复确认和同一 HOME 并发。覆盖 Skill 交接时过期回执、错 tab 和所需证据缺失。确认前及预览模式的账号、终端和配置写入计数均为零。

**验证**。运行 CLI、Orca 状态及 agy 切换单测。用获准的隔离 Runtime 证明确认身份可核验后才开放应用模式。

**提交**。`feat: inventory agy switches and require a scoped confirmation`。

### 任务 42　保护输入并退出已确认的会话

**文件**。扩展 agy 切换执行器、Orca 适配器和测试。在 `skills/agy-global-switch/SKILL.md` 交付判读输入框、草稿、粘贴块和分步退出的操作步骤。复用任务 41 的计划、授权和逐 tab 恢复元数据。

**实现**。

- 命令 `exit` 仅对获准的 tab 执行可核验的正常 `/exit`。无法可靠判断输入状态时请 Skill 接手。Skill 识别 `[Pasted text #N +M lines]`，暂停并请 Human 自行保存或提交，再重新盘点。跳过的默认 HOME 进程仍会阻塞切换。Human 自开的 tab 和 rootorc 自己的终端由各自操作者处理。
- Skill 指导有可用隐私通道的操作者在 Esc 前捕获完整可读草稿，清理后核对空输入框。若 Esc 后画面少一行，以清理前快照为准。边界不明时交操作者核实。可读草稿留在负责捕获和回填的同一受保护本机进程内存。跨进程及检查点只传计划 ID、确认和固定状态码。正文不得进入 agent 对话上下文、工具转录、日志、argv、恢复清单或磁盘。若没有经实机验证的隐私通道，Skill 在退出前请 Human 自行保管和回填。内存进程异常时标记草稿状态未知并通知操作者。
- 遇到 `agent_prompt_blocked`，Skill 先核实是已消失的模式横幅留下的过期标记，确认当前没有真正待确认的提示。只有能即时核对同一 tab、前台进程、空输入框和写入结果时，才可走任务 40 的退出例外。先写入 `/exit`，读屏确认框内只有它，再单独发回车。发现真实提示、输入变化或提交结果未知时暂停并核查。Skill 操作者须在当前计划的退出授权内操作。
- 命令或 Skill 均保留原 tab。Skill 操作后调用 `check-exit`，由命令核验原进程消失、原 shell 回到前台。全部退出前发现阻塞或确认被撤销时，在已核验的原账号恢复已经退出的会话并回填草稿。部分退出、提示变化和解绑各有回执。

**测试**。覆盖暂缓粘贴块、内存草稿和 Esc 少行、无正文落盘或输出、真实确认提示、过期横幅、分步提交间出现其他输入、超时结果未知、进程失联及部分退出恢复。确认无关或受保护的 tab 收不到写操作。

**验证**。用替身覆盖输入状态和回执。用获准的临时 tab 核实真正的 hook 拦截、输入回读和转录隐私属性。

**提交**。`feat: preserve agy drafts and guard session exits`。

### 任务 43　导入、切换、账号验证与回滚

**文件**。扩展 `opena2a/ops/agy_switch.py`、切换测试和 `P-agy-global-switch`。复用 P2 额度观察和 P5 私有处置记录。

**实现**。

- 命令提供 `import`、`switch`、`verify` 和 `rollback`。Skill 在退出前取得 D36 的计划级批准。退出后用 `check-exit` 取得进程已清退的结果，再按计划调用账号步骤。命令使用固定 argv 和结构化证据执行，遇到状态不明停止。Skill 把阻塞原因带给操作者，待核查后从 `status` 继续。
- 账号写入前核验工具版本、原账号身份、执行授权和退出结果。目标快照返回 `forbidden` 时，先核实目标独立 HOME 可用，再由获准的操作者或执行器调用 `agy-auth import <isolated-credential-path>`，省略 `--activate`。前后比对账号数和账号集合，核实未改变激活态，额度查询恢复成功。账号集合变化或原账号核验失败时停下请 rootorc 处置。
- 用 `agy-auth switch <agy-free> --target cli` 切换。调用前取得对该凭据存储的独占权并确认无默认 HOME 旧进程。外部动作前记认领，完成后用事实核验结果。超时、异常退出或重启以当前身份和记录为准，结果不明交 rootorc。OpenA2A 通过经验证的工具或操作者取得身份匹配布尔值和文件修改时间，凭据及身份明文由本机工具处理。
- 恢复前核对 `agy-auth current`、默认 HOME 凭据身份、同一时段各所需池剩余百分比和未来重置状态，以及 `agy models`。未用窗口按查询时刻增加一个窗口长度，校验无需固定重置时间。认证和出口问题由 Skill 按 D26 通知 rootorc 执行代理修复，修复后再调用 `verify`。
- 检查点 A 的计划级批准包含原账号恢复和回滚触发条件。验证失败时先查当前身份，再按原范围空闲及退出检查切回 `<agy-pro>`，用同样的证据验证后恢复已退出会话及路由。回滚失败时保留清单并报告需操作者处理的项。已更新的快照保留处置记录，异常增项交 rootorc。检查点 B 由 rootorc 核对原因、回滚结果和修改后的验收标准。任何再次切换都从新计划及新确认开始。

**测试**。覆盖缺失或撤销 D36 批准、旧进程残留、目标快照过期、重复导入、账号集合漂移、切换结果未知、动态重置时间、身份或额度不匹配、部分恢复后回滚及回滚失败。

**验证**。用工具替身断言固定命令及顺序。在隔离 HOME 内用获准账号验证导入、CLI 作用域、对照方法和回滚。

**提交**。`feat: verify agy credential switches and roll them back`。

### 任务 44　在原 tab 恢复并续跑

**文件**。扩展切换执行器、`opena2a/daemon/orca.py`、`opena2a/daemon/delivery.py` 和相应测试。补齐 Skill 的原 tab 恢复判据、回填流程和续跑检查。

**实现**。

- 账号通过验证后，命令 `restore` 在获准的原 tab 和工作目录启动原 argv，仅补齐 `--conversation <id>`，保持已有参数的写法。Skill 协调需要操作者启动的 tab。原上下文或提示符需要目视确认时，Skill 引导操作者判读，再调用 `check-restore` 核对账号、进程绑定和历史恢复状态。核对失败、用户引导、模型不存在或目录信任提示交操作者。老进程报 `unknown model key … model not found` 时，操作者可用核验的模型新启进程并尝试续接。需更换对话时由 rootorc 决定交接。记录退出、启动和历史接回三个结果。
- Skill 引导在已验证且空的原输入框通过原隐私通道回填内存草稿，无回车，验证未提交后清除内存副本。通知 `check-restore` 草稿状态时只交固定状态码。未完成且无草稿、待确认或其他新输入的会话才进入续跑。把退出时清掉的定时器重设并入本次续跑指示。其他需重设但不需续跑的会话通知操作者。
- 命令 `continue` 按 D24 邮件优先，以原身份已核验的 Dispatch 和 Run 为目标。只有明确邮件未能续跑、切换已验证且输入框已重新核验时，才用一次终端提交例外。输入框需目视确认时由 Skill 核验，并经命令取得对当前事件和 tab 的一次认领后才可提交。结果未知则在 `status` 核对回执，明确前暂停。Human 自开的 tab 和 rootorc 自己的终端只通知。记录投递、会话确认和真正恢复活动三个结果。

**测试**。覆盖保持原参数、同一 tab 重新绑定、缺对话 ID、目录信任、空历史、草稿未提交、定时器重设、邮件成功或结果未知、明确失败后一次提交和保护终端。

**验证**。用临时 Orca tab 和获准的隔离 Dispatch 核实接回真实历史、邮件唤醒、终端回执和继续工作。

**提交**。`feat: restore agy conversations in place and resume work`。

### 任务 45　同步全部 agy 工作的独立会话和 P3 路由

**文件**。扩展切换执行器、P3 启动与推荐检查和测试。更新 `P-agyw-launch` 的迁移和回滚说明。

**实现**。

- 命令 `routes` 按计划预览、核验及执行获批的 P3 配置、额度刷新和路由复查。Skill 协调隔离会话的操作者，待命令确认不再有阻塞会话后衔接账号步骤和路由复查。
- `default-home` 处理使用默认 HOME 的进程和激活账号。`all-agy` 额外盘点其他账号的独立 HOME 和现有 P3 路由。确认时绑定私有 `accounts.toml` 中各账号原有和拟写入的 `paused_until` 日期，以及每个受影响的隔离会话的操作者、关闭或迁移方式。其他账号只暂停到获批日期，按 P5 D32 的 `R-account-paused` 到期规则自动恢复资格，额度重置后可继续使用。保留 `agyw_profile`、`tracked` 和其他配置。按 D28 保持本机 profile 解析。D30 的认证失败仍只进入告警。
- 在受影响的启动入口暂停放行期间，由操作者完成已确认的隔离会话退出或迁移。目标账号名下的独立会话可保留。隔离 HOME 间的对话搬迁由 rootorc 处理，默认 HOME 的同 tab 恢复证据只适用于同一 HOME。任何非目标账号的隔离活跃会话或未知归属阻塞全范围成功。
- 合入含 D32 和 `paused_until` 的 P5 后复用现有解析及推荐规则。加锁核对配置版本，只写已批准的暂停日期。启动时复核暂停状态，拦住计划前生成的旧推荐。在暂停期间刷新额度并检查 P3 主推荐、备选和启动身份，只有目标账号可接 agy 工作。目标无法满足请求时显示无可用 agy 路由。日期过后按常规路由规则重新评估其他账号。
- 回滚只恢复已变更账号原有的 `paused_until` 值或缺省状态，核对并发变化，刷新额度，复查路由。保留操作者尚未恢复的隔离会话。配置冲突由 rootorc 合并核对。

**测试**。覆盖两种范围、旧独立会话仍活跃、未知 HOME、暂停期间旧推荐被拒、日期到期恢复资格、配置保留、目标仍可路由或无可用路由、刷新失败、配置并发及暂停日期回滚。

**验证**。用 P3 路由替身覆盖候选和启动时复核。用获准的隔离账号核对默认 HOME 以外的实际会话边界、推荐与迁移后的账号归属。

**提交**。`feat: align agy isolated sessions and routing with switch scope`。

### 任务 46　写回观察与上线验收

**文件**。扩展切换状态和测试。更新两本 agy 手册及 JAR-51 验收记录。在 `skills/opena2a-a2aops/SKILL.md` 说明如何通过 harness 接入 agy 切换 Skill。

**实现**。

- 命令 `observe` 在切换或回滚后立即、恢复后及至少一小时内按有界周期采集凭据修改时间和身份匹配结果。时间变化时重新核验身份。只持久保存匿名匹配状态、采样时点和固定错误码，独立于处理草稿的进程。结果区分已恢复、观察中、观察缺失和写回。观察中断显示证据不足。发现旧身份写回时，执行器按授权暂停受影响的启动，Skill 根据回执通知 rootorc，按已审批的检查点和回滚流程处置。
- 后续 a2aops 复用同一个 `agy-global-switch` Skill。按任务 37 用事件号在 harness 中关联计划，只使用已验收、按事件和步骤限定的接口与脱敏回执。缺 rootorc 批准时可按 D36 询问 Human，通过已核验的本机 Orca CLI 记录答复。读屏、草稿与受保护 tab 仍由获准的本机操作者处理，切换执行器复核授权后执行账号写入。缺可核验的执行通道时，a2aops 将操作交给本机操作者。
- 先用无真实凭据、网络或 Orca 写入的替身测试等待、外部失败后的状态重查、并发、崩溃边界、授权、隐私、回滚和一小时观察窗口。替身覆盖状态机，实机负责证明 agy 和 Orca 的外部行为。
- 实机使用两个获准的测试账号、隔离 HOME 和获准的临时 tab。证明文件回退、keyring、软链和环境覆盖均隔离后，再运行实验 1 的受控旧进程刷新。复核实验 2–4 的跨项目会话、空闲和回切路径。验收至少两个原来有工作的 tab 恢复，核对一次草稿回填、粘贴块挂起、受保护 tab 和续跑去重。检查模式横幅、定时器、路由范围、回滚和一小时凭据观察。另验收结构化命令交棒给 Skill 后从同一计划继续，以及 a2aops 越权调用会被拒绝。测试报告只保存脱敏状态。
- 以首跑报告作为已观察到的人工操作证据。各步骤通过实机验收后，按本节的已定规则开放相应自动化。判读或输入通道仍无法稳定验证的步骤交付为 Skill 流程。强制隔离实验与任何经单独批准的真实默认 HOME 验收分别记录。

**验证**。运行 `python -m unittest discover -s tests`、`python tests/check_package.py` 和 `python scripts/privacy_scan.py --all`。实机结果写入仓库外的私有验收报告并记录每项可复核的结论。

**提交**。`test: verify agy switch recovery and credential observation`。

### rootorc 的决定（已定）

| 决策 | 采用的规则 |
| --- | --- |
| D22 账号写操作与计划确认 | 第三十二节记录了逐项授权的原决策。本节的 agy 切换计划采用 D36，登录仍交 Human。 |
| D24 保护终端、分步退出和续跑（已定） | Human 自开的 tab 和 rootorc 自己的终端由各自操作者处理，命令和 Skill 对这些 tab 只通知。续跑邮件优先，沿用 P5 的一次终端提交例外。分步退出仅用于任务 40 的获准范围和已核验的过期标记。 |
| D26 认证故障时的代理操作（已定） | 切换暂停，Skill 给出修复建议，代理修复脚本仍由 rootorc 执行。随后用命令重新验证。 |

### 审查后的修复

- **D36 计划级批准与全局撤销（Human 已定）**。检查点 A 展示目标、范围、受影响会话与完整步骤。Registry 内任一已核验的 rootorc 可批准当前计划，各自须绑定到本机 Orca Run 的协调终端，缺绑定或冲突时拒绝。没有 rootorc 批准时，执行方先问 Human「是否授权这次切换」，得到明确同意后，从提问的本机 Orca 终端用 `--approved-by human` 提交，私有记录保存终端和提问时间。Human 用自然语言答复即可。
- D36 的一次批准覆盖整份计划。`--revoke <plan-id>` 停止该计划的退出、导入、切换、路由变更与续跑等前进步骤。执行器在每步写操作前复核授权。已批准的计划仍可回滚和恢复原账号。再次切换须建新计划。
- 发现写回后可凭原绑定退出已恢复进程并在同一计划回滚。启动暂停以持久化的 hold 和计划 ID 为准，rootorc 核对当前账号后可解除。全范围回滚的路由恢复包含在计划批准内，恢复暂停日期成功后才发布账号验证结果。
- 盘点跳过范围外的已识别隔离 HOME，对范围内会话保留 Orca 与进程绑定核验，前台子进程占用时等待。人工恢复允许在原 tab、HOME、目录及对话内采用已核验的模型，自动发送的恢复命令过滤控制字符。
- 补齐 Skill 中的过期横幅、隔离会话退出顺序和草稿证据。终端续跑在认领前核对能力，读屏兼查折叠粘贴标记，退场区分 PID 重用，账号验证区分额度探针失败并兼容基础模型名。
- 回归测试使用替身和临时状态文件，覆盖缺失终端绑定、撤销授权、路由回滚失败，以及写回、退场、回滚和解除暂停的完整流程。

## 三十五、P6 迁 AH、会话搬迁与 rootorc 交接：全局约束

P6 交付共享的只读会话层、兼容 AH 的四个交接命令、Claude Code 同会话搬迁，以及 rootorc 额度预警、备份和接管。依赖 P4 的观测和投递、P5 的手册和批准机制。搬迁保留同一会话及原生恢复能力。交接由继任会话读交接说明和原会话此后公开的对话，可以跨 Agent。范围见 0010 §5.3、§10.5、§10.7。[JAR-31](https://linear.app/jarvanai/issue/JAR-31) · [JAR-38](https://linear.app/jarvanai/issue/JAR-38) · [JAR-49](https://linear.app/jarvanai/issue/JAR-49)

- 搬迁须由操作者为每次迁移显式发起，且在写操作前取得 D36 的当前计划批准。D24 的常规投递规则覆盖 Human 自开的 tab 和 rootorc 终端。JAR-49 的唯一输入例外是向已核验的被搬迁 Agent 提交一次 `/exit`。a2aops 在搬迁中只上报。启动用 Orca 新建 tab 的入口，目录信任交操作者处理。
- D36 允许 Registry 内任一已核验的 rootorc 批准。缺 rootorc 批准时，从同一可信 Orca 终端问 Human 一次，收到明确的自然语言同意即可提交。批准覆盖当前计划及其中列出的回滚动作。写前复核，撤销后只允许既定回滚，范围变化时生成新计划。
- 真实账号名、邮箱、会话内容和会话 ID 限于仓库外的本地数据。会话原文、恢复参数和备份受文件权限保护。通知和公共回执限固定状态码、占位符与事件引用。仓库夹具全部合成。

## 三十六、P6 Review Focus

1. **AH 兼容与来源**。安装后的旧命令复用同一实现。确认搜索退路、公开对话裁剪和原生恢复所用证据各自满足既有契约。迁入前检查来源、许可声明和夹具。
2. **搬迁写入边界**。用真实版本确认空闲、进程身份、会话 ID 和目标 worktree 的判据。审查批准与撤销、单次退出、退出落盘后的备份、同名文件保护、崩溃后重查、绑定回读及旧 tab 的关闭条件。
3. **额度与接管**。核对 Claude 额度窗口、独立的会话归属证据、同订阅多 rootorc 的分配和暂停账号的排除。验证接管后 Run、Registry 名字与任务归属一致，且旧协调者失去消费权。按 D39 核对额度读数陈旧时的告警与备份等待行为。
4. **失败可恢复**。覆盖 Orca 回执未知、Registry 冲突、信任提示和备份启动失败。对有歧义的写入先读回再重试，让事件与私有恢复记录能定位当前阶段。

## 三十七、P6 文件结构

| 路径 | 职责 |
| --- | --- |
| `opena2a/sessions/` | AH 的五个读取适配器、统一会话事件和只读搬迁适配契约 |
| `opena2a/handoff/`、`opena2a/__main__.py`、`pyproject.toml` | 四项交接能力、兼容入口、共享实现与安装清单 |
| `opena2a/cli_session.py`、`opena2a/ops/session_relocate.py` | 搬迁命令、计划、执行和恢复 |
| `opena2a/ops/rootorc_handoff.py`、`opena2a/daemon/`、`opena2a/quota/` | 备份选择及接管、事件与投递、Claude 额度及归属证据 |
| `opena2a/data/playbooks/`、`skills/opena2a/SKILL.md` | 手册索引、版本范围、使用流程及人工接续 |

## 三十八、P6 任务

### 任务 47　固定 AH 迁移基线（JAR-31）

- **第一步由 rootorc 决定后执行（D37）**。先在 AH 提交 `SKILL.md` 和 `references/continuation-reading.md`，将 `*.egg-info/` 加入 AH 的 `.gitignore`，生成物仅留本机。提交后用该 SHA 作为迁移基线。
- **实施**。清点五个 adapter、四个命令及别名、格式、退出码与依赖。核对两仓库的许可声明，为复制的 AH 文件保留适用的许可和来源记录。真实 benchmark、实机测试数据及打包生成物留在源仓库或私有位置。把兼容基线落实成仅使用合成输入的测试。
- **测试**。`test_ah_migration_baseline` 对照基线记录验证五家输入、四个命令的代表性输出和错误路径，且提交清单没有真实会话或打包生成物。

### 任务 48　共享会话读取与搬迁适配契约（JAR-31、JAR-49）

- **接口**。在 `opena2a/sessions/` 迁入 Claude Code、Codex、Antigravity、Cursor、Grok 的定位和解析，保留 provider 别名、显式文件和会话目录入口，产出按适配器契约排序的统一回合。搬迁用独立的精确定位，返回主文件、需搬移或原地保留的关联文件、原生恢复参数和验证所需证据，或返回需交接。路径与参数仅限本地执行器内部。
- **实施**。兼容读取可保留 AH 的历史回退。搬迁要求源 worktree、实际配置目录、进程和会话 ID 唯一对应，模糊匹配、历史索引和解析结果仅可用于读取。Claude 实现搬迁适配。后续按 Codex → agy → grok → cursor-agent → DSH 的顺序，在隔离 worktree 实测跨目录同 ID 恢复；不能恢复就走交接。DSH 的读取适配留给后续阶段。
- **测试**。`test_session_adapters_normalize_five_providers` 检查格式、顺序、别名及读前后文件一致；`test_relocate_requires_exact_session` 覆盖重名、历史回退、定制配置目录和不支持的适配器。

### 任务 49　交接命令与安装兼容（JAR-31）

- **接口**。`opena2a handoff {handoff,continue,distill,search}` 与旧命令 `session-handoff`、`session-continue`、`session-distill`、`session-search` 使用同一实现，保留已有参数、输出格式和返回码。通用旧入口的安装交接见 D38。
- **实施**。迁移 AH 的交接 envelope、蒸馏和搜索实现。沿用 agentsview 优先及 embedded FTS5 退路和显式引擎选择。默认索引置于有权限保护的私有数据目录，保留显式 `--db`。移植 AH continuation 阅读约定，保留公开用户消息与回复，长输出用私有缓存按页读取并核对覆盖范围。接管读取从交接锚点后开始，按原会话 provider 选 reader，AO 支持时沿用其分支感知读取。
- **测试**。`test_handoff_legacy_commands_match` 对照旧命令和新入口的成功、错误及退出码；`test_continue_public_dialogue_and_checkpoint` 覆盖锚点后公开对话、分页和内部内容过滤；`test_search_fallback_keeps_private_index` 覆盖 agentsview 不可用、显式引擎和索引位置。用安装后的 wheel 验证入口。

### 任务 50　Claude 搬迁预检与批准（JAR-49，分期 2）

- **接口**。`opena2a session relocate --terminal <handle> --to <worktree> [--dry-run]`。预览列出脱敏文件类别、Orca 操作、源与目标归属以及验证和回滚项。应用模式出具计划 ID，按 D36 经同一可信通道确认或撤销。
- **实施**。在 `opena2a/data/playbooks` 注册 `P-session-relocate`，以手动手册为步骤依据，并用已实测版本设置范围。复用 P5 的 Runtime、进程归属、空闲与输入框检查。核对源和目标不同且属当前 Runtime、源 tab 独占、Claude 已空闲且无活跃工具、后台任务、草稿或待确认。计划绑定会话、终端进程身份、启动参数、目标、文件冲突和 Run/Registry 原绑定。遇未知状态转人工处置并重做预检。[Claude 手动手册](../playbooks/P-session-relocate-claude.md)
- **测试**。`test_relocate_dry_run_and_busy_session_are_read_only` 断言预览、忙碌、版本不符、重名和状态未知时写入次数为零；`test_relocate_approval_is_bound_to_plan` 覆盖任一核验 rootorc、Human 明确同意、未批准、撤销、换绑和过期。

### 任务 51　执行、验证与回滚 Claude 搬迁（JAR-49，分期 2）

- **实施**。锁定该会话和目标。先备份，再经授权提交一次 `/exit`，核对旧进程确已退出且末尾已落盘，更新备份后移走 JSONL。按会话 ID 索引的 `file-history`、`session-env` 留原位，保持历史索引。将项目 memory 中目标缺少的文件合入目标，同名保留目标并报告冲突。
- **验证与恢复**。在目标 Orca 新 tab 用 Claude 原生 `--resume` 和原模型、权限、effort 恢复。用新进程的会话记录、目录和可读上下文验证同一会话。对原 Run coordinator 按 Orca 支持的方式从新协调终端运行 `run-use`，沿现有 A-O Registry 路径以原名更新句柄和 worktree，回读两者后才关闭旧 tab。若某步失败，先确认试开的进程已退出，再恢复 JSONL、撤销本次新增的 memory 文件，并按读回结果恢复原绑定，在旧 tab 由操作者恢复原会话。写结果未知时保留恢复记录和备份，重读双方状态后再继续或回滚。
- **测试**。`test_claude_relocate_preserves_session_and_memory` 核对退出后新增记录、同 ID、原 argv、保留目录及同名 memory；`test_relocate_failure_keeps_old_tab_and_restores_files` 在移动、恢复、Run/Registry 回读及重启边界注入失败，断言无重复退出、无覆盖和无提前关 tab。

### 任务 52　Claude 额度预警与每个 rootorc 的备份（JAR-38）

- **额度事实**。已用本机 `orca account list --json` 的脱敏投影核验 `rateLimits.claude` 当前有 `status=ok`、`updatedAt`、`session` 与 `weekly`，两窗有 `usedPercent` 和 `resetsAt`。P2 的 `quota/orca.py` 已映射到 `default` 池的 5h 和 weekly。本机私有配置只有一个跟踪中的 Claude 项，SQLite 中两窗来源均为 Orca，检查时缓存已过期。复用 P2 定时采集和新鲜度判定。现有 `latest_active` 只含 Codex、agy、Grok，Claude 的单账号归集要结合该 Runtime 和 rootorc 启动归属才能用于自动触发（D39）。
- **触发与选择**。按 Registry 的 rootorc 身份建事件并核对其当前 Run，新鲜的 Claude 5h 已用 ≥90% 或周已用 ≥95% 即启动获批的备份流程。共用订阅可同时触发，每个 rootorc 单独保留一份备份，双窗连续触发、服务重启和并发轮询合并到同一次尝试。沿用 daemon 事件、投递阶梯、回执和操作认领。证据不足时向 rootorc 请求核对。
- **启动**。按 agy Opus 5.5（仅 Ultra）、agy Carbon high、agy Hydrogen xhigh、Codex Astra 顺序检查已核验的模型、额度池和本地独立启动条件。复用 P3 的 `R-account-paused`、`paused_until` 和可用额度判据，在出计划和真正启动时都检查。当前用于 Opus 5.5 的 Ultra 路由暂停至 11-26，直接由私有配置生效。遇池将尽或容量不足时按序向下，为各 rootorc 独立分配（D42）。agy 经 `opena2a agy-launch` 和 `P-agyw-launch` 启动隔离 profile，Codex 用已核验的 Orca 启动方式。为可接管同一 Run 的备份创建独立新 tab，启动确认后由原 rootorc 写入私有交接。
- **测试**。`test_claude_backup_thresholds_require_fresh_attribution` 覆盖等于阈值、各窗独立触发、陈旧或重置后数据、订阅归属不明；`test_backup_routes_skip_paused_and_exhausted_pools` 覆盖 Ultra 限制、暂停日期边界、池将尽和多 rootorc 分配；`test_backup_start_is_once_per_rootorc` 覆盖双窗、并发、未知创建回执和服务重启。

### 任务 53　交接后接管同一 Run（JAR-38）

- **接口与流程**。备份就绪后原 rootorc 用 `handoff` 留下任务状态、已决定事项、未完成事项和精确阅读锚点，事件只引用私有交接记录。确认原 rootorc 撞限后，备份先读交接和锚点后的公开对话。缺交接时按 G1 读最后已核验锚点后的公开对话，无锚点时读当前段，记录 `handoff_missing` 并通知 Human，依已获批准的计划接管。
- **绑定**。备份从自己的已核验终端使用 `orca orchestration run-use --id <run> --from <handle>` 接管原 Run。Orca 禁止所属或祖先 Run 的 worker 执行接管，启动阶段即验证备份具备独立协调资格。保留既有 Task、Dispatch 及邮箱，读回新 coordinator 后让 A-O Registry 原名改指备份并核对原绑定已失效。若 Orca 成功而 Registry 写入失败，先核对两边的当前绑定和请求回执。仅在归属仍与本次计划吻合时按获批路径恢复，否则停在冲突状态交给 rootorc。
- **通知**。使用 P4 的 Run 邮件和 Human 通道记录就绪、接管和失败。获批计划撞限后的独立备份按 D43 唤醒，D24 保护其他终端。原 Claude 额度恢复后由现任备份继续协调，下一次更替走正常交接。
- **测试**。`test_rootorc_takeover_preserves_run_tasks_and_name` 检查阅读锚点、同 Run、既有 Task 和 Dispatch、旧协调者失效；`test_takeover_is_fenced_and_never_returns_on_reset` 覆盖权限拒绝、Run 已被其他人接管、Registry 冲突、重试、账户重置后保持现任。

## 三十九、P6 取舍与验收

- 共用会话定位和标准化，写操作放进有版本范围的手册与操作模块。保持正常协调角色优先走 Claude，备份路由仅用于 JAR-38。配额准备和协调者变更必须有各自的可读证据。
- 首轮验收用合成 Claude 会话和隔离 worktree，走真实 Orca 的迁移成功和回滚。用合成额度触发一组共享订阅的备份，至少复核一个隔离 Run 的交接、接管、Registry 回读和额度恢复后继续协调。真实版本按获准目标环境现场复核。计划审查完成后按任务提交，运行 `python3 -m unittest discover -s tests`、`python3 tests/check_package.py` 和 `python3 scripts/privacy_scan.py --all`。实机记录只存私有脱敏结果。

## 四十、P6 留给 rootorc 的决定

| 决定 | 选项 | 推荐 |
| --- | --- | --- |
| D37 AH 基线提交 | A. rootorc 先在 AH 提交待迁文档与忽略规则，再固定 SHA。B. 将本地未提交内容整合到 OpenA2A 的迁移提交。 | A。可独立复核来源，生成物由 AH 的忽略规则处理。 |
| D38 同名命令的安装交接 | A. 四个 `session-*` 保持兼容，AH 退役时交接通用 `session`、`handoff`、`agent-handoff` 入口。B. 第一版同时安装所有旧入口。 | A。先在独立环境验收四个入口，再核对卸载 AH 和安装 OpenA2A 的顺序，确保脚本最终指向 OpenA2A。 |
| D39 Claude 会话绑定额度 | A. 复用 Orca，只对已经证实共享同一订阅的单账号配置自动触发。B. 先扩 P2 的 Orca 账号身份关联，支持多登录和不同 profile。 | A。现有来源已有两窗读数，单订阅可先验收。遇映射不明就保留人工预警。 |
| D40 自动备份的批准时机 | A. 撞限前批准按 rootorc 绑定的具体计划，服务在条件达成时自动拉起并依获批步骤接管。B. 阈值到达后再由 rootorc 或 Human 批准。 | A。沿用 D36 的计划范围和撤销，给原 rootorc 留出写交接的时间。计划变化时重新批准。 |
| D41 Run 与 Registry 的中间状态 | A. 先核对 Registry 可绑定，转 Run 后更新 Registry，部分失败按两边实际归属恢复。B. 先改 Registry 再绑定 Run。 | A。新 Registry 指向发布时，新协调者已能接收既有 Run 的工作。 |
| D42 备用池将尽的判据 | A. 用 P3 新鲜容量和耗尽预测形成下切依据。B. 为备用池另定固定百分比。 | A。利用不同池和窗口已有的余量证据，用合成多 rootorc 分配测试固定下切行为。 |

## 四十一、仅需 Human 决定的事项

1. 隔离验收通过后，是否允许对正在使用的 rootorc 会话做一次 dogfood。若允许，由 Human 指定项目和维护时段。建议先验收隔离 Run 和临时 worktree。
2. 若备份尚未完成账号登录、服务条款、数据使用或目录信任选项，由 Human 在目标 profile 的初次设置中作答。建议先完成要用于首跑的 profile，避免在备份流程中途等待。

## 四十二、P6 rootorc 的决定

| 决定 | 结论 |
| --- | --- |
| D37 AH 基线（已执行） | 采用 A。rootorc 在 AH 本地提交了 `SKILL.md`、`references/continuation-reading.md` 及 `.gitignore` 的 `*.egg-info/` 规则，迁移基线为 `1c3b67b18036954751a7705f50f590005d9abc06`。 |
| D38 安装交接 | 采用 A。先在隔离环境验证四个兼容入口。通用旧入口留到 AH 退役时交接。 |
| D39 Claude 额度 | 采用 A。使用 Orca 读数和已核实的单订阅归属。实测日常刷新间隔。超过既有新鲜度窗口时发固定码的额度陈旧事件给 rootorc，自动备份继续等待新鲜证据。 |
| D40 批准 | 采用 A。同一份计划按 D36 由任一已核验的 Registry rootorc 或 Human 批准，覆盖到阈值时拉起备份和撞限后接管。计划变化须重新批准，批准可以撤销。 |
| D41 写入顺序 | 采用 A。核对 Registry 前置条件后先转 Run，再更新 Registry。部分失败按两边实际归属恢复。 |
| D42 下切依据 | 采用 A。使用 P3 的新鲜容量和耗尽预测，按已定顺序选下一档。 |
| D43 独立备份唤醒 | 接管前的独立备份没有 Run 邮箱消费者，结构化邮件也不会唤醒空闲 Agent。已批准且确认撞限后，用计划专属标题与 incarnation 核验备份，复用 P5 的空闲和空输入框检查，向该备份提交一次固定的 `opena2a rootorc takeover --plan-id <id> --prepare`。回执阻塞、未知或核验失败就交 Human，原操作由计划记录保证只尝试一次。所有结果在同轮经 Human 通道发出 `rootorc_takeover_due`，其他终端继续受 D24 保护。 |
| D44 Agent 工具调用者识别 | 沿同一用户的 `ppid` 链跨 tty 和会话查找首个与已连接本机 Orca pane 匹配的有 tty 会话首进程 A，复核进程 key、祖先关系与 pane。仅 A 匹配，或恰有 A 和独立的 Orca shell S 匹配时才接受。双首进程情形要求 S 的祖先无 Orca 终端标记、A 并非 S 的后代，且 A 的启动时间不早于 S。调用者链上的其他终端标记、更多匹配进程、父进程复用或端点变化均拒绝。Orca 提供 `rootProcessId` 时须匹配 S，单首进程时须匹配 A。切换、迁移、备份、交接和接管共用调用者核验，Registry 继续判定 rootorc 身份。 |
| D45 Claude 包装器迁移 | 复用 D44 的进程绑定，分别记录 Orca shell S 与 Claude 进程 A。以 A 自己的 tty 和会话核对忙闲与 MCP 子进程。A 消失且 S 回到前台后才能移动。直接启动和包装启动都从 S 的 PATH 核验当前用户所有的普通可执行文件 `claude`，入口及所在目录均不得允许组或其他用户写入。保留已核验参数和会话 ID，版本仍用内层 Claude 核验。恢复前从目标 shell 的 PATH 复核获批入口及文件身份，包装启动禁止以内层二进制恢复。入口缺失、为符号链接或核验失败时返回 `launcher_unverified`。预演只展示 `wrapped` 或 `direct`，手工回滚恢复同样使用已核验的入口。 |
| D46 Claude 入口信任与复核 | 直接启动和包装启动都取 S 的 PATH 中首个 `claude`，按 `realpath` 解析至最终目标，最多 40 个链接并拒绝环。链接、目标及经过的目录归当前用户或 root 所有。目标是当前用户可执行的普通文件。目录和目标不得有 other 写权限，受信任所有者的 sticky 目录可以例外。包装入口与内层 Claude 可执行文件必须是不同的文件。组写或 ACL 授予其他用户或组的有效写权限允许通过，预演和待批准计划只用布尔值 `launcher_shared_write` 提示，不披露路径或用户名。私有计划固定每一级链接的设备、inode、修改时间、大小和链接目标原文，以及最终文件的设备、inode、修改时间、大小和模式位。启动前复用 D45 的目标 shell PATH 复核，逐项比对。核验失败报 `launcher_unverified`，获批后入口变化报 `launcher_changed` 并停止启动。文件和绑定仍可回滚，手工恢复同样按 D46 核验入口。 |
| D47 Claude 恢复环境和首次使用界面 | 私有计划记录源 Claude 进程的 `HOME`、`CLAUDE_CONFIG_DIR` 和 `ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR` 的原始值和存在状态。恢复和回滚后的手工启动使用源值，移除源进程未设置的变量。真实配置根仅用于文件操作和核验，启动前按源值复核配置根，不一致报 `claude_config_unverified`。预演和状态以 `config_env` 报告 `inherited` 或 `explicit`，省略路径。替换终端出现主题选择、首次使用、登录、项目信任或找不到会话的提示时，状态记为 `replacement_onboarding` 并建议回滚。停止迁移并保留源终端，替换终端不接收输入。 |
| D48 agy 默认 HOME 重启切换 | 实验 1 观察到切换约 66 分钟后，旧 agy 进程刷新并写回其内存中的原凭据。默认 HOME 下的全部旧进程必须退出后才切换。计划与 Human 确认须同时明确 `--operator-proxy`，rootorc 在首个 Human tab 退出前先通过飞书通知 Human。沿用 D44 将每个默认 HOME 进程绑定到一个已连接的本机 Orca tab，未匹配进程只报数量。首个退出前同轮核验所有默认 HOME tab 空闲、无排队输入、后台任务或待确认提示，逐 tab 退出前复核。隔离 HOME 仍由操作者处理。折叠粘贴和不可完整读取的草稿在任何退出前报告句柄，完整可读草稿保存在 executor 内存。工具仅清草稿用 Esc、核验并分步提交 `/exit`、在原 tab 启动续接命令和无 Enter 回填草稿。回填经匿名 stdin 和本机 Orca CLI，去掉控制字符并使用 bracketed paste，回读草稿或相符的折叠标记并确认空闲。核验失败报 `draft_restore_review` 和句柄，暂停进一步操作，保留未核验草稿及 executor。部分退出遇忙直到超时后，executor 在原账号上恢复已经退出的 tab。撤销终止 Human tab 代操作，保留只读核验和人工恢复。每个 tab 续接前验证有效账号，原 Human tab 无续跑消息，写回观察沿用既有路径。 |
| D48a agy 输入框识别 | agy 1.5.13 与 Orca 1.4.263 共用一个画面解析器，供代操作、已派 tab 和草稿回填核验使用。核对运行状态、句柄及端点身份。Orca 的画面省略 incarnation 时，写入前后的端点及进程核验沿用 D44。识别最底部的状态栏与其前面的完整输入框，取最近的两条整行边线。对画面保留的续行，按 `tailRows.wrapped` 判断本行是否接续上一行，并按 `trailingSpaces` 恢复行尾空格。 `truncated` 与 `limited` 本身不判断输入框是否完整。菜单阻止全组退出并报 `menu_open` 与句柄，Human 关闭菜单。框不完整或版本不可核验时拒绝判定为空。回填后用同一解析器核验草稿或折叠占位。 |
| D48b agy 空闲理由 | 活动与排队标记只检查紧邻输入框上边线的区域，折叠的 transcript 标题属于历史。代操作预演按 tab 报固定理由码。Orca 未列出 agent 状态时，使用已核验的输入框、稳定输出、前台绑定和无子进程等证据判断空闲。 |
| D48c agy SIGTERM 与 shell 续接 | 对代操作 tab 和已派 tab，用 D44 的 PID 与启动时间核对目标，草稿留内存，每次只发一次 SIGTERM。退出时不向输入框键入内容。进程消失、原 shell 回到前台且新出现的续接提示匹配会话才算验证成功。提示缺失或不匹配报 `exit_review`，超时仍未退出报 `exit_unknown`。自动续接验证同一 shell 前台无子进程、Orca 已清除 agy 标识、输出时间戳未变、最后一行是紧接续接提示的 shell 提示符。单独发送 Ctrl+U，之后用原参数和已核验的 PATH 上的 agy 续接。范围为 agy 1.5.13、1.5.14 与 Orca 1.4.263，运行中按各进程自己的 exe 核验。无 tty 且参数为 `--bg-updater` 的匹配子进程属于其 pane，父 pane 等到子进程结束。空首行可解析，agy 自己的软换行可回填为实际换行。 |
| D48d agy 当前账号与菜单关闭 | agy-auth 0.5.0 以 `list --json` 的 `data.current.id` 为准，要求 registry 中唯一匹配且条目活跃。用 `current --json` 核对不区分大小写的邮箱和未过期凭据，并核对其中提供的 ID。不一致、缺失或歧义报 `identity_unverified`。沿用版本门。Human 批准代操作后，首轮核验或退出前可向绑定的默认 HOME tab 发送一次 Esc 关闭已识别的菜单。回读必须确认正常输入框和状态栏、完全相同的草稿或空输入框，以及没有待确认提示。失败报 `menu_open` 和句柄。待确认提示、折叠粘贴和未识别的界面均需操作者处理。预演只报告可代关的菜单。旧会话刷新时会把原账号写回默认 HOME。手动切过账号时，先读 `agy-auth status --json` 核对，再建计划。 |
| D48e agy 凭据刷新与续接核验 | 切换后先核对注册身份。身份匹配但令牌过期报 `switched_token_stale`，继续执行 `verify`。验证用 `agy models` 刷新令牌后再核对身份与有效期。续接固定提示符左侧到 `%`、`$`、`#` 或 `❯` 的部分，允许空白和已识别的右侧退出状态或时间。续接提示之后多出 shell 输出时报 `restore_review`，该 tab 的理由为 `shell_input_leak`。核验后先单独发送 Ctrl+U，回读提示符及绑定，再发送续接命令。复查暂停自动启动，其他 tab 仍记录人工续接。未登记但绑定及完整 argv 相符的人工续接可核验。已获批、未撤销且仍有效的代操作可向已核验的恢复进程回填草稿一次并回读。存在未回填草稿时状态列句柄、tab 引用和回填核验命令，执行器保留内存草稿。 |

G1 补充任务 53。交接或锚点缺失时，从最后一个已核验锚点读取公开对话。没有锚点就读当前段。在私有交接记录标记 `handoff_missing`，通过 Human 通道通知，并按获批计划接管 Run，继续已决定的工作。之后需要的新批准按 D36 取得。

G2 补充第三十六节第 3 条。审查 Claude 额度陈旧时是否按 D39 发事件，并确认新鲜证据到达前备份没有启动。
