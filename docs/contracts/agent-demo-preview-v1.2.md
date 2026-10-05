# V1.2 开源预览：免 AO Demo 与交付契约

状态：用户已确认范围，2026-10-05。许可证 MIT，署名 JarvanAI；英文首页，中文入口；Linux 支持，macOS 尽力兼容，未有真实 Mac 环境验收。

## 用户场景与完成路径

新用户没有 AO，也没有注册 Agent：克隆仓库，在 Python 3.10+ 虚拟环境中安装，执行 `opena2a --demo`，浏览器展示明确标注为合成数据的关系图。可以按 Project / Run / 登记目录分组，点选 Agent 查看完整身份与同 Task 关联，切换列表、搜索、筛选。退出进程即停止服务，无需账号、模型、网络服务或个人配置。

已有 AO 的用户继续用 `opena2a --config config.json`；注册表与关联文件的读取、身份、失败降级、筛选及默认列表视图保持既有 V1/V1.1 契约。

```mermaid
flowchart LR
  CLI[CLI：二选一] -->|--demo| Fixture[包内合成快照]
  CLI -->|--config| AO[指定 AO 注册表 + 显式关联文件]
  Fixture --> HTTP[只读 HTTP /api/directory]
  AO --> HTTP
  HTTP --> Model[共用筛选与关系模型]
  Model --> Graph[SVG 关系图]
  Model --> List[列表]
```

## 实现边界

- `--demo` 与 `--config` 互斥且必须选一；Demo 分支不得读取个人配置、运行 AO 命令、扫描目录或写注册表。
- 包内提供 12–16 个合成 Agent、三个 Project、明确的 Run/Task 完整键及来源。所有工作目录均为虚构路径。使用 `schema_version: 1`，附加 `demo: true`；固定快照不模拟真实在线状态或实时事件。
- Demo 首次展示 Project 分组关系图，并有持续可见的双语合成数据提示。用户切换视图后，5 秒刷新不能重置选择；真实模式不能显示 Demo 提示。
- 关系线仍只表示同完整 Task 键的明确成员关系，仅聚焦时出现，无向；不表示已通信、监督、依赖或运行顺序。
- 共用现有 HTTP 路由、浏览器模型与 SVG；无新运行依赖、构建前端、外部 CDN、模型调用或专用 Demo 应用。
- 继续默认绑定 127.0.0.1，可显式 LAN 开放。此服务无鉴权，LAN 仅用于可信局域网；不作为 V3 远端网关。

## 开源材料

英文 README 首屏说明当前产品、截图、三步 Demo 启动和中文入口；中文 README 对齐。说明 AO 真实接入前提、数据边界、Linux/macOS 验证状态，保留未来 DAG 与远端 A2A 为路线图。新增 MIT LICENSE（2026 JarvanAI）、贡献说明、问题模板、变更记录。版本为 `0.2.0a1` 开源预览候选。

新主截图使用上述合成 Demo 的真实浏览器渲染，来源说明写入 assets 文档。旧百节点截图继续作为压力场景材料；不能把旧截图或设计稿标成新截图。Agent Edge 离线时如实记录截图/浏览器验收待完成。

## 验收

1. 自动测试验证 CLI 互斥、无模式报错、Demo 不读取配置或调用 AO、静态 API 合成标记、完整身份唯一及同 Task 关联成立。
2. 现有 Python、Node 模型与打包验收全部通过；wheel 在临时虚拟环境、仓库外可以启动 Demo，并包含快照与五个静态资源。
3. 真实浏览器验证 Demo 提示、首次图视图、筛选/点选/切换列表/刷新稳定、移动布局、控制台错误与截图；原 V1.1 浏览器回归仍独立保留。
4. GitHub Actions 对 Linux/macOS、Python 3.10/3.13 运行 Python、Node、wheel 检查。CI 尚未运行不声称已通过；macOS CI 不等于真实 AO 集成验收。
5. 本次完成审查、选择性 commit/push 与发布说明草案；不改变仓库可见性、不发布 GitHub Release、不上传 PyPI。公开/正式发布留作用户的最终决定。
