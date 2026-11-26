# OpenA2A Release Notes

记录已经交付并验证通过的里程碑与能力。历史任务草案与阶段性记录归档于本机 `.docs/tasks/archive/`。

## 2026-11：跨平台发行版与安装向导（`JAR-59`）

- **跨平台核心兼容**：实现 `opena2a/platform_compat.py`（Windows `msvcrt` 文件锁、POSIX 权限保护、跨平台 HOME 解析与进程终止）、按 OS 原生规范分层路径（Linux XDG / Windows `%APPDATA%` & `%LOCALAPPDATA%` / macOS `Application Support`），以及非 POSIX 管道 `ThreadedPipeReader` 与 UTF-8 编码加固。
- **环境探测与迁移包**：新增 `opena2a setup`（自动探测并登记复用 14 项本机工具、初始化脱敏配置、注册 Claude/Codex/Antigravity MCP、安装系统服务并支持 `--web-port`）与 `opena2a bundle export/import`（白名单导出、拒绝密钥、路径穿越与 SHA-256 校验）。
- **多平台安装器**：交付 Windows Tk/CLI 安装向导、`packaging/windows/install.ps1`（支持 `-InstallDir` / `-WebPort`）、Inno Setup 脚本、`packaging/linux/install.sh`、`packaging/macos/install.sh` 与 LaunchAgents 模板，详见 [guides/installation.md](guides/installation.md)。
- **实机验证**：在 Windows 11（9700X）与 Linux 双平台实测通过全量单测与服务部署。

## 2026-11：Agent OS 运行时、MCP 与目录治理（`JAR-39` / `JAR-56` Phase 1）

- **路由增强 Phase 1（`JAR-56`）**：新增空闲终端复用（`warm.py`）、SQLite v17 原子配额预占锁（`reservations.py`）与影子遥测（`telemetry.py`），接入 `agentsview` 历史会话同步。
- **只读 MCP 服务增强（`JAR-39`）**：升级至 MCP `2025-06-18` 协议与只读 `ToolAnnotations`，扩展至 10 个只读工具（新增 `opena2a_quota_usage`、`opena2a_models_cost`、`opena2a_strategy_check` 及预占查询）。
- **名册治理与跨项目邮件**：新增 `opena2a registry remove/prune`（默认 `--dry-run`、自动 `0600` 备份、保护活跃终端与 `rootorc`、`--include-old-runtimes` 严格校验）、Web `/` 多维筛选（项目/品牌/角色/绑定状态）以及 `opena2a agent check/reply` 跨 Orca 项目/Run 通信。

## 2026-10：`0.2.0a1` 开源预览候选版（V1 / V1.1 / V1.2）

- **独立免 AO 演示模式（`--demo`）**：单条 `opena2a --demo` 即可启动只读 WebUI（内置 12 个合成 Agent 跨 3 个 Project），与 `--config` 严格互斥，不触发任何本地外部进程或配置扫描。详见 [spec/agent-demo-preview-v1.2.md](spec/agent-demo-preview-v1.2.md) 与 [spec/v1.2-open-source-preview-verification.md](spec/v1.2-open-source-preview-verification.md)。
- **V1.1 Agent 关系图**：在只读名册之上提供原生 SVG 无向同 Task 关联图（支持桌面/窄屏布局与 100 Agent 压测验证），详见 [spec/agent-graph-v1.1.md](spec/agent-graph-v1.1.md)。
- **V1 只读 Agent 目录**：提供与 Arborist-Orca Registry 只读集成的名册视图与脱敏配置模板，详见 [spec/agent-directory-v1.md](spec/agent-directory-v1.md) 与 [guides/usage.md](guides/usage.md)。
- **开源基础材料**：MIT License、中英文 README、[CONTRIBUTING.md](../CONTRIBUTING.md) 与 [CHANGELOG.md](../CHANGELOG.md)。
