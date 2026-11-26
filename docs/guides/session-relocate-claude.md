# P-session-relocate-claude：把 Claude Code 会话带着上下文搬到另一个 worktree

- **编号**：P-session-relocate-claude（JAR-49，设计见 [0010 §10.7](../decisions/0010-agent-os-runtime-design.md)）
- **状态**：手动手册，来自 2026-11-19 的首次 dogfood（成功）。P6 之后由 `opena2a session relocate` 执行同样的步骤。
- **适用版本**：Claude Code 2.1.327–2.1.328，Orca 1.4.263。版本不在这个范围内，先在一个不重要的会话上实测，再更新本行。
- **谁可以执行**：rootorc，或 rootorc 派的 worker。每次搬迁都要先经 Human 或 rootorc 确认，a2aops 不自动触发。
- **例外说明**：第 2 步要往别的 Agent 终端输入 `/exit`，这是写明的例外（同 P-agy-global-switch），别的手册不得照搬。

下文的 `<env>` 是 Orca 环境名，`<old>` / `<new>` 是新旧终端句柄，`<old_wt>` / `<new_wt>` 是新旧 worktree id，`<sid>` 是会话 ID，`<old_slug>` / `<new_slug>` 是 Claude 项目目录名。所有 Orca 命令都显式带 `--environment <env>`。

## 1. 前置检查（只读）

1. **核对 Orca 运行时**：`orca status --environment <env> --json`，记下 `runtimeId`。后面每条命令返回的 `_meta.runtimeId` 都必须和它一致，不一致就停。
2. **核对会话空闲**：
   - `orca terminal read --environment <env> --terminal <old> --screen --json`：屏幕停在空闲提示符，没有正在运行的工具调用；
   - `~/.claude/sessions/<pid>.json` 里 `status` 为 `idle`；
   - 会话没有挂着后台任务。有的话等它结束，否则不搬。
3. **核验原 shell 的入口并记下启动参数。** 按 D46 取原 Orca shell 的 PATH 中首个 `claude`，解析至最终目标。链接链最多 40 级，遇到环或无法核验的入口时停止。链接、目标及经过的目录应归当前用户或 root 所有。目标应为当前用户可执行的普通文件。目录和目标不得有 other 写权限，sticky 目录可例外。包装入口必须与内层 Claude 可执行文件不同。
   - 组或 ACL 的有效写权限可以通过。以 `launcher_shared_write: true` 提醒批准人，省略路径和用户名。
   - 在私有计划中记录每个链接的 `lstat` 设备、inode、修改时间、大小和链接目标原文，以及最终文件的设备、inode、修改时间、大小和权限位。记录模型、effort、权限参数与 tab 标题。
   - 在私有计划中记下源 Claude 进程是否设置了 `HOME`、`CLAUDE_CONFIG_DIR` 和 `ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR`，以及它们的原始值。对外只用 `config_env` 报告 `inherited` 或 `explicit`。
4. **核对旧 tab 只有一个 pane**：`orca terminal list --environment <env> --worktree id:<old_wt> --include-visual-layouts --json`。有分屏的话，第 6 步不能按 tab 关。
5. **核对身份与编排绑定**：
   - 查 A-O Registry 有没有登记这个终端，登记了的话搬完要重新绑定；
   - 查它是不是某个 Orca Run 的 coordinator（`orchestration run-current`），是的话搬完要 `run-use`。
6. **盘点文件**：
   - 主记录 `~/.claude/projects/<old_slug>/<sid>.jsonl`。slug 的规则是把绝对路径里的 `/` 换成 `-`。
   - 项目记忆 `~/.claude/projects/<old_slug>/memory/`。看目标的 `<new_slug>/memory/` 是否已经存在。
   - `~/.claude/file-history/<sid>/` 和 `~/.claude/session-env/<sid>/` 只按会话 ID 索引，不用动。
   - `~/.claude/history.jsonl` 不用改。

## 2. 步骤

1. **备份**：把 `<sid>.jsonl` 复制到 `~/.local/share/opena2a/backups/<日期>/`（目录 0700，文件 0600）。
2. **优雅退出**：`orca terminal send --environment <env> --terminal <old> --text "/exit" --enter --json`。
   - 验证原 Claude 进程已经退出，Orca shell 重新在前台；
   - 旧屏幕出现 `Resume this session with: claude --resume <sid>`。
   - 旧进程没退出就停，绝不在它还活着时移动文件。
3. **再备份一次，然后移动**：退出时会再写入最后几行，所以要重新复制备份。然后执行 `mv ~/.claude/projects/<old_slug>/<sid>.jsonl ~/.claude/projects/<new_slug>/`（目录不存在就按 0700 建）。
   - 用 `mv` 不用 `cp`，否则同一个会话 ID 出现在两个项目里，agentsview 和会话检索会冲突。
   - 不用改 JSONL 里旧的 `cwd` 字段，恢复后会自动用新进程的目录。
4. **合并项目记忆**：把 `<old_slug>/memory/` 里目标没有的文件复制过去，同名文件不覆盖、列出来交给 rootorc 处理；`MEMORY.md` 的索引行按需合并。如果搬迁前写过"新会话接手"之类的记忆，改成"同一会话搬迁"。
5. **新建 tab 并恢复**：

   启动前按同一规则核验目标 shell 的 PATH 入口，逐项比对已批准的链接链和目标文件记录。有变化时停止启动并按失败流程处理。自动恢复遇到这种情况时报告 `launcher_changed`。
   恢复时使用源 Claude 进程的环境原值，移除源进程未设置的变量。源进程没有设置 `CLAUDE_CONFIG_DIR` 时，恢复时也保持未设置，即使目标 shell 设置了该变量。按原值核验实际配置根与计划一致后再启动。

   ```sh
   orca terminal create --environment <env> --worktree id:<new_wt> \
     --title "<原 tab 标题>" \
     --command "<已核验的 Claude 入口> <原权限参数> --effort <原 effort> --resume <sid>" --json
   ```

   启动时保留源会话的插件环境与参数。
6. **检查首次使用界面。** 用 `orca terminal wait --environment <env> --terminal <new> --for tui-idle --timeout-ms 15000 --json` 等待，再读屏。替换终端出现主题选择、首次使用、登录、项目信任或找不到会话的提示时，停止迁移并按失败流程回滚。保留现场，勿向提示界面输入内容。

## 3. 事后验证（全部通过才关旧 tab）

1. 读新屏：历史对话完整恢复，停在空闲提示符，没有报错。
2. `~/.claude/sessions/` 里有新 pid 的记录，`sessionId` 是 `<sid>`，`cwd` 是新目录，`status` 是 `idle`。
3. `orca terminal list --worktree id:<new_wt> --include-visual-layouts`：状态栏显示新目录和分支，模型、effort、上下文占比和原来一致。
4. 如果前置检查第 5 项登记过身份或 Run，现在重新绑定 Registry，并执行 `orchestration run-use`，然后新鲜读回核对。
5. 关闭旧 tab：`orca terminal close --environment <env> --terminal <old> --tab --json`。然后复查两个 worktree 的布局：旧 tab 消失，其他 tab 不受影响，`runtimeId` 始终一致。

## 4. 失败时

第 5、6 步或事后验证任何一项失败：

1. 关闭新 tab，确认没有新的 Claude 进程占用 `<sid>`；
2. 把 JSONL 原样移回 `~/.claude/projects/<old_slug>/`（或用备份恢复）；
3. 在仍然保留的旧 tab 里，按 D46 重新核验原 shell PATH 中的 Claude 入口，并与已批准记录逐项比对。入口变化时先核验当前入口并重新取得启动批准。按步骤 5 核验配置根，用核验通过的入口、源进程的原始配置环境、原参数和 `--resume <sid>` 恢复原会话。
4. 把失败的步骤和屏幕内容报给 rootorc，不猜着重试。

## 5. 顺带的发现

- 搬迁后给新终端发 Orca 邮件时，如果 Human 正在输入框打字，Orca 会返回 `recipient_delivery_held`，等草稿发出或清空后再投递。这是正常的保护，不要往对方终端打字绕过。
- 目标如果是子 worktree，Claude 项目目录按子 worktree 的绝对路径编码，记忆也要放到那个目录下。
