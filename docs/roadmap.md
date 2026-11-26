# OpenA2A Roadmap

记录当前规划中、尚未交付的能力方向。功能上线并验收后，对应条目迁入 [release-notes.md](release-notes.md)。

## 近期规划

- **自适应路由 Phase 2（`JAR-56`）**：在 Phase 1 影子遥测与真实派发结果积累满观察周期（≥2 周）后，引入基于历史成功/失败、TTFT 与缓存命中率的自适应打分与阈值调整。
- **本机 `dsh` 接入团队聚合网关并纳入路由策略（`JAR-61`）**：将团队 `new-api` 签发的合规子 Key 接入 `dsh` 多模型切换，并把该低成本/可反代渠道纳入 `opena2a recommend` 路由规则。
- **团队订阅额度最小化协作层与主仓抽象接口（`JAR-60`）**：先通过独立 Fork（`opena2a-team`）验证脱敏只读团队额度看板、飞书播报与异步协作；跑通后评估将通用扩展协议（`QuotaSnapshotExporter`、`ReservationStore`、`ApprovalGate`、`RemoteExecutionAdapter`）回并主仓。
- **多 CLI 非交互式调度演进（`JAR-44`）**：围绕已核实的本地 CLI headless 参数演进受控执行适配与回归验收。

## 长期技术储备

- **跨主机安全通信与文件邮箱（V3）**：参考 [decisions/0001-opena2a.md](decisions/0001-opena2a.md) 中的规范化信封、签名与回执状态机，按真实多机需求按需激活。
- **Task DAG 有向依赖视图**：在现有同 Task 无向关联关系图之上，按真实多 Agent 编排需求演进有向依赖展示。
