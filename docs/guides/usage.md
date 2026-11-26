# 使用 OpenA2A Agent OS

第一版打开本机 WebUI，查看已接入 AO 注册域中的 Agent，并按 Project、Run 和登记工作目录筛选。V1.1 增加列表与关系图切换；关系图只显示 Agent 节点，并按登记目录、Project 或 Run 分组。Task 是某次 Run 中的节点，显示在关联详情中；完整 Run DAG 属于产品 V2，尚未实现。

## 免 AO 试用

Linux 或 macOS 安装 Python 3.10+，在仓库目录中创建虚拟环境并启动：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
opena2a --demo
```

浏览器打开 `http://127.0.0.1:8765`。页面从 Project 关系图开始，显示 12 个合成 Agent、3 个 Project，带双语演示提示。连线表示同完整 Task 的成员关系。Demo 只读包内固定快照，不接触个人 AO 或配置文件，不探测在线状态。安装可能下载构建工具，运行时无需外部网络服务或模型。

`--demo` 和 `--config` 必须二选一。按 Ctrl+C 停止；可用 `--no-open` 关闭自动打开浏览器。Linux 已有本地验证；macOS 尽力兼容，真实 Mac 上接入 AO 尚未验收。

## 接入真实 AO

在仓库根目录运行，Python 需要 3.10 或更高版本：

```bash
cp examples/ao-directory.config.json config.json
# 编辑 config.json，替换实际 authority、profile、宿主映射及需要的关联文件。
python3 -m opena2a --config config.json
```

程序在 `http://127.0.0.1:8765` 启动并尝试打开浏览器。按 Ctrl+C 停止。指定另一个本机端口或关闭自动打开：

```bash
python3 -m opena2a --config config.json --port 8766 --no-open
```

### 局域网访问

```bash
opena2a --config config.json --host 0.0.0.0 --no-open
```

在可信局域网内访问 `http://<服务端当前网卡的 IPv4 地址>:8765/`。服务无登录鉴权，访问者可见名册与目录信息；不要直接开放公网。Demo 同样可显式选择监听地址。

### 本开发机的 Agent Edge 验收记录

以下为本开发环境的历史配置及操作记录，新机器不需要这些绝对路径、桥接工具或端口转发。

2026-10-02 确认支持按需开放局域网。在有网络权限的本机终端运行：

```bash
cd /home/shenzhou/Codes/Agents/opena2a
python3 -m opena2a --config .worktree/agent-os-v1/config.json --host 0.0.0.0 --port 29004 --no-open
```

`0.0.0.0` 表示监听全部 IPv4 接口。局域网其他电脑访问 `http://<shenzhou 的局域网 IPv4 地址>:29004/`；用本机 `hostname -I` 查看地址，选择实际局域网接口。当前是无登录的只读名册，局域网访问者可看到页面中的 Agent、项目和目录信息。

保持服务终端运行，另开本机终端在共享 Windows Agent Edge 中打开任务专用标签页：

```bash
remote-browser --session opena2a-lan-20261002 open http://127.0.0.1:29004/
```

该地址使用 Agent Edge 已有的同端口转发；验证局域网直连时，在同一任务标签页导航到上面的局域网地址。保留标签页供人查看，不关闭其他任务的标签页。若端口已被其他程序占用，可改用已转发的 29005–29007 中空闲端口，并同步替换两个命令里的端口。

出现 `Operation not permitted` 时，需要在有 socket 权限的本机终端执行；这不代表服务已启动，也不能据此判断 Edge 本身离线。2026-10-01 切换 Full Access 后，V1 的 31 项测试全部通过。2026-10-02 已恢复 `0.0.0.0:29004` 服务，当前 LAN 地址为 `192.168.31.251`，本机通过该地址读取成功；Agent Edge 专用会话 `opena2a-lan-20261002` 可通过已有端口转发访问 `127.0.0.1:29004`。Windows 直接访问 LAN 地址仍超时，跨机访问尚未验收通过。IP 会随网络接口变化，应以本机当前地址为准。桥接不可用时，在 Windows 启动 **Agent Edge.lnk** 后再执行打开命令。

也可安装到自己的 Python 环境，再使用同一入口：

```bash
python3 -m pip install .
opena2a --config /absolute/path/config.json
```

展示和分类不调用模型。AO CLI 必须已经安装；服务只读取明确配置的注册域，不负责初始化 AO 或注册 Agent。

## 配置读取范围

新机器先创建配置文件。下面是通用样例，替换自己的来源和宿主映射；不是对这台机器的实际声明：

```json
{
  "schema_version": 1,
  "ao_cli": "ao",
  "current_host_id": "my-machine",
  "sources": [
    {
      "authority_id": "my-authority",
      "profile_id": "development",
      "db": null,
      "host_map": {"local": "my-machine"},
      "local_only": false
    }
  ],
  "bindings_file": null
}
```

`authority_id/profile_id` 必须来自已有 AO 环境；多个域逐项配置。`db` 为 null 时使用 AO 该域的默认库，也可指定明确的绝对路径。`host_map` 把这个来源的宿主标识映射到机器身份；只有映射到 `current_host_id` 的记录计入本机。宿主无法确认时单列“主机未知”，远端记录不计入本机列表。

`bindings_file` 可以为 null，名册仍可查看。需要项目和运行分类时，填一个绝对路径，文件格式见 [Run/Task 关联合同](../spec/agent-directory-v1.md)。关联由现有 Planner、注册方或操作者明确提供；它不能增加新的注册 Agent。

## 一次查看怎么完成

1. 打开首页，查看本机注册数量、主机未知数量和已接入范围。
2. 选择 Project，再选择某次 Run；可以同时选择登记工作目录。
3. 展开 Agent 详情，查看该 Run 的 Task、任务执行目录、完整注册身份和来源引用。
4. 使用刷新按钮，或等待 5 秒自动刷新。筛选条件在刷新后保留；服务也会复用至少 5 秒内的快照。

Agent 可参与多个 Run/Task，同一身份在总数中只计一次。不同注册域中的同名 Agent 分别计数。Worktree 筛选固定使用 Registry 最近登记的目录；详情中的执行目录表示那次任务的明确关联，两者可以不同。

“已注册”不表示在线。目录未知、未关联项目/运行、来源读取失败和合法的空名册分别显示。来源失败时若有旧快照，会显示陈旧标记和上次成功读取时间；页面数字代表已读取的配置范围，不能自动称为整台机器的全部 Agent。

本机 `.worktree/agent-os-v1/bindings.json` 包含 OpenA2A 项目归属及一组经过核实的 agent-costbook 历史 Run/Task 关联。它是明确的关联快照，不自动同步所有历史运行。实际交付与验证范围见 [Release Notes](../release-notes.md)（历史 V1 验证原稿已归档至本机 `.docs/tasks/archive/`）。

## 使用 Agent 关系图

V1.1 的关系图已完成代码集成，范围验收已通过，详见 [V1.1 关系图契约](../spec/agent-graph-v1.1.md) 与 [Release Notes](../release-notes.md)。切换“列表 / 关系图”后，关系图默认按登记目录分组，也可以切换为 Project 或 Run；列表和关系图共用文本搜索及 Project、Run、登记工作目录筛选。关系图只绘制 Agent 节点，不会把 Task 画成节点。

有多个分组归属的 Agent 只由一个框承载节点。选中节点并打开详情，可选择它的承载框；节点仍显示其他分组归属。点击分组框可按该框成员筛选，再点清除框筛选恢复结果；框也可折叠或展开。切换分组模式会清除先前的框成员筛选。

选择一个 Agent 后，详情展示与列表中相同的完整 Task assignment。图中的细半透明实线没有箭头，只表示来源数据中的明确 assignment 关联；图例也明确说明它不代表 Agent 通信连接或在线状态。没有共同 Task assignment 时不生成关系线。来源读取失败而使用旧快照时，页面仍会显示 stale（陈旧）来源标记。

初始画布以可读性为先，首屏只显示部分分组框。可平移、缩放或搜索后查看目标 Agent；手动执行“适配画布 / Fit all”可查看全局，但 Agent 节点和文字可能变小。要回到清楚的局部视图，可点击“+”逐步放大并平移；切换分组模式会恢复该模式的初始可读视口。重置筛选本身不会重置视口。

5 秒自动刷新会保留列表或关系图视图、分组模式、承载选择、框折叠状态、当前焦点以及画布缩放和平移。关系图功能在本机运行，不调用新模型、不增加运行依赖，也不从 CDN 加载资源。

截至 2026-10-02，这次真实来源观测为 76 个本机 Agent、1 个主机未知 Agent；只有 2 条已读 membership，尚无 Agent 对共享同一 Task 的组合，因此当前真实数据没有可展示的同 Task 关系线。该数量反映本次来源快照，会随数据变化，不是产品内置数量。

## 常见启动和读取结果

| 页面或终端结果 | 处理方式 |
|---|---|
| 缺少 `--config` | 提供上面的明确配置路径 |
| `config_invalid` | 检查版本、字段名、类型、重复来源及绝对路径；合同规定未知字段拒绝 |
| 端口已占用 | 用 `--port` 选择另一个本机端口 |
| `source_unavailable` | 用该配置中的 AO 可执行文件和 authority/profile 手动执行 `agent-registry … list`，检查安装和来源 |
| `source_timeout/source_invalid/source_conflict` | 按界面显示的域检查来源响应；旧数据有陈旧标记时可继续查看 |
| `bindings_unavailable/bindings_invalid` | 检查关联文件是否可读、引用是否完整；注册名册仍展示 |
| 页面“未关联运行/任务” | 当前关联文件没有对应关系；不能把 AO `task_ref` 自动当作已确认的 DAG 节点 |

界面只提供名册读取；任务执行、Agent 通信和 DAG 调度仍由已有系统负责。
