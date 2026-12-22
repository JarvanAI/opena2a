# OpenA2A

[English](README.md)

**本机 AI Agent 名册与关系图 WebUI —— 只读、零外部运行时依赖、不消耗模型 token。**

> [!NOTE]
> 当前 WebUI 为中文界面（`zh-CN`），README 提供英文和中文入口。

OpenA2A 用于在本机清晰查看来自 Arborist-Orca (AO) 注册域中的 Agent 分布（按 Project、Run 及登记工作目录整理），并追踪分配到同一 Task 的显式关联。项目完全基于 Python 标准库服务端以及浏览器原生 JavaScript 与 SVG 实现，无前端构建步骤、无 npm/CDN 外部依赖、无运行时大模型调用。

愿景：一句话让电脑变成 Agent OS。当前交付为只读名册与关系图。

---

## Agent 关系图

![OpenA2A 多 Agent 关系图](docs/assets/agent-graph-desktop.png)

> [!NOTE]
> **截图说明**：上图为在 Windows Edge 浏览器中完成的真实验收截图，采用 **100 个合成 Agent 的压力测试数据集**。点选特定 Agent 后，仅展示与其具有完全相同 Task 分配的一跳显式关联。细半透明实线为无向的相同 Task 成员关联，**不代表实际通信、监督关系、前后依赖或在线状态**。
>
> 免 AO Demo 的新截图待 Agent Edge 浏览器桥恢复后采集。

<details>
<summary>查看窄屏（移动端）布局截图</summary>

<img src="docs/assets/agent-graph-mobile.png" alt="OpenA2A 窄屏关系图：画布与下置的 Agent 详情" width="390">

</details>

---

## 通过安装 Skill 一键配置（Agent 自动安装）

直接把安装 Skill 发给同事的编码 Agent（Codex / Claude Code / Antigravity 等），按指引即可完成 CLI、MCP（含可选跨 CLI 派活 `opena2a-subagent`）、共享技能链接与账号初始化验收：

- [skills/opena2a-install/SKILL.md](skills/opena2a-install/SKILL.md)（`https://raw.githubusercontent.com/JarvanAI/opena2a/master/skills/opena2a-install/SKILL.md`）

---

## 试用免 AO Demo

无需事先部署 Arborist-Orca (AO)、无需模型 API Key、无需外部服务即可直接启动体验：

```bash
git clone https://github.com/JarvanAI/opena2a.git
cd opena2a
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
opena2a --demo
```

启动后在浏览器打开 `http://127.0.0.1:8765`。

- **零配置**：直接读取包内内置的合成数据快照（包含 3 个 Project、12 个合成 Agent，页面顶部带有持续可见的双语合成数据横幅）。
- **命令行参数互斥**：`--demo` 与 `--config` 为互斥参数，不可同时使用。Demo 模式绝不读取个人配置、绝不执行 AO 子进程，也不扫描本地目录。
- **离线运行时**：安装包时若本地缺少 wheel 可能会通过 pip 下载构建工具，但 Demo 运行期间完全不需要外部网络或第三方后端服务。

---

## 接入真实 AO 注册表

若要连接本机的真实 Arborist-Orca (AO) 注册源：

1. 复制配置模板：
   ```bash
   cp examples/ao-directory.config.json config.json
   ```
2. 编辑 `config.json`，将占位字段（`my-authority`、`profile_id`、`current_host_id` 以及 `host_map`）替换为你的真实 AO authority 与本机宿主映射（详见 [使用说明文档](docs/guides/usage.md) 与 [文档地图](docs/README.md)）。
3. 使用显式配置启动：
   ```bash
   opena2a --config config.json
   ```

默认地址为 `http://127.0.0.1:8765`。如需在可信局域网访问，用 `--host` 绑定接口的 IPv4 地址。`--host 0.0.0.0` 会在所有接口上提供名册和额度，局域网访问只放行 `--serve-host <局域网地址>` 指定的 Host。Web UI 本身没有身份鉴权。

---

## 功能能力与数据边界

| 维度 | 当前产品行为 |
| --- | --- |
| **名册与分组** | 支持按登记目录、Project（项目）、Run（运行）分组；列表与关系图共用多字段搜索与组合筛选。 |
| **身份与来源** | 展示完整注册身份、宿主映射状态、Run/Task 归属、数据来源及陈旧/读取失败状态；同名不同域严格区分。 |
| **关系线语义** | 点选 Agent 显示同 Task 的一跳显式关联。连线仅表示具有相同完整 Task assignment 的无向成员关系；**不代表通信、依赖、监督或在线状态**。 |
| **视图与状态** | 画布缩放、平移、适配；后台 5 秒轮询刷新自动保留当前选中的 Agent、缩放比例与视口位置。 |
| **极简无膨胀** | Python 标准库 HTTP 服务，原生 JS/SVG，零 npm 依赖、零 CDN 请求、零运行时 LLM 调用。 |

### 它不是什么（当前产品边界）

- **WebUI 范围**：目录展示已登记的 Agent 与其关系。确认后的派活由 Orca 共享 Skill 执行。
- **不探测在线状态**：“已注册”仅反映注册源元数据，不代表进程存活或在线。
- **不是通信有向无环图**：不展示消息传输记录、审核流向或执行先后。Task DAG 展示为产品 V2 规划目标，当前尚未实现。

---

## 在 Orca 中推荐与派活

先在 `~/.config/opena2a/accounts.toml` 中配置账号占位符及本机映射，文件权限设为 `0600`。推荐使用已有的模型清单、AA 快照、标签和额度缓存，每次结果都写入本机 SQLite。 [账号配置示例](opena2a/data/accounts.example.toml)

运行 `opena2a accounts show` 查看订阅状态、已记录的额度用量和重置卡，或加 `--json` 查看结构化输出。命令读取本地缓存，推算的重置时间标为 `projected`。月度推算需要两条相隔一个月度窗口的重置记录。已知订阅续费日时，可在 `accounts.toml` 中设置 `renews_on = 2030-01-02`。

```sh
opena2a strategy version
opena2a recommend --role worker --task implement --brief
opena2a dispatch --role worker --task implement -- --worktree current --spec-file '<task-file>'
opena2a report --phase finish --dispatch-id '<dispatch-id>' --status completed
opena2a dispatch audit --run '<run-id>'
```

用 `--explain` 查看完整推荐依据，用 `--json` 读取结构化结果。一步派活凭 Orca 回执登记 start。补记已有 start 时，向 `report --phase start` 提供确切的 route、candidate 和 dispatch ID。

用 Python 3.11 或更高版本安装 OpenA2A，再从仓库复制或链接共享 Skill。 [OpenA2A Skill](skills/opena2a/SKILL.md)

```sh
mkdir -p ~/.agents/skills
cp -R skills/opena2a ~/.agents/skills/
```

---

## Linux 常驻服务

用户服务更新本机额度缓存，并向 rootorc 投递运行告警。前台演练使用私有配置和隔离的数据目录。

```sh
install -d -m 0700 ~/.local/share/opena2a/daemon-drill
OPENA2A_DATA_DIR="$HOME/.local/share/opena2a/daemon-drill" \
  opena2a daemon --once --dry-run --config "$HOME/.config/opena2a/daemon.toml"
OPENA2A_DATA_DIR="$HOME/.local/share/opena2a/daemon-drill" \
  opena2a daemon --health --json
```

将服务配置保存为 `~/.config/opena2a/daemon.toml`，权限设为 `0600`。用 `orca_environment` 选择要观察的 Orca Runtime，可用 `runtime_id` 锁定。用 `registry_config` 指向 AO 目录配置。没有 Registry 时，为每位 rootorc 配置一项 `[[recipients]]`，填写 canonical `name` 和格式为 `run:<run-id>` 的 `mailbox`。

Human 告警写入权限为 `0600` 的 `~/.local/share/opena2a/human-alerts.jsonl`。用 `human_channel = "file"` 只写文件。默认 `"auto"` 在有 `DISPLAY` 或 `WAYLAND_DISPLAY` 且可连接桌面通知时也会尝试 `notify-send`。

要通过飞书机器人私信接收 Human 告警和每日汇总，请在服务账号下配置好 `lark-cli` 的机器人权限，并确保服务的 `PATH` 能找到 `lark-cli`。在 `daemon.toml` 中加入以下配置。

```toml
human_channel = "feishu"
transport = "lark-cli"
```

在 `~/.config/opena2a/secrets.env` 中将 `FEISHU_USER_OPEN_ID` 设为收件人的飞书 open ID。该文件使用 `KEY=value` 格式，权限设为 `0600`。

要发送到飞书群，请添加群自定义机器人，保留上述 `human_channel` 设置并改用 `transport = "webhook"`。省略 `transport` 时默认使用 webhook。将机器人的 HTTPS webhook 以 `FEISHU_WEBHOOK_URL` 写入 `secrets.env`。机器人启用签名校验时，在同一文件中设置 `FEISHU_SECRET`。

飞书告警包含范围或账号占位符、事件代码、回执号和确认命令。会话告警和 `opena2a events show` 还会显示可用的 Orca 派活 ID、任务 ID、终端句柄及通过隐私检查的任务标题。每日汇总包含各类计数，也可用 `opena2a daemon --summary` 查看。飞书发送失败时，服务记录 `human_channel_feishu_failed`，并写入私有 Human 告警文件。

请在与服务相同的 HOME 下运行 `opena2a daemon --health --json`，并在看过告警后运行 `opena2a daemon --ack '<receipt-id>'`。两条命令都使用默认数据目录 `~/.local/share/opena2a`。在隔离 HOME 或演练中执行任一命令时，用 `OPENA2A_DATA_DIR` 指定服务或演练数据目录的绝对路径。`--config` 只指定 TOML 文件。

读屏检测仅匹配可见一屏中的固定提示。滚出屏幕或被重绘覆盖的提示可能漏报。

wheel 包含 [opena2a.service](opena2a/data/systemd/opena2a.service)。先用 `ExecStart` 中的绝对路径验证 `opena2a daemon --help`，再从仓库运行 `systemd-analyze --user verify opena2a/data/systemd/opena2a.service`。默认入口为 `~/.local/bin/opena2a`。实际安装入口不同，或账号工具需要专用 `PATH` 时，配置私有的 `~/.config/systemd/user/opena2a.service.d/override.conf`。覆盖 `ExecStart` 前先写一个空的 `ExecStart=`。在私有 daemon 配置中选择 Orca Runtime。

Human 确认启用后，rootorc 在选定的 Runtime 创建一个标题为 `opena2a-daemon` 的 Orca 普通 shell，用作发信身份。无法核验发信终端时，服务记录发信方告警并继续推进投递梯子。

将单元安装到 `~/.config/systemd/user/` 并运行以下命令。

```sh
install -D -m 0644 opena2a/data/systemd/opena2a.service ~/.config/systemd/user/opena2a.service
systemctl --user daemon-reload
systemctl --user enable --now opena2a.service
systemctl --user status opena2a.service
opena2a daemon --health --json
```

用 `systemctl --user stop opena2a.service` 暂停。停止并取消自启用 `systemctl --user disable --now opena2a.service`。卸载时先停用，再移除单元和专用 drop-in，随后运行 `systemctl --user daemon-reload`。保留数据目录可继续使用 quota、recommend 和 report。

---

## 额度面板

`opena2a quota show --compact` 以账号、额度池和窗口为单位显示剩余量、重置时间、预计用完时间（`exhaustion` 列）与采集时间。Agent 可用 `opena2a quota show --cached --json` 读取额度读数和预测。

用户级 systemd 单元 [opena2a-web.service](opena2a/data/systemd/opena2a-web.service) 在 `127.0.0.1:53430` 提供名册 `/` 和额度 `/quota`，读取 `~/.config/opena2a/ao-directory.json`。两个只读 API 为 `GET /api/directory` 和 `GET /api/quota`。通过 Tailscale Serve 访问时，在本机 systemd drop-in 的 `ExecStart` 末尾追加 `--serve-host <Serve 主机名>`。额度视图读取 daemon 已采集的 SQLite 数据，并标记陈旧或不可用的读数。

额度页按服务商和账号分组。可在私有文件 `~/.config/opena2a/account-labels.toml`（权限 `0600`）中按稳定账号 ID 设置展示名，例如 `[labels]` 下的 `"<codex-plus>" = "fixture@example.com"`。可访问 Web UI 的用户也能通过其额度 API 读取这些展示名。CLI 和采集仍使用稳定账号 ID。

每个额度窗口显示最新用量、预测用完时刻或重置时的预计剩余量。有近期样本时也显示历史走势。页首汇总预计在重置前用完和已经用完的额度池。`GET /api/quota` 每行的 `history` 字段最多包含预测回看期内最新的 60 个 `[观测时间, 已用百分比]` 点，按时间升序排列。

当私有账号配置中有一个 DSH 账号时，daemon 同批读取 DeepSeek 官方余额。它仅从拥有私有权限的 `~/.dsh/.credentials.yaml` 读取 API key。数据库迁移新增独立的 `quota_balances` 表，只保存占位符、余额、币种、可用状态和采集时间。JSON 的 `balances` 字段承载余额，百分比窗口及路由推荐继续使用 `rows`。

## 平台支持与验证范围

- **Linux**：Python 3.10/3.13 的单元测试、HTTP、图模型及隔离 wheel 检查均通过 CI。
- **macOS**：上述 Python 3.10/3.13 检查已通过 macOS CI；用户 Mac 上接入真实 AO 仍未验收，继续按尽力兼容提供支持。
- **Windows**：已通过 Windows Edge 浏览器验收；Windows 原生服务端运行 AO 尚未完成验证（不宣称支持 Windows 原生 AO 服务端）。

---

[CI 证据](https://github.com/JarvanAI/opena2a/actions/runs/37330775883) · [验证范围](docs/spec/v1.2-open-source-preview-verification.md) · [文档地图](docs/README.md)

## 路线图

- **产品 V1（已实现）**：本机只读 Agent 名册 WebUI（支持 AO authority/profile 注册域读取）。
- **产品 V1.1（已实现）**：原生 SVG Agent 关系图与同 Task 显式关联分析。
- **产品 V1.2（当前候选预览版 `0.2.0a1`）**：免 AO `--demo` 模式、合成示例快照展示、开源发布材料完备化。
- **产品 V2（规划中）**：任务运行 DAG WebUI，展示节点状态与负责 Agent。更多演进详见 [docs/roadmap.md](docs/roadmap.md) 与 [docs/release-notes.md](docs/release-notes.md)。
- **长期技术储备**：远端 A2A 协议与邮箱通信 RFC，保留于 [docs/decisions/0001-opena2a.md](docs/decisions/0001-opena2a.md)。

---

## 参与贡献与开发

欢迎参与贡献与提交反馈！请参考：
- [CONTRIBUTING.md](CONTRIBUTING.md)：本地测试命令（`unittest`、Node.js 模型测试、离线 wheel 打包检查）与代码规范。
- [问题与需求模板](.github/ISSUE_TEMPLATE/)：提交 Bug 报告或功能建议。

---

## 发布状态与开源许可

当前版本为 `0.2.0a1` 开源预览候选版本，仓库当前仍为私有，尚未在 PyPI 正式发布。

OpenA2A 基于 [MIT 许可证](LICENSE) 开源 &copy; 2026 JarvanAI。
