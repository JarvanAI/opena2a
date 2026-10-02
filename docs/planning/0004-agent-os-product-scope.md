# OpenA2A：Agent OS 产品范围与验收

日期：2026-09-30。用户已认可愿景、分类术语、界面流程及两版边界，确认首版先接 AO 注册表，并补充要明确 Run/Task 模型及关联。V1 WebUI 已实现；实际覆盖见 [验证记录](../verification/V1-agent-directory.md)。

## 1. 目标与两版边界

**一句话让电脑变成 Agent OS。**

用户在已有 Agent 环境中，用一句指令启动本机控制台，打开 WebUI，看到自己的 Agent 如何分布在项目、任务运行和工作目录中。“一句话”首先指启动入口，展示和分类使用确定性程序，不增加规划或分类的模型调用。

- **产品 V1：看清本机已注册 Agent。** 展示数量、名称、品牌、项目、任务运行、关联 Task 名称和工作目录，支持按 Project/Run/Worktree 分类与筛选。
- **产品 V2：看清一次任务运行的 DAG。** 从项目进入一次运行，看到依赖关系、节点进度和负责的 Agent。

已有 Agent 的注册及执行由现有组件负责。OpenA2A 展示这些数据和明确来源。文件邮箱、IPC、远端 A2A、自动启动 Agent、模型路由、计费及重新实现 Planner 均不进入这两版验收。

此前 RFC 的“V1 文件邮箱 / V2 IPC / V3 远端”是通信协议设计阶段。当前的产品 V1/V2 是界面交付版本，二者不共用路线图。RR Demo 继续由其仓库独立负责。

## 2. 分类术语

| 名称 | 在界面中的含义 | 示例 |
|---|---|---|
| Project（项目） | 一项持续存在的工作，可跨多个仓库 | OpenA2A、Research Relay |
| Run（任务运行） | 一次 DAG Planner 执行，有自己的运行 ID | “实现登录功能 · 第 2 次运行” |
| Task（任务节点） | 一次 Run 的 DAG 中的一项工作 | 编码、测试、审查 |
| Worktree（工作目录） | Agent 所在的目录，展示完整路径；可以是 Git worktree 或普通目录 | `/home/shenzhou/Codes/Agents/opena2a` |

建议将一次执行称为 **Run**。Mission 可以在未来表示长期目标；若引入，它可以包含多次 Run。首版无需增加 Mission 层。

Project、Run、Worktree 是关联关系及筛选维度：一个 Run 可以使用多个工作目录；同一个 Agent 可以参与多次 Run；一个项目也可以使用多个仓库。界面主导航可以是 Project → Run，但数据不能被固定成 Project → Run → Worktree → Agent 的唯一归属树。

没有明确归属的数据显示“未归类项目”“未关联运行”“未知工作目录”。Agent 名称、目录名称和 `task_ref` 不足以证明一次 DAG 运行的身份。

## 3. 一次使用怎么完成

### V1：查看有哪些 Agent 在哪里

1. 用户输入 `python3 -m opena2a --config <配置文件>`，打开本机 WebUI。启动和配置样例见 [使用说明](../usage.md)。
2. 首页显示“本机已注册 Agent”数量：已接入来源中、确认属于当前主机的唯一注册记录数；另列“主机未知”数量、接入范围和最近读取时间。
3. 用户点击某个 Project，看该项目关联的 Agent；再选一次 Run，或用 Worktree 筛选，缩小范围。
4. 列表显示 Agent 名称、品牌、角色（若有）、关联的 Run/Task 名称和工作目录；可以打开详情查看来源和最近一次登记信息。Run/Task 未提供时显示“未关联运行/任务”。
5. 用户手动刷新，或页面每 5 秒刷新一次。读取失败时显示错误及上次成功读取时间。

**计数口径：** 默认只计已接入来源中、确认属于本机的逻辑注册记录，不数标签页、终端实例或进程。AO 来源按 `(authority_id, profile_id, agent_name)` 去重；不同 scope 同名不自动合并。多次参与任务不会增加同一 Agent 的首页总数，筛选后的数量按同一规则计算。不同分组可能包含同一 Agent，不能简单相加得到总数。

本机指当前 OS 主机，不能仅凭注册表文件位于本机就认定全部记录属于本机。归属依据是来源提供的明确宿主信息，或配置中明确声明该来源只登记当前主机的 Agent；两者冲突时显示“主机未知”。远端宿主记录不进入默认本机统计；无法确定宿主的记录单列“主机未知”，不静默算成本机。页面显示接入覆盖范围，只有接入范围完整时才能描述为“本机全部已注册 Agent”。

**状态口径：** 已注册不代表在线。V1 不主动探活；若展示连接状态，只展示注册记录中带时间的历史观测。来源没有有效状态证据时显示“运行状态未知”，不根据登记时间推断 Busy/Idle/Online。

### V2：查看这个项目正在怎么执行

1. 用户选择 Project，再选择一次 Run。同一项目的多次执行分别列出。
2. 页面读取该 Run 对应 Planner/执行器的 DAG 及节点状态，显示依赖边。
3. 用户点一个节点，看到任务描述、来源报告的状态、负责 Agent 及工作目录；缺少的字段明确标为未知。
4. 页面刷新图状态，让用户判断哪些节点在运行、等待或失败，以及等待的依赖。

V2 展示选定 Run 的 **Task DAG**，包括执行中和已结束的运行。决策历史图、聊天顺序和工作流的其他图不能冒充任务依赖图。来源未提供可读取的图时显示“此运行暂无 DAG 数据”，不使用生成的示例图替代。

## 4. 信息如何流转

```mermaid
sequenceDiagram
    actor U as 用户
    participant A as Agent / 现有注册机制
    participant R as 本机 Registry
    participant M as 项目与运行关联元数据
    participant S as OpenA2A 本机只读服务
    participant W as WebUI
    A->>R: 登记身份、品牌、工作目录等已有信息
    A->>M: 显式声明 Project / Run / Task 参与关系（需要时）
    U->>S: 一句指令启动控制台
    U->>W: 打开本机页面
    W->>S: 请求 Agent 名册
    S->>R: 只读获取已配置来源的登记记录
    S->>M: 读取明确的分类关系
    S-->>W: 去重名册、分类、来源及读取时间
    U->>W: 选择 Project / Run / Worktree
    W-->>U: 展示筛选后的 Agent
```

关联元数据优先使用现有来源已有字段；缺失时可由注册方或已使用的 Planner 输出最小关联文件，供 OpenA2A 读取。V1 不增加人工分类编辑器，也不要求为了显示列表调用模型。元数据未配置时，Agent 仍正常展示在“未归类”中。

V1 同时补齐只读的 Project、Run、Task 和执行关联模型。Run 引用 Project，Task 必须属于一个明确的 Run；关联记录说明“哪个 Agent 在哪个目录参与哪个 Run/Task”。一个 Task 可以有多个 Agent，一个 Agent 也可以参与多个 Task。Task 的计划与执行状态仍由来源拥有；OpenA2A 不因增加这些实体而生成、分派或推进任务。明确数据合同见 [V1 名册与 Run/Task 关联合同](../contracts/agent-directory-v1.md)。

## 5. 两版最终架构

```mermaid
flowchart LR
    A[异构 Agent 的现有注册入口] --> R[本机已有 Registry<br/>身份与登记信息]
    A --> M[明确的分类元数据<br/>Project / Run / Task / Worktree 关联]
    P[现有 Planner / 执行器] --> M
    P --> D[Run 的 DAG 与执行状态]
    R --> S[OpenA2A 本机只读服务<br/>去重、分类、来源与错误呈现]
    M --> S
    D -->|产品 V2 接入| S
    S --> W[OpenA2A WebUI]
    W --> V1[产品 V1<br/>Agent 总览与分类]
    W --> V2[产品 V2<br/>选定 Run 的 DAG]
```

服务默认只绑定 loopback；2026-10-01 用户确认支持显式使用 `--host 0.0.0.0` 开放局域网，页面仍是同一份只读名册。浏览器通过固定的只读接口请求数据，不能提供任意文件路径或 shell 命令；列表名称与描述按文本渲染。后端只访问已配置的来源及关联文件。读取不会注册/注销 Agent、修复绑定、扫描终端或推进 DAG。

V1 使用 Python 标准库本机服务和原生 HTML/CSS/JavaScript 页面，无需前端构建、通信内核、LangChain 或中央消息总线。

## 6. 每阶段实现什么、怎么验收

| 阶段 | 实现功能 | 验收方法 |
|---|---|---|
| 产品 V1：Agent 名册 | 一条启动入口、本机 WebUI、注册记录数量、Agent 列表及详情；Project/Run/Worktree 筛选、Run/Task 名称展示；手动和 5 秒自动刷新；空态、未知归属、读取失败与来源覆盖说明 | 用固定样例和真实注册源分别验证：首页总数等于去重结果；筛选正确；Task 不串 Run；详情可追溯；刷新反映新增或更新；无数据与读取失败可区分；读取不写注册表 |
| 产品 V2：Run DAG | 项目内 Run 列表；选定 Run 的真实 DAG、依赖边和节点状态；节点到 Agent/Worktree 的关联；刷新与来源状态说明 | 接入一个实际使用的 Planner，运行有并行与依赖的任务；图结构与该 Run 的源数据一致；状态变化可见；不同 Run 不串图；无图/异常/陈旧状态清晰；界面读取不影响调度 |

**V1 必测样例：** 两个项目、每项目至少两个 Run、至少三个工作目录；包含跨目录 Run、参与多个 Run/Task 的 Agent、不同 Run 内相同 Task ID、同名不同 scope、重复登记、离线但已注册的 Agent、明确本机/远端/主机未知记录、缺失分类元数据、注册源读取失败。接入真实源后，至少一组已明确分类的本机 Agent 能按全部三个维度查看，并正确展示关联 Task；全都未归类不能作为分类功能验收完成。

**V2 必测样例：** 一个并行后汇合的 DAG；至少包含等待、运行、完成及失败节点；同一项目至少两次 Run。节点 ID、依赖边及状态均保留来源语义；来源的“执行完成”不能被界面升级为“业务验收通过”。重新规划的 revision/后继关系按来源展示，不能把旧图静默覆盖成另一 Run。

两版都以确定性读数和展示为目标，不额外调用模型，不增加计划生成成本。读取开销来自本机文件/CLI 和浏览器刷新。

## 7. 接入方案与已有字段

| 方案 | 实现方式 | 取舍 |
|---|---|---|
| **先复用 AO 分域注册表（推荐）** | 按配置的 authority/profile 使用 AO 现有只读 list，补充明确的 Project/Run 分类关系 | 最快获得真实本机名册；其他注册源后续有真实需求再接 |
| 首版独立建立注册表 | 各品牌接入统一的新注册入口，再由 WebUI 读取 | 需要安装/迁移注册入口与维持新数据；会增加首版工作量 |

用户已明确选择“先接 AO 注册表”。首版按已配置的 authority/profile 读取 AO 分域注册表；多个其他来源留待实际需求出现再接。实现已通过只读真实接入及浏览器检查，未修改 Registry 或创建新的执行生命周期。

2026-09-30 只读源码核查：

- AO 已有唯一键、品牌、角色、`task_ref/task_title`、绑定诊断和观测时间：[agent_registry.py](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/agent_registry.py:40)。工作目录可出现在可选的 `binding_diagnostics.worktreePath/worktreeId` 中，但它们不是正式的 Project/Run 字段。
- 既有只读入口是 `ao agent-registry --authority <A> --profile <P> list`；每个 scope 要明确配置，不能把一个 scope 的结果当全机覆盖：[cli.py](/home/shenzhou/Codes/Arborist-Orca/src/arborist_orca/cli.py:238)。V1 不调用会扫描拓扑的 audit/recover 路径。
- 最小分类数据是 Project ID 与显示名、Run 来源/会话引用/ID/标题、完整工作目录路径，以及 Agent 的多对多参与关系。缺少分类不影响已确认本机 Agent 在首页计数一次。AO 的 `task_ref` 不直接等同 Run；关联数据使用与注册记录相同的完整身份键，多个 scope 同名不串归属。
- 宿主分类优先读取来源明确提供的宿主 ID（如 AO 可选绑定诊断中的 `executionHostId`），并按来源配置的宿主映射与当前主机匹配；来源的字面值 `local` 只相对于该来源的已知本机环境解释。若没有逐条宿主信息，可使用显式的“此源只登记当前主机”声明；未经声明的本地 SQLite 位置不能代替该证据。缺失或冲突的宿主归属进入“主机未知”，不计本机总数。
- V2 的 Run 使用来源与 Run ID 联合寻址；来源内 ID 若只在会话内唯一，还需会话引用。已有 Raven 可保存 graph/manifest，作为未来候选读取源：[dag_store.py](/home/shenzhou/Codes/Evermind/raven/raven/agent/subagent/dag_store.py:420)。实际接哪个 Planner，在推进 V2 时按正在使用的执行环境确定。

原通信方案及组件调研继续保留，不作为产品 V1/V2 的实现前置。当前产品范围以本文为准；此前 M0 消息内核计划标为技术储备，当前不执行。
