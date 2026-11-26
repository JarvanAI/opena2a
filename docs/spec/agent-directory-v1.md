# V1：Agent 名册与 Run/Task 关联合同

日期：2026-09-30。适用于产品 V1，只定义只读视图输入；不创建新的 Registry 或任务状态机。产品范围见 [Agent OS 设计](../decisions/0004-agent-os-product-scope.md)。

## 1. 身份与执行关系

```mermaid
flowchart LR
    P[Project 项目] --> R[Run 一次 DAG 执行]
    R --> T[Task 该 Run 的节点]
    A[AO 已注册 Agent] --> X[执行关联]
    R --> X
    T --> X
    W[Worktree 工作目录] --> X
```

一条执行关联回答“谁、参与哪次运行/哪个节点、在哪个目录”。V1 显示名称和关联，不调度任务。注册记录来自 AO；关联文件不能添加或删除注册身份，也不提供运行在线的证据。

| 对象 | 唯一键 | 必须保留的含义 |
|---|---|---|
| AO Agent | `(authority_id, profile_id, agent_name)` | 同名不同域不同记录 |
| Project | `project_id` | 持续存在的项目，可跨仓库 |
| Run | `(source, session_ref, run_id)` | 来源中一次明确执行；session_ref 不适用时填 null |
| Task | `(source, session_ref, run_id, task_id)` | 某次 Run 的节点；另一次 Run 的同名节点是另一 Task |
| Worktree | 明确提供的完整 `worktree_path` | 普通工作目录也可以；路径只展示及匹配，不执行或遍历 |

`source` 是 Planner/执行器来源名称；`session_ref` 是稳定的会话定位引用，不能填 provider 密钥或私有认证材料；`run_id` 保留来源的真实 ID。任意键包含的字段按元组或 JSON 数组编码，不拼接不转义的路径分隔符。

## 2. AO 读取与状态

固定调用 `ao agent-registry --authority <A> --profile <P> list`，可使用显式配置的 `--db`；argv 直接传进子进程，不使用 shell。每个 scope 单独配置，并明确宿主映射；页面显示所接范围。

AO 0.6.25 原始 JSON 为 `{"view":"current-diagnostic","agents":[...]}`。以下是脱敏后的字段路径样例，额外原始字段不转发：

```json
{
  "view": "current-diagnostic",
  "agents": [
    {
      "authority_id": "sample-authority",
      "profile_id": "sample-profile",
      "agent_name": "sample-worker",
      "brand": "sample-brand",
      "role": null,
      "description": null,
      "task_ref": null,
      "task_title": null,
      "last_observed_at": "2026-09-30T00:00:00Z",
      "binding_diagnostics": {"worktreePath": "/sample/worktree", "executionHostId": "local", "connected": false, "writable": false}
    }
  ]
}
```

每条记录的 scope 必须与读取配置一致，name/brand 必须为非空字符串；`view` 或 agents 形状不匹配是来源错误。相同完整身份重复出现时，比较全部将显示的白名单字段（含观测时间及来源任务引用）：完全相同去重，不同则报告 `source_conflict`，不选择“最后一条”。AO 非白名单字段不同不改变视图判据。

只投影以下字段：scope、canonical name、brand、role、description、登记时间、`binding_diagnostics.worktreePath`、`executionHostId`；可展示带观测时间的连接诊断。`task_ref/task_title` 只能标为“AO 来源任务引用”，除非明确关联记录将它映射为该 Run 中的 Task。不向浏览器返回 binding 全文、终端预览、provider 会话字段或 claim/token。

名称是文本；路径须为来源明确给出的绝对工作目录，不能据 `worktreeId` 字符串截取猜测。字段缺失显示未知。来源读取超时、无效输出、重复身份的冲突内容或 CLI 错误均报告来源错误，不伪装成 0 个 Agent。

宿主归属按产品设计判定：逐条明确宿主 ID 与已配置的当前主机映射优先；显式的本机专用来源声明可补充缺失值；两者冲突或均无证据时归属未知。读取失败后保留上次成功视图时，必须显示陈旧标记和上次成功时间。

## 3. 显式关联文件

文件由注册方/Planner/操作者明确提供，OpenA2A 仅读取一个已配置的本地 JSON 路径。正常运行不自动创建历史 Run/Task。以下只是一份**测试样例**，不得写到本机真实分类配置后声称它是已执行运行。

```json
{
  "schema_version": 1,
  "projects": [
    {"project_id": "sample-project", "name": "测试项目"}
  ],
  "runs": [
    {"source": "sample-planner", "session_ref": null, "run_id": "run-1", "project_id": "sample-project", "title": "测试运行", "origin_ref": "fixture:directory/run-1"}
  ],
  "tasks": [
    {"source": "sample-planner", "session_ref": null, "run_id": "run-1", "task_id": "code", "title": "实现", "origin_ref": "fixture:directory/run-1/code"}
  ],
  "assignments": [
    {
      "agent": {"authority_id": "sample-authority", "profile_id": "sample-profile", "agent_name": "sample-worker"},
      "project_id": "sample-project",
      "run": {"source": "sample-planner", "session_ref": null, "run_id": "run-1"},
      "task_id": "code",
      "worktree_path": "/sample/worktree",
      "origin_ref": "fixture:directory/assignment-1"
    }
  ]
}
```

合同规则：

- 所有数组必须存在，允许为空；`schema_version=1`。同键冲突、未支持版本、错类型、空必需字符串和悬空 Project/Run/Task 引用返回分类错误。
- `session_ref` 是字符串或 null。Run 的 `project_id` 必须存在；Task 的完整 Run 键必须存在。
- assignment 必须包含完整 Agent 身份和 Project；仅项目归属时 `run`、`task_id` 可为 null。`task_id` 非 null 时 `run` 必须存在，且节点属于该 Run；assignment 的 Project 与 Run 必须一致。
- `worktree_path` 可为 null。Agent 当前工作目录来自 Registry；关联中的目录表示那次任务执行的目录，二者不同也保留，不把历史目录替换成当前目录。
- assignment 是多对多关联；重复的完全相同关联去重。关联到不在所接 Registry 中的 Agent 只报告未解析关联，不能制造新的 Agent 数量。
- `origin_ref` 只供说明来源，V1 不自动访问其中的文件或 URL。它不能单独证明实际执行；真实验收需回查 Planner 数据。
- 分类文件缺失/不可读/无效时，Registry 名册仍展示，分类错误单列；不能把无效分类当作合法空文件。

## 4. 视图与过滤

每条 Agent 视图保留注册来源和观测时间，显示项目、运行、Task 及工作目录的明确关联。V1 的 Worktree 筛选固定按 Registry 最近登记的 `worktree_path`，界面标注“登记工作目录”；Task 的执行目录仅在关联详情显示，不增加历史目录筛选模式。

同时选择 Project/Run 时，两者必须落在同一条 assignment 上；Worktree 作为独立条件匹配该 Agent 的登记目录。不将其他 Run 的 Task 或历史执行目录误标为所选 Run 的实际执行信息。没有关联的 Agent 可在未选择 Project/Run 时按登记目录查看。示例：Agent 参与运行 A 的 `/work/a` 和运行 B 的 `/work/b`，登记目录为 `/work/c`；选择 A + Worktree `/work/b` 应为 0，选择 A + Worktree `/work/c` 可命中，详情仍保留 A 的执行目录 `/work/a`，不以 `/work/c` 替换。

默认本机 Agent 数量、筛选后的 Agent 数量都按完整 AO 身份去重；缺 Project/Run/Task 不扣除已确认本机身份。未知宿主单列。Task 展示属于当前选择 Run 的节点；没有选择 Run 时按完整 Run 键区分，不能按 task_id 合并。

## 5. 启动配置与读取接口

启动命令为 `python3 -m opena2a --config <path>`；安装后的 `opena2a` 调用同一个入口。配置路径是启动时的明确输入，首次未提供时显示使用说明。首版不猜测其他 authority/profile，也不扫描运行环境寻找来源。

以下是通用配置样例；部署配置在本机 `.worktree/agent-os-v1/config.json` 保存，和产品代码分开。

```json
{
  "schema_version": 1,
  "ao_cli": "ao",
  "current_host_id": "sample-machine",
  "sources": [
    {
      "authority_id": "sample-authority",
      "profile_id": "sample-profile",
      "db": null,
      "host_map": {"local": "sample-machine"},
      "local_only": false
    }
  ],
  "bindings_file": null
}
```

配置要求版本 1、非空来源数组、非空 AO 可执行文件及当前主机 ID。每源 identity 是 authority/profile，重复来源拒绝；`db` 和 `bindings_file` 是绝对路径或 null；宿主映射为非空字符串到非空字符串。`local_only` 必须是布尔值，false 时不作“全部登记均本机”的推断；记录声明其他宿主或与本机声明冲突时仍单列未知/远端。未知字段拒绝，避免悄悄接受拼写错误。

宿主判定固定如下：`executionHostId` 在该源 `host_map` 中映射为 `current_host_id` 时为 local；映射为另一个明确宿主时为 remote，但若同时 `local_only=true` 则证据冲突，改为 unknown。宿主值缺失时只有 `local_only=true` 才为 local；已提供宿主值却没有映射时为 unknown，不能把来源相对的 `local` 字面值直接当当前机器。

`GET /api/directory` 是唯一数据入口；过滤在浏览器对只读快照执行。版本 1 返回以下形状：

```json
{
  "schema_version": 1,
  "checked_at": "2026-09-30T00:00:00Z",
  "sources": [
    {"authority_id": "sample-authority", "profile_id": "sample-profile", "status": "ok", "last_success_at": "2026-09-30T00:00:00Z", "error_code": null}
  ],
  "classification": {"status": "not-configured", "error_code": null},
  "counts": {"local_registered": 1, "host_unknown": 0, "remote_excluded": 0},
  "agents": [
    {
      "key": ["sample-authority", "sample-profile", "sample-worker"],
      "name": "sample-worker",
      "brand": "sample-brand",
      "role": null,
      "description": null,
      "observed_at": "2026-09-30T00:00:00Z",
      "worktree_path": "/sample/worktree",
      "host_status": "local",
      "source_task": {"ref": null, "title": null},
      "memberships": []
    }
  ],
  "unresolved_assignments": 0
}
```

membership 的形状为 `{project:{id,name},run:{key:[source,session_ref,run_id],title}|null,task:{key:[source,session_ref,run_id,task_id],title}|null,worktree_path:string|null,origin_ref:string}`。Agent 的 `worktree_path` 只表示登记时的当前目录，membership 路径表示明确的执行目录；过滤时不能静默混用。

来源状态是 `ok/error/stale`：首次失败为 error，失败后保留旧成功视图为 stale，必须保留原 `last_success_at`；`checked_at` 表示本次读取尝试而非所有数据新鲜。分类状态为 `not-configured/ok/error`；分类失败不保留未标识的旧关联。未知宿主和来源失败均不标成在线/离线。

API 的 counts 是未筛选快照总数；浏览器从同一份 agents 数据按完整 identity 对筛选结果去重，显示“匹配的本机 Agent N”和“匹配的主机未知 N”。远端记录默认不列入本机列表。部分来源失败或陈旧时，数字明确表示“已读取范围/上次成功记录”，不称完整当前总数。

固定错误码包括 `source_timeout/source_unavailable/source_invalid/source_conflict`、`bindings_unavailable/bindings_invalid`、`config_invalid`。API 不返回 AO stderr、任意 exception repr 或私有绑定数据。全部来源失败时仍返回带 error 状态的快照；不能把 counts 的零解释为一次成功空读取。页面显示覆盖是否完整和可见数据的陈旧状态。

HTTP 仅暴露 `/`、`/style.css`、`/app.js`、`/api/directory`；未知路径返回 404，非 GET 请求返回 405，任何客户端输入不能改变服务端文件路径/argv。默认绑定 `127.0.0.1`，默认端口 8765；2026-10-01 用户确认支持通过启动参数 `--host 0.0.0.0` 开放局域网，也可指定本机某个 IPv4 地址。`--host` 拒绝非 IPv4 地址，`--port` 选择端口；自动打开浏览器可用 `--no-open` 关闭。监听全部接口时，自动打开浏览器使用可连接的 `127.0.0.1` 地址。该只读服务尚无登录认证，访问者可读取名册中的 Agent/项目/目录信息。每源 CLI 调用最长 10 秒，来源大小最多接收 8 MiB JSON，快照最短 5 秒刷新间隔。

## 6. 真实接入的现状

只读核查 AO 精确版本 0.6.25，所选 `main-59140-rekey/development` 域返回 74 条注册记录；这不是全机在线数。11 条有 `task_ref`，没有可直接用作产品 Run 的正式字段；该引用还可能保留旧观察值。

已通过所选 Orca 环境的公开只读 `run-show/task-list/dispatch-show` 核实一组真实关联：agent-costbook 的 Run `run_12830de3bf61`、Task `task_09e3d87b36cc` 与已注册 Agent `ac-v04-grok-impler`。Dispatch 的受派句柄、任务结果中的报告者与 Registry 绑定一致；Registry 的目录观测时间处于该 Dispatch 的执行区间内。完整身份和目录写入本机显式关联文件，不修改来源。来源报告的历史完成状态不等于本产品验收通过。

本机证据保存在 `.worktree/agent-os-v1/real-run-task-evidence.json`，包括脱敏后的身份对应、时间和来源摘要哈希；API 不返回原始绑定、终端句柄或报告正文。此次读取前后 Registry 文件 SHA-256 相同。关联文件是已核实的快照，后续关联变化由原有 Planner/注册方提供更新，V1 不自动发现所有历史执行。真实 WebUI 的三个维度筛选、Task、来源详情及周期刷新已在共享 Edge 中验收；交付概览见 [Release Notes](../release-notes.md)（历史 V1 验证原稿已归档至本机 `.docs/tasks/archive/`）。
