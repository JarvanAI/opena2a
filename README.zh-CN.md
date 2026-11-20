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
- **离线运行时**：安装包时若本地缺少 wheel 可能会通过 pip 下载构建工具，但服务运行期间完全不需要外部网络或第三方后端服务。

---

## 接入真实 AO 注册表

若要连接本机的真实 Arborist-Orca (AO) 注册源：

1. 复制配置模板：
   ```bash
   cp examples/ao-directory.config.json config.json
   ```
2. 编辑 `config.json`，将占位字段（`my-authority`、`profile_id`、`current_host_id` 以及 `host_map`）替换为你的真实 AO authority 与本机宿主映射（详见 [使用说明文档](docs/usage.md)）。
3. 使用显式配置启动：
   ```bash
   opena2a --config config.json
   ```

*默认地址*：`http://127.0.0.1:8765`。如需开放可信局域网访问，可添加 `--host 0.0.0.0`（注意：服务无身份鉴权，切勿暴露在非受信公网）。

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

```sh
opena2a recommend --role suborc --task design --json
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase start
opena2a report --route-id '<route-id>' --candidate-id '<candidate-id>' --phase finish --status completed
```

在派活前报告 start，在任务结束后报告 finish。两个阶段默认在来源缓存过期时刷新一次，加 `--cached` 可直接用缓存读数。配套 worker 用自己的候选 ID 单独报告起止。

用 Python 3.11 或更高版本安装 OpenA2A，再从仓库复制共享 Skill。使用其他 Skills 目录的 Agent 可链接到共享目录。启动前如何确认候选、工作区和账号，见 [OpenA2A Skill](skills/opena2a/SKILL.md)。

```sh
mkdir -p ~/.agents/skills
cp -R skills/opena2a ~/.agents/skills/
```

---

## 平台支持与验证范围

- **Linux**：Python 3.10/3.13 的单元测试、HTTP、图模型及隔离 wheel 检查均通过 CI。
- **macOS**：上述 Python 3.10/3.13 检查已通过 macOS CI；用户 Mac 上接入真实 AO 仍未验收，继续按尽力兼容提供支持。
- **Windows**：已通过 Windows Edge 浏览器验收；Windows 原生服务端运行 AO 尚未完成验证（不宣称支持 Windows 原生 AO 服务端）。

---

[CI 证据](https://github.com/JarvanAI/opena2a/actions/runs/37330775883) · [验证范围](docs/verification/V1.2-open-source-preview-results.md)

## 路线图

- **产品 V1（已实现）**：本机只读 Agent 名册 WebUI（支持 AO authority/profile 注册域读取）。
- **产品 V1.1（已实现）**：原生 SVG Agent 关系图与同 Task 显式关联分析。
- **产品 V1.2（当前候选预览版 `0.2.0a1`）**：免 AO `--demo` 模式、合成示例快照展示、开源发布材料完备化。
- **产品 V2（规划中）**：任务运行 DAG WebUI，展示节点状态与负责 Agent。
- **长期技术储备**：远端 A2A 协议与邮箱通信 RFC，保留于 `docs/rfcs/0001-opena2a.md`。

---

## 参与贡献与开发

欢迎参与贡献与提交反馈！请参考：
- [CONTRIBUTING.md](CONTRIBUTING.md)：本地测试命令（`unittest`、Node.js 模型测试、离线 wheel 打包检查）与代码规范。
- [问题与需求模板](.github/ISSUE_TEMPLATE/)：提交 Bug 报告或功能建议。

---

## 发布状态与开源许可

当前版本为 `0.2.0a1` 开源预览候选版本，仓库当前仍为私有，尚未在 PyPI 正式发布。

OpenA2A 基于 [MIT 许可证](LICENSE) 开源 &copy; 2026 JarvanAI。
