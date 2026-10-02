# OpenA2A

**一句话让电脑变成 Agent OS。**

当前产品范围（2026-09-30）：

- **产品 V1：本机 Agent 名册 WebUI。** 展示已接入本机注册源中的 Agent 数量，按 Project（项目）、Run（一次任务运行）、Worktree（工作目录）查看和筛选，并显示关联 Task（任务节点）。
- **产品 V2：任务运行 DAG WebUI。** 选择项目及一次 Run，展示该 Run 的 DAG、节点状态和负责的 Agent。

先阅读 [Agent OS 用户场景、流转图与版本验收](docs/planning/0004-agent-os-product-scope.md)。它是当前产品范围的依据。用户已确认：首版先接 AO 按 authority/profile 分域的注册表。

V1 已实现本机只读 WebUI，Python 3.10+，无需前端构建或模型调用。在已部署 AO 并配置读取范围后运行：

```bash
python3 -m opena2a --config .worktree/agent-os-v1/config.json
```

默认打开 `http://127.0.0.1:8765`；通用配置与安装方法见 [中文使用说明](docs/usage.md)。本机配置不进入产品 Git。

支持用 `--host 0.0.0.0` 开放局域网访问；Agent Edge 的打开命令和当前验证边界见 [局域网使用说明](docs/usage.md#局域网访问与-agent-edge)。

执行资料：[V1 数据合同](docs/contracts/agent-directory-v1.md) · [V1 实施计划](docs/planning/0005-agent-os-v1-implementation-plan.md) · [验证记录与覆盖边界](docs/verification/V1-agent-directory.md)。

V1.1 Agent 关系图已实现并通过范围验收：[设计图](docs/planning/0006-agent-relationship-map-design.md) · [Spec](docs/contracts/agent-graph-v1.1.md) · [测试计划](docs/verification/V1.1-agent-graph-test-plan.md) · [执行计划](docs/planning/0007-agent-graph-v1.1-execution-plan.md) · [验证记录](docs/verification/V1.1-agent-graph-results.md)。

以下是此前的研究与通信设计，保留为技术储备，其版本号属于协议方案，不是当前产品版本：

- [M0 核心实现计划](docs/planning/0003-core-implementation-plan.md)：此前的本地消息内核计划，当前不执行。
- [开发对齐草案](docs/planning/0001-development-alignment.md)：此前的 CLI/Skill 产品范围，已被新范围取代。
- [M0：本地通信核心](docs/milestones/M0-core-local.md)：此前的离线消息闭环，当前不执行。
- [协议与框架 RFC](docs/rfcs/0001-opena2a.md)：文件邮箱、IPC、远端通信的技术设计。
- [组件复用调研与集成建议](docs/research/0002-component-reuse-survey.md)：Raven、Orca、A-O、router/costbook/handoff 的源码核查与开源组件比较。
- [历史阅读与证据账本](docs/research/0001-history-evidence.md)：会话覆盖、来源锚点、历史冲突与验证边界。

当前交付为 Agent 名册 WebUI 及设计文档。Run/Task 来自明确关联文件，已核实一组真实历史执行；自动同步所有 Planner 关联和产品 V2 的 DAG 展示尚未实现。
