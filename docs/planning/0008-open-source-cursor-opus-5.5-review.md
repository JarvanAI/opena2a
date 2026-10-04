# Cursor / Opus 5.5 开源建议

日期：2026-10-04。由本机 Cursor CLI 使用 `claude-opus-5-5-high`（Claude Opus 5.5 High）在只读 plan 模式生成；调用返回 success，耗时约 246 秒。下面为其评审正文，已去掉运行前导日志、整理代码引用，并补充三条官方来源。

评审读取的是本轮整理前的快照。其“没有截图／.gitignore、启动依赖作者私有路径”等描述不是最新 README 状态：提交 `6f9a57c` 已加入桌面／窄屏真实浏览器截图、配置模板、通用接入步骤和 `.gitignore`，移除了未跟踪文档的 README 链接，且已推送 `feat/agent-os-v1`。本轮未修改仓库可见性、默认分支或添加许可证。

本报告是建议，不是实现承诺。尤其 `--demo`、demo 横幅、英文 README、CI 和建议中的新截图数据集当前未实现；下方“30 秒试用”代码块是未来 README 的草案，不能当作现有命令执行。工作量与转化效果均需实测，维护者核对时删除了未有数据支持的成功率措辞。

当前 README 为满足本轮“关系图截图作为重要材料”的要求，先使用已有 100 Agent 验收截图。Cursor 尚未读取这些图片的像素；它建议未来换成 12–16 个可读节点和 2–3 条线的主图，作为下一批可改进项。Agent Edge 桥接离线，本轮没有重新采集截图。

---

# OpenA2A 开源产品与开发者体验评审报告

审阅范围：我只读了你指定的文件，另外读了 `docs/planning/0004-agent-os-product-scope.md`、`tests/fixtures/fake_ao.py` 和 `tests/check_graph_browser.py` 的片段，没有修改任何文件。我用只读工具确认了几处缺项：`docs/assets/`、`LICENSE*`、`CONTRIBUTING*`、`.github/`、`CHANGELOG*` 和 `.gitignore` 都不存在。两条只读 shell 命令（看 git log 和统计 fixture）被环境拒绝，所以**git 历史里有没有敏感信息，我没有核查**。两张截图还没生成，截图部分是根据已验收的功能评估的。

---

## 1. 首屏定位与最影响转化的阻碍

**总体判断：** 产品本身做得扎实、诚实：只读、无依赖、真实状态区分得很细，验收也严格。但现在的首屏是为作者本人写的，不是为陌生访客写的。陌生人从打开 README 到看到界面，几乎每一步都会卡住。

按影响程度排序：

1. **无法试用（最大阻碍）。** 唯一的启动方式要求 `--config`，而且必须有 AO CLI：

```python
    parser = argparse.ArgumentParser(description='Serve the local Agent directory')
    parser.add_argument('--config', required=True, help='explicit configuration JSON file')
```

   README 的快速开始用的是作者本机的私有路径：

```bash
python3 -m opena2a --config .worktree/agent-os-v1/config.json
```

   仓库里没有任何地方说明 AO 是什么、在哪里安装、是否公开可得。**这一点我无法核实**：如果 AO 不是公开可装的工具，那么外部用户的真实使用路径实际上为零，免 AO 的 demo 就是唯一入口。

2. **口号和实际产品之间落差太大。** H1 下面是“一句话让电脑变成 Agent OS”，接着列出“产品 V2：任务运行 DAG WebUI”（README 第 3–8 行），但 V2 还没实现。名字里的 “A2A” 也会让人以为这是 Agent 间通信协议的实现，而当前 README 第 24–33 行恰好链接了一串“当前不执行”的通信 RFC 和里程碑。访客会先期待一个 Agent OS 或 A2A 框架，看到的却是只读名册，信任会受损。

3. **没有截图、没有 30 秒价值证明。** 首屏是 10 多个内部规划和验证文档链接（README 第 10、22、24 行），没有一张图说明“能看到什么”。

4. **公开前必须清理的本机和私人痕迹。**
   - `docs/usage.md` 第 22–38 行包含 `/home/shenzhou/...`、局域网 IP `192.168.31.251`、`remote-browser --session ...` 以及 Agent Edge 的端口转发说明。
   - `docs/research/0002-component-reuse-survey.md` 有大量 `/home/shenzhou/Codes/...` 的本地源码链接，在 GitHub 上全部会失效。
   - `docs/verification/V1.1-agent-graph-results.md` 第 50 行记录了内部模型和工具链。
   - 未跟踪目录 `docs/coordination/` 和 `docs/research/0003-biotech-interview-demo.md`，从文件名看属于内部资料（内容没读，需要你判断）。

5. **英文访客只能看到中文。** README 和 UI 全部是中文（`index.html` 写的是 `lang="zh-CN"`，文案硬编码），没有英文入口。

6. **开源基础设施缺失（实际确认的缺项）。** 没有 LICENSE（授权范围尚未声明，应在公开前明确选择；[GitHub 官方说明](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository) 区分开源许可与平台内查看／fork 权利）、没有 CONTRIBUTING、没有 CI、没有 Release。`pyproject.toml` 也缺 `readme`、`license`、`urls` 和 `classifiers`，将来发布包时会缺少说明与项目链接。默认分支 `master` 只有早期设计，访客点进仓库看不到功能代码（这是评审时的快照，后续分支状态以 GitHub 为准）。

7. **平台声明需要收紧。** `pyproject.toml` 声明 `requires-python = ">=3.10"`，但验证记录只覆盖了 Python 3.13.11。另外，`directory.py` 第 87–89 行用 `selectors` 监听子进程管道；**按代码推断（未运行验证）**，Windows 的 `select` 只支持 socket，所以服务端在 Windows 上读取 AO 很可能失败，可能进入读取失败路径（具体错误码和实际行为需要 Windows 实测）。已验收的 “Windows Edge” 只是浏览器端，服务端在 Linux 上运行。免 AO 的 demo 不走子进程，反而可以绕开这个问题。Python 官方明确区分 Windows socket 与 pipe 支持，参见 [selectors 文档](https://docs.python.org/3/library/selectors.html)；本项目 Windows 服务端行为仍未实际验证。

---

## 2. P0 / P1 / P2 建议表

工作量估算：S 约半天以内，M 约 0.5–1.5 天，L 超过 2 天。“现状”一列区分仓库里已有的东西和本报告的建议。

| 级别 | 建议项 | 用户痛点 | 最小改动 | 价值 | 工作量 | 明确验收 | 现状 |
|---|---|---|---|---|---|---|---|
| P0 | `opena2a --demo` 免 AO 试用 | 没有 AO 就完全无法看到产品 | `--demo` 与 `--config` 互斥；读取打包的合成快照，直接作为 `/api/directory` 的响应，不启动子进程、不读用户文件；默认只监听回环地址 | 降低无 AO 用户的首次试用门槛；成功率需实测 | M | 在干净的虚拟环境、无 AO 的情况下，`pip install .` 后运行 `opena2a --demo` 能打开页面；测试断言 demo 模式下 `subprocess.Popen` 从未被调用；`check_package.py` 覆盖 demo 数据进入 wheel | 已有：`tests/fixtures/fake_ao.py`、`graph_snapshot.json` 和快照合同。建议：`--demo` 本身，**当前未实现** |
| P0 | 专门为 demo 设计合成数据集 | 现有 fixture 的名字是 `worker`、`auth-1`、`FixtureBrand`，适合测边界，不适合展示；100 节点样例是 `agent-0…99` 的长串 | 新建一份 12–16 个 Agent 的合成快照：3 个 Project、4 个 Run、若干 Task 由 2–3 个 Agent 共享，再加 1 个主机未知、1 个陈旧来源；名字可读（如 `planner`、`api-coder`、`reviewer`）；品牌用通用示例名 | 截图和首次体验能一眼看懂分组、聚焦一跳线和陈旧状态 | S | 在 Project 模式聚焦一个节点后出现 ≥2 条同 Task 线；每个合同状态（ok、stale、unknown）至少出现一次；数据集文件头注明“合成示例” | 建议 |
| P0 | Demo 状态在 UI 内可见 | 截图被转发后会脱离说明文字，容易被误认成真实数据或通信图 | 快照增加可选字段 `demo: true`（需要同步更新 V1 合同的说明）；页面顶部显示固定横幅：“合成示例数据 · 非真实 Agent · 连线是同 Task 显式关联，不是通信” | 截图自带真实度边界，传播时不失真 | S | demo 模式下横幅始终显示，真实模式下不显示；截图里能读到横幅 | 已有：图例已经写明“不证明通信”（`index.html` 第 84 行）。建议：横幅 |
| P0 | 公开前清理隐私和内部资料 | 私人路径、局域网 IP、内部会话名公开后会泄露，也让访客困惑 | 从 `usage.md` 移除本机段落（可放到不公开的本地笔记）；内部研究、协调、面试相关文档移出公开树或改为不跟踪；**git 历史怎么处理（保留历史，还是从干净分支发布）由你决定** | 安全和专业感 | S–M | 对公开分支全文 grep `/home/`、`192.168.`、`.worktree`、`remote-browser`，结果为零；历史处理方式有书面决定 | 建议；历史未核查 |
| P0 | 重写 README 首屏 | 访客看不懂它是什么、能不能用 | 按第 3 节的结构：一句准确的描述、demo 截图、`--demo` 三行快速开始、“它不是什么”；路线图和历史 RFC 下移 | 降低跳出率 | S | 首屏不出现 `.worktree`，不把 V2 写成已有能力；新用户 5 分钟内能在不读其他文档的情况下跑起 demo（找人实测） | 已有：真实度边界的文字素材很充分。建议：重排 |
| P0 | LICENSE | 没有许可证，别人在法律上不能复用代码，也很难贡献 | **由你选择许可证**（常见选项有 MIT、Apache-2.0 等，各自的专利条款和兼容性不同）；`pyproject` 同步填写 | 开源的前提 | S | 根目录有 LICENSE，`pyproject` 的 license 字段与之一致 | 实际缺失 |
| P1 | 英文入口 | 英文访客一看到中文就离开 | 写 `README.en.md`（或英文为主、中文为辅），两种语言互相链接；截图暂时保留中文 UI，并在说明中注明 | 扩大可触达人群 | S | 两份 README 首屏信息一致，都有 demo 命令和边界说明 | 建议 |
| P1 | 最小 CI | 外部看不到“15 + 31”测试，无法建立信任 | GitHub Actions：Ubuntu 上跑 Python 3.10 和 3.13 的 `unittest`，加 `node --test tests/test_graph_model.cjs` 和 `check_package.py`；浏览器检查依赖 Agent Edge，先不放进 CI | 让 `>=3.10` 的声明有证据，PR 有门禁 | S–M | 主分支 CI 通过；README 徽章只反映 CI 的真实结果 | 已有：测试本身。缺失：CI |
| P1 | CONTRIBUTING、Issue 模板、SECURITY | 想帮忙的人不知道从哪里下手 | CONTRIBUTING 写清楚哪些测试可以离线运行、哪些依赖特定浏览器环境、代码风格（标准库、无构建、无 CDN）；Issue 模板分为“Demo 跑不起来”和“数据接入”；SECURITY 写明局域网模式无鉴权 | 把访客转化为贡献者 | S | 外部人按 CONTRIBUTING 能跑通可移植的测试 | 缺失 |
| P1 | `pyproject` 元数据与 Release | 没有 tag 和 release notes，没有版本可以引用 | 补齐 `readme`、`license`、`urls`、`classifiers`；写 CHANGELOG 说明“包 0.1.0 = 产品 V1.1”的对应关系；版本号由你决定 | 可引用、可安装 | S | GitHub Release 附带 wheel 和真实度边界说明 | 已有：离线 wheel 检查。缺失：tag 和 release |
| P1 | 收紧平台声明，修复或标注 Windows 服务端 | 承诺超出验证范围 | README 写“已验证：Linux 服务端 + Python 3.13；Windows 服务端未验证”；判断 Windows 管道读取是先修还是先标注为已知问题 | 降低“装了不能用”的差评 | S（标注）/ M（修复） | 已知限制写进 README；如果选择修复，要在 Windows 上实测通过 | 问题来自代码推断，未验证 |
| P2 | 通用快照输入 `--snapshot FILE` | 没有 AO 的用户想看自己的数据 | 复用 demo 的同一机制，读取一个符合 `/api/directory` v1 形状的静态 JSON 文件；**只有你希望服务非 AO 用户时才做** | 打开第三方接入的入口，但不新增适配器架构 | S–M | 用合同样例文件能启动；格式非法时报 `config_invalid` 一类的固定错误 | 建议 |
| P2 | UI 英文切换 | 英文用户能看 README 但看不懂界面 | 简单字典加 `?lang=en`，不引入 i18n 框架 | 补全英文体验 | M–L | 两种语言下浏览器检查都通过 | 建议 |
| P2 | 10 秒 GIF 或短视频 | 静态图看不出交互 | 用 demo 录一段：搜索 → 聚焦 → 详情 → 切换分组 | 社交传播素材 | S | 文件小于 5MB，GitHub 页面内能直接播放 | 建议 |

---

## 3. 建议的 README 结构与中文首屏示例

**结构：**

1. 一句准确的定位，加副标题。
2. 主截图（demo，桌面端），图注写明“合成示例数据；连线是同 Task 显式关联，不是通信”。
3. 30 秒试用：安装后运行 `--demo`。
4. 它能做什么 / 它不是什么（两栏短列表）。
5. 接入真实数据：需要 AO，配置样例，链接到 `docs/usage.md`。
6. 已验证的环境和已知限制。
7. 路线图（V2 DAG、事件接入），标注“计划，未实现”。
8. 参与贡献、许可证、英文链接。
9. 设计与研究文档：折叠或放到 `docs/` 索引页，标注“研究储备”。

**截图策略：**

- **主图：** 桌面端 1440 宽，demo 数据，Project 分组模式，12–16 个节点，一个节点被选中，2–3 条同 Task 线，右侧详情栏能读到“显式关联，不证明已经执行或发生通信”，顶部 demo 横幅可见。
- **次图：** 列表视图，组合筛选生效，计数卡显示“本机已注册 / 主机未知 / 筛选匹配”。
- **移动端图：** 390 宽，详情位于画布下方，用来证明窄屏可用。
- **不要用于 README 主图：** `graph-100-*.png` 那种 `agent-0…99` 的长串，以及全图适配后文字不可读的视图（验证记录第 44 行已经记录过缩放到 0.0525 的问题）。100 节点图只作为规模验收证据，放在 verification 文档里。
- `docs/assets/agent-graph-desktop.png` 和 `agent-graph-mobile.png` 目前**不存在**，以上是按已验收功能给出的建议。

**中文首屏示例：**

```markdown
# OpenA2A

**本机 AI Agent 名册与关系图 —— 只读、零依赖、不消耗模型 token。**

看清你电脑上已注册的 Agent 分布在哪些项目、哪次运行、哪个工作目录，
以及谁和谁被分配到了同一个 Task。

![OpenA2A 关系图：合成示例数据](docs/assets/agent-graph-desktop.png)
<sub>截图使用内置合成示例数据。连线表示"同一 Task 的显式分配"，不代表 Agent 之间发生了通信。</sub>

## 30 秒试用（无需任何 Agent 环境）

    git clone <repo-url> && cd opena2a
    python3 -m pip install .
    opena2a --demo

浏览器打开 http://127.0.0.1:8765 。只需 Python 3.10+，无前端构建、无 npm/CDN、无数据库。

## 它能做什么
- 按登记目录 / Project / Run 分组；搜索与组合筛选；列表与关系图切换
- 选中 Agent 查看同 Task 的一跳关联、完整注册身份、来源与陈旧状态
- 键盘可操作、窄屏可用；每 5 秒刷新并保留你的视口

## 它不是什么（当前）
- 不是完整的 Agent OS，也不是 A2A 消息框架：不发送消息、不调度任务
- 不探测在线状态："已注册"不等于"在线"
- 没有 Task DAG（计划中的 V2，尚未实现）

## 接入真实数据
需要已安装的 AO CLI 和一份显式配置 → 见 [使用说明](docs/usage.md)

已验证：Linux 服务端 + Python 3.13；其他平台见[已知限制](#已知限制)。 · [English](README.en.md)
```

“一句话让电脑变成 Agent OS”建议移到“愿景”或路线图段落，作为方向而不是当前能力的描述。命名方面，保留仓库名 OpenA2A 但加一个准确的副标题，比直接改名风险小。是否改名、是否需要检查同名项目或包名冲突，由你决定；这些我没有核查。

---

## 4. 一周分批开源与发布路径

| 天 | 批次 | 内容 | 此时可以对外说什么 |
|---|---|---|---|
| D1 | 人工决策 | 选定许可证；决定公开范围（哪些 docs 公开）、git 历史处理方式、是否加副标题或改名、默认分支策略 | 不对外 |
| D2 | Demo | `--demo`、合成数据集、demo 横幅、测试、wheel 检查 | 不对外 |
| D3 | 门面 | 用 demo 截图；重写中文 README，写 `README.en.md`；清理 `usage.md` 的本机段落 | 不对外 |
| D4 | 基础设施 | 放入 LICENSE（按 D1 的选择）、CONTRIBUTING、Issue 模板、SECURITY、最小 CI、补齐 `pyproject` 元数据、CHANGELOG | 不对外 |
| D5 | 冷启动实测 | 请 2–3 位没接触过项目的人，在干净环境里按 README 操作，记录卡点；如有条件，在 macOS 或 Windows 上只测 demo | 不对外 |
| D6 | 发布 | 合并到默认分支（或把默认分支切到功能分支），打 tag，写 Release notes（含真实度边界和已验证环境），仓库转为公开 | “本机只读 Agent 名册与关系图的首个预览版” |
| D7 | 软启动 | 在少量相关社区发一篇诚实的介绍（问题、截图、demo 命令、不是什么），邀请反馈 | 同上；不说“Agent OS 已完成”或“支持全平台” |

**真实度边界，全程适用：**

- 测试数量只能写“在 Linux / Python 3.13 / 特定 Edge 环境中通过”。
- 关系线永远称为“同 Task 显式关联”。
- 包版本和产品版本的对应关系写进 CHANGELOG。
- 真实接入只描述成“已在一个 AO 来源上只读核对”，不提具体人数。
- **许可证必须由你选择**，本报告不替你决定。许可证作用与 GitHub 平台内查看／fork 权利应分别理解，参见 [GitHub 官方许可说明](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)。

---

## 5. 不应优先做的事，以及如何衡量转化

**现在不要做：**

- V2 DAG、A2A 消息、在线探测、通信箭头：缺少真实数据合同，做了反而稀释现在的诚实定位。
- 引入 React/Vite、D3/Cytoscape、force layout、Electron、Docker 镜像或数据库：违背“标准库 + 原生”的核心卖点，也会提高贡献门槛。
- 为各种 Agent 框架写通用适配层或插件架构：P2 的 `--snapshot` 足以验证需求。
- 宣称全平台支持、Homebrew 或 Windows 安装器。
- 给局域网模式加登录系统：先在文档里警告“无鉴权”即可。
- 加遥测：和“本机只读、不外发”的信任点冲突。
- 刷星、互赞群、夸大功能或虚构用户数。

**衡量转化（只用现成、不侵入的信号）：**

- **GitHub Insights → Traffic：** 访客数、clone 数和来源页面（官方流量图覆盖最近 14 天，建议每周记录一次）。[GitHub 官方说明](https://docs.github.com/en/repositories/viewing-activity-and-data-for-your-repository/viewing-traffic-to-a-repository)。可以算“访问 → Star”比例，只用来做前后对比。
- **试用成功率：** 冷启动实测中“从读 README 到看到 demo 页面”的耗时和失败点。Issue 模板里加一项“demo 是否一次成功”。
- **贡献转化：** 首次外部 issue 或 PR 的数量、`good first issue` 被认领的数量、首次响应时间。
- **定性信号：** 别人提到了哪种数据源需求，用来判断 P2 的 `--snapshot` 是否值得做。
- 不预测具体星数。上面的指标只用来判断下一批该做什么。

---

## 6. 推荐的下一批任务（只是建议，本轮不实施）

1. **人工决策与公开范围清理：** 选许可证；定 git 历史和默认分支策略；把私人路径、局域网 IP 和内部文档移出公开范围。
2. **实现 `opena2a --demo`：** 打包一份为展示设计的合成数据集，加 UI 内的 demo 横幅，配套测试，并确认进入 wheel。
3. **用 demo 生成截图并重写 README：** 中文首屏按第 3 节；写 `README.en.md`；研究和 RFC 移到文档索引并标注“储备”。
4. **最小开源脚手架：** 放入 LICENSE、CONTRIBUTING、Issue 模板、SECURITY；CI 跑 Python 3.10 和 3.13 的 unittest、Node 模型测试和打包检查；补齐 `pyproject` 元数据和 CHANGELOG。
5. **冷启动实测后发布预览版：** 2–3 人在干净环境中试用；收紧平台声明（标注或修复 Windows 服务端的管道读取问题）；打 tag，在 Release 中写明真实度边界后再公开仓库。
