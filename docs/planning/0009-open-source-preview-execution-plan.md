# V1.2 开源预览执行计划

设计契约：[agent-demo-preview-v1.2.md](../contracts/agent-demo-preview-v1.2.md)。用户已确认 MIT / JarvanAI / 英文首页 / Linux + 尽力支持 Mac。

采用既有 stdlib Python 服务、原生 JS/SVG、unittest、Node test 与隔离 wheel 检查。保留仓库已有未提交研究文档，不纳入本次提交。

## 任务与分工

- [x] grok / Grok 4.7 High 与主 Agent：读契约与调用链，先增加有效失败测试，再实现互斥 CLI、包内快照、Demo 服务分支与提示、首屏图视图、隔离 wheel Demo 检查。限 `opena2a/`、`tests/`、`pyproject.toml`。
- [x] agy / Gemini 3.8 Flash High：MIT、英文/中文 README、CONTRIBUTING、CHANGELOG、问题模板、候选发布说明。限文档与 `.github/ISSUE_TEMPLATE/`，不改代码、CI 或当前研究文档。
- [x] 主 Agent：CI Linux/macOS/Python 矩阵；检查调用者、包内容、文档命令与许可证署名；用全新 grok 会话进行规范与质量审查，修复实际问题。
- [ ] 主 Agent：运行 Python/Node/wheel 验收；Agent Edge 恢复后运行浏览器验收并采集真实 Demo 截图。截图阻塞不能伪造通过。
- [ ] 主 Agent：填写交付证据；选择性 commit/push；审查远端 CI。候选版完成后报告仅剩公开/发布决定。

## 发布门槛

CLI 可复制运行；合成数据提示明确；不接触个人 AO；图/列表语义一致；现有真实模式回归不变；包不漏资源；文档不夸大 Agent OS/DAG/在线能力；Mac 验证范围真实。截图、浏览器、CI 的未验收项明确保留，不能把计划勾选为完成。

## 2026-10-05 执行记录

Grok 实现会话在 900 秒上限结束，已产出新增 Python/Node 测试及 wheel 检查；主 Agent 观察新增行为的失败后完成生产实现。40 项 Python、17 项 Node 与隔离 wheel 检查已通过。Node 测试对 VM 返回对象使用既有 JSON 归一化惯例，修复跨 realm 原型造成的断言失败；未修改产品来迎合测试。

agy 文档审查及新 grok 独立代码审查完成；已修复审查发现的首次读取前视图选择问题，并补充先失败后通过的回归断言。CI SHA 通过 GitHub 官方 Actions 仓库 refs 核对。Agent Edge 离线，Demo 浏览器验收及截图待执行，macOS 真实 AO 集成没有验收环境。

候选源码与文档已选择性提交并推送默认 master 与功能分支。首轮 CI 发现 Mac 数值 IP 绑定受不必要主机名反查影响，新增失败回归后完成最小 stdlib 修复，grok 独立审查认可；复验 CI 4/4 通过，具体证据见验证文档。浏览器验收/截图仍因 Agent Edge 离线待完成，不能勾选整个含截图的交付任务。
