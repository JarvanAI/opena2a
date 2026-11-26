# README 截图材料

`agent-graph-desktop.png` 和 `agent-graph-mobile.png` 为 2026-10-02 在 Windows Agent Edge 153 中运行 `tests/check_graph_browser.py` 保存的真实页面截图，分别为 1440×1000、390×1000 视口。

截图使用由 `tests/fixtures/graph_snapshot.json` 派生的 100 Agent 合成测试数据，全部位于 `/fixture/100`，共享一个完整 Task。选择一个节点后显示 99 条一跳显式关联线；默认无聚焦时零线。数据未写入真实 AO Registry 或 bindings。

图片仅复制原 PNG，不做图像重绘或修改。截图包含测试中主动缩放后的视口，不能作为默认初始缩放或通用性能指标。已验证的功能和平台边界见 [V1.2 验证范围](../spec/v1.2-open-source-preview-verification.md) 与 [Release Notes](../release-notes.md)（历史 V1.1 验证原稿已归档至本机 `.docs/tasks/archive/`）。

当前 Windows 浏览器桥接离线，因此 2026-10-04 的 README 整理复用了此前的验收截图，没有声称重新采集。
