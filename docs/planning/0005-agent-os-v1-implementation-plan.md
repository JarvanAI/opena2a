# Agent OS 产品 V1 实施计划

> **给执行 Agent：** 使用已可用的 `subagent-driven-development` 或 `executing-plans` 按依赖实施。低复杂度实现/测试优先 `gpt-6-sol`，使用最小上下文；主 Agent 负责接口、范围、数据口径与最终验收。勾选项是待执行工作，不代表已有实现。

**目标：** 一条启动指令打开本机 WebUI，读取 AO 已注册 Agent 并展示 Project/Run/Task/Worktree 关联。

**架构：** AO 是注册信息来源；显式关联 JSON 是执行关系的来源。一个薄 Python 本机服务完成受控读取、身份去重与视图投影，浏览器显示名册和筛选。读取不注册身份、不探活、不推进任务。

**技术栈：** Python 3.10+ 标准库、HTML/CSS/原生 JavaScript；`unittest` 与真实 HTTP/子进程验收。前端无构建服务或 CDN 依赖。实现时采用仓库现有 Orca 工作目录，保留当前未提交设计资料。

---

设计已由用户认可；Run/Task 补充见 [数据合同](../contracts/agent-directory-v1.md)。本计划属于产品 V1，旧 M0 消息内核不执行，V2 的 DAG 可视化另做计划。

## 文件职责

| 路径（拟创建） | 职责 |
|---|---|
| `pyproject.toml`, `opena2a/__init__.py`, `opena2a/__main__.py` | 可安装入口及 `python3 -m opena2a` 本仓直接运行；配置和启动参数 |
| `opena2a/directory.py` | 固定 argv 调用 AO、白名单字段投影、关联文件校验与分类；无网络或 Registry 写操作 |
| `opena2a/server.py` | loopback HTTP、固定静态文件与只读 JSON 路由、5 秒快照缓存和错误/陈旧信息 |
| `opena2a/web/index.html`, `style.css`, `app.js` | 中文总览、筛选、Agent 详情、刷新及未知/失败状态 |
| `tests/test_directory.py`, `tests/test_server.py`, `tests/fixtures/` | 分类不变量、真实子进程与 HTTP、固定复杂样例 |
| `docs/usage.md`, `docs/verification/V1-agent-directory.md` | 启动、输入格式、分类来源、实际证据与未完成项 |

先用一个目录模块；只有实现确实难以审查时再拆文件。没有第二个注册源之前不创建通用 adapter/plugin 框架。测试不导入 AO 包，产品通过已安装的公开 CLI 调用它。

## Chunk 1：读取与分类合同

### 任务 1 — 固定配置和视图接口

- [x] 在数据合同第 5 节补齐启动配置的精确 JSON：AO 可执行文件、authority/profile 清单、可选明确 DB、宿主映射、当前主机 ID、关联文件路径。配置错误与来源错误分开。
- [x] 在数据合同第 5 节定义 `GET /api/directory` 返回字段：最近读取时间、每源范围/读取结果/陈旧状态、本机/未知宿主数量、白名单 Agent 及关联视图、分类错误。完整身份及 Run/Task 元组按 JSON 数组编码，避免分隔符碰撞。
- [x] 固定启动命令和本机参数；对未配置来源给可操作错误。首个本机配置保存于 `.worktree/agent-os-v1/`，不把机器专属 scope 或绝对目录写成产品默认值。
- [x] 写复杂 fixture：两个 Project、各两个 Run、三个目录、同一 Run 跨目录、不同 Run 的同名 Task、多任务 Agent、重复登记、同名不同 scope、本机/远端/未知宿主、离线但已注册 Agent、缺失归属及来源失败。原始 AO 格式使用数据合同第 2 节字段路径。

**验证：** 主 Agent 对照产品设计和数据合同审查；任何无法确定宿主/Run/Task 的情形都有明确输出。接口关闭后再分派代码，不能为适配实现偷偷放松分类规则。

### 任务 2 — AO 读取、白名单和分类

**创建：** `opena2a/directory.py`、`tests/test_directory.py`、`tests/fixtures/*`。

- [x] 先写测试覆盖：首页计数按 scope/name 去重、未知宿主单列、Task 不能串 Run、多个关联不重复计数、同一 Run 跨目录仍只计同一 Agent 一次、离线已注册仍计数、Project/Run 条件在同一关联成立、Worktree 按登记目录筛选而历史执行目录仅展示、缺归属照常展示。
- [x] 写真实子进程测试：临时 AO 替身只记录 argv 并返回固定 JSON；验 argv 不含 shell、只调用 `list`，失败/超时/坏 JSON 不返回正常空名册。替身仅测试夹具，不作真实 Agent 验收。
- [x] 写隐私测试：来源中含终端 preview、provider 会话字段等，浏览器输出中均不存在；HTML 内容作为普通字符串保留交给前端按文本渲染。
- [x] 执行 `python3 -m unittest discover -s tests -p test_directory.py -v`，保留预期红测试结果；实现最小读取/投影/分类，再执行同一命令至绿。
- [x] 检查分类文件：类型/版本、悬空引用、重复冲突、引用 Agent 未登记和分类读取失败有区分；无分类文件仍能显示 Registry 名册。

**通过条件：** 有效样例输出正确；私有绑定字段不泄漏；没有来源写操作，没有模型调用。

## Chunk 2：本机服务与 WebUI

### 任务 3 — 本机 HTTP 与启动入口

**创建：** `pyproject.toml`、`opena2a/__init__.py`、`__main__.py`、`server.py`、`tests/test_server.py`。

- [x] 先写真实 HTTP 测试，验证只绑定 loopback、首页/固定静态文件/JSON 可读、任意文件路径/未知路由拒绝、POST 无写入口。
- [x] 执行 `python3 -m unittest discover -s tests -p test_server.py -v` 留存红结果，再实现固定路由。
- [x] 实现有界超时的 AO 读取及 5 秒缓存；避免每个浏览器每次请求重复调用 CLI。读取失败时保留的上次成功视图显示时间与陈旧标记，不把旧结果标为当前成功。
- [x] 固定启动入口 `python3 -m opena2a --config <path>`；可安装入口与它共用同一个 main。输出本机 URL，端口冲突给明确错误；自动打开浏览器失败不阻断已启动服务。
- [x] 再跑 server 测试及全部 `python3 -m unittest discover -s tests -v`；打包后验证静态资源可用，运行依赖中无 AO Python 包或模型 SDK。


### 任务 4 — 中文 Agent 名册页面

**创建：** `opena2a/web/{index.html,style.css,app.js}`。

- [x] 首页显示本机数量、主机未知数量、来源覆盖及最近成功时间；列表显示 Agent/品牌/角色/Project/Run/Task/目录。
- [x] Project/Run/Worktree 筛选与重置，列表可展开来源及关联详情；保持多对多关系，不将同名 Task 合并。
- [x] 每 5 秒刷新并提供手动刷新；过滤状态在刷新后保留。区分合法无数据、未配置、来源失败、分类失败和陈旧数据。
- [x] 名称与描述用 `textContent`/文本节点；控件有 label、键盘操作和可见焦点，窄屏允许读取完整目录。
- [x] 用可用浏览器对 fixture 场景和真实名册检查：筛选数量/关联正确、离线已注册仍可见、跨目录 Run 不重复计数，错误场景清晰，无新增消息/注册/调度操作。浏览器证据未取得时不声称视觉验收通过。

**通过条件：** 启动后的页面能看真实注册名册；fixture 验证复杂分类规则，状态和错误不会被隐藏。

## Chunk 3：真实接入与交付

### 任务 5 — 接通真实 Run/Task 来源

- [x] 真实名册先接用户选定的 AO 注册域；显示覆盖范围，不能把一次 74 条观察写成固定产品数据或在线数。
- [x] 查明实际使用 Planner 的 Run/Task 输出，并按数据合同显式提供关联。优先使用其已有输出，不为填界面空白另造一个执行器。
- [x] 核实至少一组来源真实的 Run/Task → 注册 Agent → 执行目录，保存来源锚点；若来源不可用，继续交付名册功能，但报告完整 V1 分类验收待接入。
- [x] 对实际 Registry 文件/记录在读取前后取内容证据，确认名册读取未修改来源；不运行 registry audit/recover，不触碰终端绑定。
- [x] 用真实数据启动页面，验证周期重读、筛选与详情；独立测试来源新增记录使自动刷新计数从 3 变 4，再恢复样例。真实来源不写入。
- [ ] 真实 AO 记录自然变更后的增量回看：观察期没有已核实的新增/修改，保持来源不变，此项后续验证。

### 任务 6 — 审查与复现

- [x] 独立审查先检查规格符合性，再按最小改动合同检查数据边界和不必要结构；修复后重跑受影响测试。
- [x] 写 `docs/usage.md`，给出可复制启动指令、配置和关联文件样例；明确样例数据与真实来源的区别。
- [x] 更新 README 和 `docs/verification/V1-agent-directory.md`，记录环境、命令、实际结果、浏览器证据，以及 Run/Task 来源未覆盖之处。
- [x] 最终执行 `python3 -m unittest discover -s tests -v`、实际启动/HTTP/浏览器检查和 `git diff --check`。只有真实分类和浏览器验收都完成，才报告产品 V1 验收通过。

**执行边界：** 已授权的本地开发和只读接入继续推进；不增加审批回合。已有未提交资料保留，提交仅包含明确属于此实现的文件；不替用户推送、删除 worktree、改变其他 Agent 或 AO/Orca 生命周期。
