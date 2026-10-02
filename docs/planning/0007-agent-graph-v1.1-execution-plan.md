# V1.1 Agent 关系图执行计划

> **给执行 Agent：** 使用 `subagent-driven-development` 按下列依赖执行，检查项以 `- [x]` 跟踪；若没有 provider-native subagent，再使用 `executing-plans`。本轮按用户最终指令：简单任务优先 agy CLI，不可用时由 `gpt-6-luna` MAX 兜底；复杂实现及复核使用 `gpt-6.1-sol`。主 Agent 负责合同、协调与最终证据。原生 subagent 不等于新的 Orca Agent，不创建额外 OA、Task 或 Dispatch。

**目标：** 在现有只读名册上交付可追溯的 Agent 分组关系图，身份与筛选保持一致。

**架构：** 复用同一个目录快照。纯图模型计算身份、语义分组与同 Task 关联；SVG 视图拥有布局和交互状态；现有 app.js 负责请求、共享筛选和列表。关系模型不引入消息、规划或调度服务。

**技术栈：** Python 标准库、原生 JavaScript/SVG、Node 内置 `node:test` 与 `assert`、现有 Windows `remote-browser`。没有运行时新增依赖、构建工具或 CDN。

---

日期：2026-10-02。状态：执行完成，范围验收与独立复核通过；实际证据见 [验证记录](../verification/V1.1-agent-graph-results.md)。用户已认可设计方向；规范见 [V1.1 Spec](../contracts/agent-graph-v1.1.md)，测试矩阵见 [测试计划](../verification/V1.1-agent-graph-test-plan.md)。本计划不包含 V2 DAG 或事件适配器。

文档复核：独立 `gpt-6-sol` reviewer 已分别通过 Spec/测试计划、Chunk 1 和 Chunk 2。一致性问题已修正：跨 membership 反例使用 P2+R1，HTTP 测试同步准备新增静态 fixture，浏览器先安装 route 再导航。该结论只证明计划可执行，不代表代码或验收通过。

## 复杂度、执行方式与边界

这是中等复杂度的可回滚 UI 变更，需要执行计划，主要风险是关系跨 Run 串线、多归属重复计数、刷新破坏布局/焦点，以及只在源码而不在 wheel 内可用。采用两段、五个任务，不建立大型子 DAG 或通用图平台。

沿用当前用户选定的 Orca 工作目录 `/home/shenzhou/Codes/Agents/opena2a` 与现有分支 `feat/agent-os-v1`。目前产品与文档有既存未提交改动：实施前保存 `git status --short` 与文件 Diff 到本机 `.worktree/agent-os-v1.1/`；不能 reset/stash 整仓或迁移其他 Agent。独立任务按文件职责分派，共享入口由一个集成者修改。

本轮准备文档不改变 Orca 生命周期。需要工程 brief 时使用当前已部署 AO 的 `task-brief` 并读取所选 task 的完整合同；不能借计划创建第二套 Task 状态，或因旧 runtime/terminal handle 在记忆中出现就直接操作它。产品代码、测试及 fixture 不依赖 AO SDK。

## 文件职责

| 文件 | 责任与改动 |
|---|---|
| 新增 `opena2a/web/graph-model.js` | 纯数据投影；移入现有 `visibleMemberships`、`filterAgents`，沿用语义；没有 DOM、网络或随机布局 |
| 新增 `opena2a/web/graph-view.js` | SVG、稳定布局、焦点/折叠/缩放平移与详情；不重新判断 Task 关系 |
| 修改 `opena2a/web/app.js` | 消费共享模型、请求与刷新、列表/图入口和共同筛选；不复制关系计算 |
| 修改 `opena2a/web/index.html`、`style.css` | 中文控件、图例、画布、详情和键盘/窄屏样式 |
| 修改 `opena2a/server.py`、`pyproject.toml` | 两个明确 JS 静态路由和包资源；不做通用静态目录服务 |
| 新增 `tests/fixtures/graph_snapshot.json`、`tests/test_graph_model.cjs` | 可复用的六 Agent 快照与纯模型规则回归 |
| 修改 `tests/test_server.py` | 新静态资源真实 GET、MIME、未知路径和写方法拒绝 |
| 新增 `tests/check_graph_browser.py` | 标准库驱动已部署 remote-browser，实际浏览器 fixture 检查；不混入 unittest discover |
| 新增 `tests/check_package.py` | 无网络构建、隔离安装并验证入口和五份静态资源 |
| 修改 `README.md`、`docs/usage.md`；新增 `docs/verification/V1.1-agent-graph-results.md` | 使用入口、实际命令/结果、覆盖边界与浏览器证据 |

Node 测试通过 `vm` 读取纯 JavaScript 文件，在不伪造 DOM 的上下文中访问函数；浏览器用普通 defer 脚本按 `graph-model.js → graph-view.js → app.js` 装载。无需为测试引入 UMD、ESM 打包或产品导出框架。

## Chunk 1：可独立验证的图模型与视图

### 任务 1：共享筛选、节点与关系投影

**负责人：** 一个 `gpt-6.1-sol` 原生 subagent。修改仅限 `graph-model.js`、`tests/test_graph_model.cjs`、`tests/fixtures/graph_snapshot.json`；集成者随后移动 app.js 的既有筛选函数，避免两边同时改入口。

- [x] 创建测试计划「固定样例 F6」的六 Agent fixture，全部使用 schema_version 1 视图字段。追加情形从 fixture 深拷贝修改，不能将样例写入真实 bindings。
- [x] 在 Node 内置测试中先断言：5 个非远端身份；不同 scope 同名不合并；默认没有绘制线；聚焦 a 时仅 a-b 一条，完整 Task 和双方 origin_ref 一致；P2+R1 不把 a 的 P2 与 R1 两条关联拼接；分类错误没有旧关联。
- [x] 执行 `node --test tests/test_graph_model.cjs`，确认红灯来自尚无模型或上述行为缺失，保存摘要。
- [x] 定义 `buildGraphModel(snapshot, filters, options)`：options 含 mode、search、groupId、pinnedGroups、focusedAgentId、showTaskLinks；输出 nodes、groups、relations 及未提供关联的说明。node 保留 id、原 Agent、合法归属与承载组；group 保留 id、语义成员 ID、实际承载 ID；relation 保留规范端点、去重 Task 与双方来源引用。
- [x] 将 V1 筛选辅助函数原样放入新模型文件。先生成 Project/Run/登记目录范围内的节点和合法 membership，再按搜索/组成员筛选，最终生成对应范围的关系。分类不为 ok 时强制无项目/运行/Task 关联；保持全局快照总数与匹配数口径分开。
- [x] 按完整 Task key 建索引，聚焦节点后只遍历它关联的 Task 成员，不预建全部成员的两两笛卡尔积。共享多个 Task 合并一条边并列出处；无自连或悬空端点。
- [x] 增加多归属/承载优先级、重复、null vs 字符串、跨 scope 同路径、未知宿主、搜索清边和 100 节点样例。执行同一 Node 命令至绿，断言输入快照未被改写。
- [x] 单独审查 Spec 第 2–4 节与测试计划模型用例。通过后，将本任务文件选择性提交或记录 Diff；不暂存用户其他文件。

**交付检查点：** 模型合同与测试一致，任务 2 可直接消费输出；产品入口尚不依赖新文件，不产生半完成页面。

### 任务 2：SVG 视图与交互状态

**依赖：** 任务 1 的稳定输出。本轮负责人为另一名 `gpt-6.1-sol` 原生 subagent，修改 `graph-view.js` 与浏览器检查的首个断言；只向集成者返回所需 DOM 容器/控件约定，不抢改 app.js。

- [x] 固定最小视图接口 `createGraphView(container, details, onSelection)`，实例具有 `update(model)` 与 `fit()`；状态保存在实例内，包含视口、选中、折叠、承载选择。回调输出用户动作，交给 app.js 更新共享 options；不触发新 API 或写入来源。
- [x] 先创建 `tests/check_graph_browser.py` 的最小浏览器检查：按任务 4 的 fixture/session 隔离方式，断言页面具有关系图入口，激活后显示 F6 的五个身份，聚焦 a 显示 a-b。执行 `python3 tests/check_graph_browser.py`，取得当前页面缺少关系图的预期红结果，再编写 SVG。桥接错误不能当作此红结果；无桥接时报告限制并推进独立模型/资源工作。集成后的绿色结果在任务 3 后取得，任务 4 再扩展边界用例。
- [x] 在 `tests/test_graph_model.cjs` 补充可纯计算的分组/排序断言；对 SVG 的实际交互验证交给任务 4 浏览器驱动，不能以 DOM 替身代替浏览器验收。
- [x] 使用 `createElementNS`、文本节点与安全属性创建框、Agent 卡片和「同 Task 关联」线；不用 innerHTML 拼接名称、路径、描述或 origin_ref。不创建未来事件的虚线箭头。
- [x] 用完整 ID 复用已有布局，并按实际承载数更新框大小。相同输入刷新不重排；改变分组时只调整需要调整的框及邻接布局，保留用户视口。框折叠不改变模型语义成员；展开聚焦节点承载框。
- [x] 实现节点/关系详情、Esc 清选、模式隔离的承载组选择、平移/缩放/适配画布；按钮与节点/线/框提供可访问名称及键盘激活，不让轮询夺焦点。
- [x] 为分组消失或选中节点消失设置明确提示；保留 stale 和分类错误说明，不伪造在线灯或时间。
- [x] 执行 `node --check opena2a/web/graph-view.js` 与模型回归；交付所需容器/按钮清单，以及待真实浏览器验证的交互项。

**交付检查点：** 视图不重新推导业务关系，节点身份唯一；浏览器行为在任务 4 验证前保持「未验收」。

## Chunk 2：页面、运行资源与实际验收

### 任务 3：页面集成及资源闭环

**依赖：** 任务 1、2。负责人：单一集成者，修改 app.js、index.html、style.css、server.py、pyproject.toml 和 tests/test_server.py。

- [x] 先在 HTTP 测试新增 `/graph-model.js`、`/graph-view.js` GET 的 200/MIME/内容断言，并在现有 ServerTests.setUp 的临时 WEB_ROOT 同步写入这两个 JS fixture（原来只有 index/style/app）。保留未知路径 404、POST/HEAD/PUT 405。执行 `python3 -m unittest tests.test_server -v`，确认新路由尚不存在而报红，避免资源缺失的 500 混淆路由测试。
- [x] 仅增加两项静态白名单及两个包资源。index.html 按依赖装载脚本；app.js 删除已移走的两个旧筛选函数，避免重名双定义。
- [x] 新增列表/关系图切换、分组模式、搜索、可见的组成员筛选标签、关联线开关、图例和操作按钮。无事件源时显示未接入说明，不提供空的“实际通信”开关。
- [x] 一次投影的最终 Agent 集合供图与列表共用；现有 Project/Run/登记目录筛选和详情继续使用完整身份。折叠不修改 matched 计数，清除组筛选有明显入口。
- [x] 5 秒请求完成后更新同一视图实例，保存视口与焦点。分类失败立即清关联；整个请求失败使用旧快照并标全局陈旧。
- [x] 窄屏详情下置，路径可全文读取；提供可见键盘焦点与有名称的平移/缩放按钮。
- [x] 执行 `node --test tests/test_graph_model.cjs`、`python3 -m unittest discover -s tests -v` 和 `git diff --check`，HTTP 和原 V1 回归均需通过。

**交付检查点：** 页面从源码启动完整可用；数据/HTTP 回归通过后再进行完整浏览器与安装包验证。

### 任务 4：fixture 浏览器、100 节点与隔离安装

**负责人：** 验证 subagent，可与文档记录并行；独立检查仍需主 Agent 阅读实际结果。

- [x] 扩展任务 2 创建的 `tests/check_graph_browser.py`，执行前用 `remote-browser status` 检查实际 Windows 桥接。缺桥接或 CLI 报错时非零退出，报告 browser-unavailable；不能以 skip 记作通过，也不能重建 SSH 或启动替代 Linux 浏览器。
- [x] 为本次验证使用唯一 session 与自己创建的标签页。选择 29005–29007 的空闲端口启动本仓 fixture 资源服务；若无空闲端口报告冲突，不停止其他服务。用标准库 subprocess 参数数组传递 remote-browser 命令，不插值 shell。
- [x] 先用 `remote-browser --session <本次唯一session> open about:blank` 建立自有标签页，再用 `run-code` 在 Playwright page 对象安装 page.route，最后 page.goto 到 fixture 服务首页；页面首次导航及后续刷新均由该 route 向 `/api/directory` 提供视图 fixture。JSON 从 Linux fixture 明确传输；真实来源和机器配置不写入。断言图与列表身份、0/1 边、多 Task 合并、框筛选/搜索、来源出处、分类失败清边、Registry stale 与整体连接失败的不同语义。
- [x] 断言相同数据五秒刷新后视口、选择、焦点、折叠及承载选择不变；新增/移除数据后保持合法布局和提示；在 1440px 与 390px 检查键盘、详情、路径与页面溢出。生成 100 个身份完成搜索/聚焦/折叠/刷新；记录实际规模、环境与操作结果，不造通用性能承诺。
- [x] 使用带 HTML 的标签验证普通文本；采集页面截图、结构化断言结果和非预期 JS 异常到 `.worktree/agent-os-v1.1/`。预期失败请求与真正脚本缺陷分别列出。
- [x] 检查完成关闭自己 fixture 标签页、停止自己 fixture 服务。用户原来的真实名册标签页保留，不关闭或操作其他 session。
- [x] 创建 `tests/check_package.py`：在临时目录运行 `python3 -m pip wheel --no-deps --no-build-isolation --no-index --wheel-dir <temp> .`；需要已安装的 setuptools/wheel 开发工具，缺失即报告前置条件，不暗中下载依赖。
- [x] 临时 venv 无网络安装该 wheel；清除 PYTHONPATH，从仓库外启动已安装模块并分配空闲端口。验证 console 入口 `--help`、API 和五份静态资源（index/style/app/graph-model/graph-view），内容与当前源码一致；显式结束自己的临时进程。浏览器驱动不打进产品包。
- [x] 执行 `python3 tests/check_graph_browser.py` 和 `python3 tests/check_package.py`，均零退出才记录通过；报告环境限制与未验证的平台，不扩大结论。

### 任务 5：真实数据、独立复核与交付

- [x] 用已有明确配置读取真实名册；比较同一快照下列表与图的完整身份及过滤结果。实际计数取本次值，不写死旧的 73/76，也不称为在线数。
- [x] 在用户原名册专用 session 打开/刷新真实图，保留供用户查看。若真实数据没有同 Task 配对，明确报告该事实，关系交互只引用 fixture 验证，不创建假的任务关联。
- [x] 独立 reviewer 先检查 Spec/测试矩阵覆盖，再按 `arborist-smallest-change` 做复用/删减审查。没有明确需求的框架、状态库、未来箭头或注册/调度逻辑应删除；修复后仅重跑受影响检查与最终回归。
- [x] 更新 README、usage 与 `docs/verification/V1.1-agent-graph-results.md`：列环境、产品/文档版本、实际命令、测试摘要、浏览器/包装证据、真实覆盖范围与未验收项。
- [x] 最终执行模型测试、Python unittest、显式浏览器驱动、包装检查和 diff 检查，结果与本次版本绑定。任何缺少的必要浏览器证据不能由 unit 通过替代。
- [x] 选择性提交本次文件，保留用户既有改动；不推送、发布或清理工作目录。向 Human 报告技术完成与实际风险，由现有权威生命周期决定任务状态。

## 最终通过标准

Spec 的 V1.1 范围均有测试计划中的对应结果；列表与图不重复/串身份，不把关联说成通信；稳定刷新和键盘/窄屏通过；真实名册可看，wheel 与源码具有相同静态资源；运行时无额外模型或重型服务。计划、Spec、测试计划不是测试通过证据，实际结果在 results 文档单独记录。
