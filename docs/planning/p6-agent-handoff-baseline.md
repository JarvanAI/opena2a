# Agent Handoff 迁移基线

D37 固定来源为 Agent Handoff 本地提交 `1c3b67b18036954751a7705f50f590005d9abc06`。该提交包含 continuation 阅读说明与生成物忽略规则。来源项目在 `pyproject.toml` 声明 Apache-2.0，迁入的实现及其测试保留该许可。OpenA2A 的现有代码使用 MIT。 [Apache-2.0 许可副本](../../LICENSE.agent-handoff)

| 来源路径 | 代表性契约 |
| --- | --- |
| `src/agent_handoff/adapters/` | Claude Code 项目 JSONL、Codex rollout、Antigravity transcript/full、Cursor SQLite/导出、Grok live/导出均产出统一回合 |
| `session-handoff` | 摘要必填，输出 JSON envelope，可写到指定文件 |
| `session-continue` | 显式 provider 与文件可读出公开对话，裁剪工具输出和推理 |
| `session-distill` | 保留 stdout、指定摘要/手册路径和历史子命令 |
| `session-search` | 支持文本与 JSON、显式引擎，自动模式从 agentsview 降级到 embedded FTS5 |

在临时目录提取该提交的 `src` 和 `tests`，运行合成的 adapter、continuation 和 output 单元测试 12 项，以及 search 和 namespace 测试 15 项。迁移仅提取相应源码和合成测试。实机 benchmark、真实 transcript、egg-info 和旧顶层 Python namespace 不进入迁移清单。四个专用命令通过 OpenA2A wheel 的入口完成兼容验收。
