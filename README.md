# OpenA2A

**一句话让电脑变成 Agent OS。**

当前可用的是轻量、本机运行的 Agent 名册与关系图 WebUI：在一个页面查看已接 AO 注册域中的 Agent，按 Project、Run 和登记目录整理，并追溯同一 Task 的显式关联。Python 标准库与原生 SVG，无前端构建、CDN 或运行时模型调用。

## Agent 关系图

![OpenA2A 多 Agent 关系图：登记目录分组、聚焦节点的同 Task 关联、完整身份与来源详情](docs/assets/agent-graph-desktop.png)

上图为实际 Windows Edge 浏览器验收截图，使用 **100 个合成 Agent 的演示数据**。选择一个 Agent 后，仅显示它的一跳同 Task 关联；默认不绘制全体节点的两两连线。细半透明实线表示双方有相同完整 Task assignment，无箭头，不能作为通信或在线证据。截图保留了测试中手动缩放后的视口；实际初始视口以局部可读为先。

| 在一个页面完成 | 当前行为 |
| --- | --- |
| 查找跨项目、跨目录的 Agent | 目录／Project／Run 分组；列表和图共用名称、品牌、角色与注册域搜索及筛选 |
| 追溯协作归属 | 完整注册身份、Run／Task、来源引用及来源读取状态；同名不同域分别保留 |
| 浏览多归属 Agent | 每个 Agent 只绘制一个节点；可选择承载框、筛选框成员或折叠框 |
| 保持查看位置 | 缩放、方向平移、适配画布；5 秒刷新保留有效焦点、布局和视口 |
| 在窄屏和键盘下使用 | 窄屏详情位于画布下方；节点、关系与控件支持键盘操作 |

<details>
<summary>查看窄屏截图</summary>

<img src="docs/assets/agent-graph-mobile.png" alt="OpenA2A 窄屏关系图：画布与下置的 Agent 详情，使用同一组演示数据" width="390">

</details>

## 第一次接入

需要 Python 3.10+、已部署的 AO CLI，以及要读取的 authority/profile。当前版本读取 AO 注册表，尚无免 AO 的独立演示模式；下列配置模板需要填写你自己的来源。

```bash
git clone --branch feat/agent-os-v1 https://github.com/JarvanAI/opena2a.git
cd opena2a
python3 -m pip install .
cp examples/ao-directory.config.json config.json
```

编辑 `config.json` 中的 `authority_id`、`profile_id`、`current_host_id` 与 `host_map`，按 [配置说明](docs/usage.md#配置读取范围) 映射宿主，再启动：

```bash
python3 -m opena2a --config config.json
```

默认打开 `http://127.0.0.1:8765`。来源读取成功后可看到注册数、列表和关系图；来源失败会明确报错，不把失败视为零 Agent。Project／Run／Task 需要另行提供显式关联文件，格式见 [数据合同](docs/contracts/agent-directory-v1.md)。

## 当前范围与路线

当前产品范围（2026-10-04）：

- **产品 V1：本机 Agent 名册 WebUI。** 展示已接入本机注册源中的 Agent 数量，按 Project（项目）、Run（一次任务运行）、Worktree（工作目录）查看和筛选，并显示关联 Task（任务节点）。
- **产品 V2：任务运行 DAG WebUI。** 选择项目及一次 Run，展示该 Run 的 DAG、节点状态和负责的 Agent。

先阅读 [Agent OS 用户场景、流转图与版本验收](docs/planning/0004-agent-os-product-scope.md)。它是当前产品范围的依据。用户已确认：首版先接 AO 按 authority/profile 分域的注册表。

当前已实现 V1 名册与 V1.1 关系图；V2 的 Task DAG 尚未实现。“Agent OS”是产品方向，历史协议 RFC 属于技术储备。当前不投递任务、不探测在线、不展示真实消息／委派／审核箭头。

完整操作、安装方法与故障排查见 [中文使用说明](docs/usage.md)。本机配置不进入产品 Git。

已验收环境为 Linux 服务端（Python 3.13.11）与 Windows Edge 浏览器；其他 Python 版本及 Windows 原生服务端尚未完成验收。开发回归命令与安装包验证见 [验证记录](docs/verification/V1.1-agent-graph-results.md)。

后续易用性与开源准备见 [Cursor / Opus 5.5 中文评审](docs/planning/0008-open-source-cursor-opus-5.5-review.md)，其中的免 AO 演示、英文入口与 CI 均为建议，尚未实现。

支持用 `--host 0.0.0.0` 开放局域网访问；Agent Edge 的打开命令和当前验证边界见 [局域网使用说明](docs/usage.md#局域网访问与-agent-edge)。

执行资料：[V1 数据合同](docs/contracts/agent-directory-v1.md) · [V1 实施计划](docs/planning/0005-agent-os-v1-implementation-plan.md) · [验证记录与覆盖边界](docs/verification/V1-agent-directory.md)。

V1.1 Agent 关系图已实现并通过范围验收：[设计图](docs/planning/0006-agent-relationship-map-design.md) · [Spec](docs/contracts/agent-graph-v1.1.md) · [测试计划](docs/verification/V1.1-agent-graph-test-plan.md) · [执行计划](docs/planning/0007-agent-graph-v1.1-execution-plan.md) · [验证记录](docs/verification/V1.1-agent-graph-results.md)。

以下是此前的研究与通信设计，保留为技术储备，其版本号属于协议方案，不是当前产品版本：

- [协议与框架 RFC](docs/rfcs/0001-opena2a.md)：文件邮箱、IPC、远端通信的技术设计。
- [组件复用调研与集成建议](docs/research/0002-component-reuse-survey.md)：Raven、Orca、A-O、router/costbook/handoff 的源码核查与开源组件比较。
- [历史阅读与证据账本](docs/research/0001-history-evidence.md)：会话覆盖、来源锚点、历史冲突与验证边界。

当前交付为 Agent 名册 WebUI 及设计文档。Run/Task 来自明确关联文件，已核实一组真实历史执行；自动同步所有 Planner 关联和产品 V2 的 DAG 展示尚未实现。
