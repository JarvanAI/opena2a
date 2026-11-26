# 文档目录协议

本仓库遵循 Arborist-Orca（A-O）文档目录协议，明确区分**本机工作文档**（`.docs/`）与**进 Git 共享文档**（`docs/`）。

## 1. 本机工作文档（`.docs/`，不进产品 Git）

单次任务与本机历史归档保存在 `.docs/`（已写入 `.gitignore` 与 `.git/info/exclude`，不提交至产品 Git；如需单独记史由同仓 `hgit/` 托管）：

```text
.docs/
  tasks/<MM-DD>-<task-key-lower>-<task-slug>/   # 临时：只属于这一次任务
    spec.md          # 本次要交付的行为、背景与要求
    acceptance.md    # 可选：本次怎样算做完、跑哪些检查
    exec-plan.md     # 可选：normal 任务需要时写，simple 任务不写，不放空占位
    其他笔记、调研    # 平铺放在任务目录里，不建子目录
  tasks/archive/     # 已完成/历史归档任务与迁出的历史规划/调研材料
  fact/              # 长期（仅本机）
    spec/            # 现在是什么样：行为约束、词汇、边界、所有权
    decisions/       # 为什么这样选：只追加，接受后不改写，被取代时另写一篇
    guides/          # 怎么操作：可反复照着做的步骤
```

## 2. 进产品 Git 的共享文档（`docs/`）

面向所有克隆者与协作者的共享文档统一保存在 `docs/`，结构与 `.docs/fact/` 同名同义：

```text
docs/
  README.md                       # 文档地图，只放链接，不抄正文
  roadmap.md                      # 路线图：打算交付什么；上线后条目移到 release-notes.md
  release-notes.md                # 已交付里程碑与版本说明
  document-directory-protocol.md  # 本协议
  spec/                           # 现在是什么样：契约、架构、接口与验证边界（持续更新至现态）
  decisions/                      # 已接受的设计决策与 RFC（只追加，被取代时另写一篇）
  guides/                         # 怎么操作：安装、配置、使用、运维与排障指南
  assets/                         # README 与文档引用的静态图片资源
```

## 3. 核心取舍与维护规则

1. **临时与长期分离**：一次性执行计划、过程评审与阶段性调研（会随时间过时）留在 `.docs/tasks/` 及 `.docs/tasks/archive/`，不再在 `docs/` 中长期维护 `planning/`、`research/`、`milestones/`。
2. **两条分类标准**：
   - **更新方式**：`decisions/` 只追加（ADR 习惯），接受后不改写，被取代时新增一篇并标明取代关系；`spec/` 与 `guides/` 始终改写到当前真实状态。
   - **读者意图**：`spec/` 回答“现在是什么样”（reference），`guides/` 回答“怎么操作”（how-to）。
3. **随代码同步**：当变更修改了持久契约、架构决策或运维步骤时，在同一变更中同步更新 `docs/spec/`、`docs/decisions/` 或 `docs/guides/`，并在必要时维护 `docs/README.md`、`docs/roadmap.md` 与 `docs/release-notes.md`。
4. **项目管理工具外置**：Linear 等看板不复制到 `docs/` 树中，仅在 `docs/README.md` 与 `docs/roadmap.md` 中保留索引。

参考上游协议：[Arborist-Orca 文档目录协议](https://github.com/JasonJarvan/Arborist-Orca/blob/main/docs/document-directory-protocol.md)
