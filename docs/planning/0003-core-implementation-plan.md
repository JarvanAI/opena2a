# M0 核心本地实现计划

> **2026-09-30 状态：技术储备，当前不执行。** 用户将首版范围改为本机注册 Agent 分类 WebUI，第二版展示任务运行 DAG。当前依据是 [Agent OS 产品范围](0004-agent-os-product-scope.md)；本文件不是产品 V1 的前置实现计划。

> **供执行任务的 Agent 阅读：** 按依赖顺序实施勾选项；可用时使用 `superpowers:subagent-driven-development`，否则使用 `superpowers:executing-plans`。每个任务都以针对性测试和复审收尾；不能仅凭一条正常路径的演示就判定 M0 完成。

**目标：** 交付一个可安装、仅依赖 Python 标准库的 CLI/Skill。它能在离线状态下为预先注册的本地身份保存消息，并让后来运行的接收方领取、处理和确认消息，留下持久的终态回执。

**架构：** 每条消息有且只有一份文件式消息记录作为权威数据；按阶段划分的目录是可修复的投影。每个邮箱的短时操作系统锁负责串行化记录状态转换。身份实例引用用于隔离旧会话；Blob 是不可变的内容寻址文件。核心不会启动 Agent、执行消息载荷或判断业务是否接受。

**技术栈：** Python 3.10+ 标准库、Linux 本地文件系统；必需检查使用 `unittest`，Hypothesis 可作为仅用于开发的依赖。协议版本 `1.0`，能力配置 `m0-local/1`。

---

M0 遵循[里程碑](../milestones/M0-core-local.md)、[开发对齐文档](0001-development-alignment.md)及 RFC 0001 第 5–9 节。本文是实施计划，不表示这些文件或命令已经存在。仓库目前只有设计文档。V1 选定的基线是先离线投递，再由目标运行后显式领取；由宿主唤醒或启动目标属于可选能力。RR 不在本仓库的实现和验收范围内。

## 计划中的文件职责

模块应保持精简，并与各自维护的不变量对应。下列路径是拟创建的路径，不代表已有目录结构：

| 路径 | 单一职责 |
|---|---|
| `pyproject.toml`, `src/opena2a/__main__.py`, `src/opena2a/cli.py` | 打包、入口及 CLI 的 JSON/退出码映射；不包含独立的存储逻辑 |
| `src/opena2a/codec.py`, `tests/vectors/`, `tests/test_codec.py` | 严格 JSON、数据结构/能力配置校验、规范化摘要及黄金向量 |
| `src/opena2a/identity.py`, `tests/test_identity.py` | Root/Card 注册、不可变实例引用、初始化/恢复会话及隔离旧实例 |
| `src/opena2a/blob.py`, `tests/test_blob.py` | 显式导入文件及经校验的内容寻址读取 |
| `src/opena2a/store.py`, `src/opena2a/locking.py`, `tests/test_store.py` | 原子提交记录、永久邮箱锁文件、投影修复及冲突隔离 |
| `src/opena2a/mailbox.py`, `tests/test_mailbox.py` | 基于 `store` 的发送、轮询/领取、续租、确认、重试、TTL 及状态转换 |
| `src/opena2a/receipts.py`, `tests/test_receipts.py` | 源记录中的回执事件及可恢复的发送操作；不引入第二份权威数据 |
| `tests/test_process.py`, `tests/test_faults.py` | 真实多进程竞争及指定的 I/O 故障窗口 |
| `skills/open-a2a/SKILL.md`, `docs/cli.md`, `docs/verification/M0-core-local.md` | 用户流程、命令及记录在案的验收证据 |

M0 不引入通用传输框架、守护进程、垃圾回收、网络后端或编排模型。若 CLI 和核心都需要，可在 `src/opena2a/errors.py` 中放置一层简单的共用错误类型。仅当 `mailbox.py` 的状态转换变得难以审查时，才进一步拆分它。

## 阶段 1：明确契约并构建编解码器

### 任务 1 — 编码前固定可调用契约

**文件：** 更新 `docs/rfcs/0001-opena2a.md` 第 5、7–9 节；实施时添加 `tests/vectors/contract.json` 或等效测试样例。RFC 是权威依据；不能为了迎合代码而悄悄改变线路语义。

- [ ] 明确 `init`、`resume`、`list`/静态 Card 查询、`send_message`、`poll_inbox`、`ack_message`、`renew_message`、`status`、`recover`、`flush_receipts`、`blob put/get` 和 `doctor` 的确切 JSON 输入/输出及退出码；包含成功、重复、冲突、过期和 `commit_unknown` 示例。M0 支持 `receipt_policy` 的 `none`/`terminal`，并明确拒绝其他策略、模式/能力配置及平台能力。
- [ ] 区分预注册与启动会话：未激活的 Card 具有 `instance_id: null`、`generation: 0`，且没有领取凭据。定义不可变实例引用文件的格式、仅所有者可访问的权限，以及 Card 和引用无法同时提交时 `init/resume` 的失败恢复方式。不能暗示两个文件之间具有原子性，也不能覆盖旧引用。
- [ ] 将私有领取文件的格式定为 `{message_id,consumer_instance_id,generation,claim_token}`。轻量客户端将选定的 RFC 第 9 节轮询结果元素与此次轮询所用不可变实例引用中的 `consumer_instance_id` 合并，绝不从随后重新读取的 Card 中取值。明确每条消息各有一份原子保存、仅所有者可访问的文件，限定字段白名单，并规定保存失败时客户端应如何报告。`ack/renew` 必须保留实例隔离校验。
- [ ] 定义 `blob put`：仅接受显式指定的普通文件；拒绝符号链接；读取时执行字节数、哈希及大小配额限制；`name` 默认取仅用于展示的文件名，`media_type` 默认取 `application/octet-stream`；相同内容必须得到相同的哈希、大小和 Blob，展示元数据可以不同；定义 I/O/配额失败及经校验的读取行为。
- [ ] 添加有效和无效的测试样例，再对照 RFC 状态机审查契约。门槛：这三类接口只要有一类仍有歧义，就不得开始实施任务。

### 任务 2 — 严格编解码器与包骨架

**文件：** 创建 `pyproject.toml`、`src/opena2a/{__init__,__main__,codec}.py`、`tests/test_codec.py`、`tests/vectors/*`。

- [ ] 先编写会失败的测试，覆盖 RFC 黄金哈希、重复 JSON 键、无效 Unicode、浮点数/非有限数字、超大/过深 JSON、未知字段、错误版本/模式/能力配置、错误摘要，以及 TTL 和身份/作用域约束。包含一个完整有效的信封及其变异用例。
- [ ] 运行 `python -m unittest tests.test_codec -v`，预期因编解码器尚不存在而失败。随后只用标准库实现严格解析、规范化字节、SHA-256 和校验；再次运行同一命令并使其通过。
- [ ] 将规范化逻辑与信封构造分开；重试时字节及不可变字段必须保持不变。存储工作开始前，由主 Agent 审查线路字节及错误判定顺序。

## 阶段 2：身份、Blob 与持久记录

本阶段内部的依赖顺序：先实施任务 5 的锁和原子存储基础，再实施任务 3 与任务 4。身份注册/恢复会话必须复用这些基础，不能另写一套锁和写入实现。

### 任务 3 — 身份生命周期与不可变引用

**文件：** 创建 `src/opena2a/identity.py`、`tests/test_identity.py`。

- [ ] 测试未激活状态下的注册、激活后的初始化、恢复会话时 `generation` 递增、旧引用隔离、引用创建失败、Card 提交失败及恢复，以及拒绝替换已有引用。使用临时 Root，并断言未激活的 Card 不会获发凭据。
- [ ] 先运行 `python -m unittest tests.test_identity -v` 并确认失败，再实施任务 1 的契约，随后使测试通过。每次改变邮箱状态的调用，都必须在持有邮箱锁期间校验调用方未改变的引用与当前 Card 一致。

### 任务 4 — Blob 导入与经校验的读取

**文件：** 创建 `src/opena2a/blob.py`、`tests/test_blob.py`。

- [ ] 测试内容相同及幂等性、拒绝符号链接和非普通文件、大小/配额溢出、源文件发生变化或截断、读取时哈希不符，以及展示名中的路径穿越。验证消息只携带 Artifact 哈希引用。
- [ ] 先运行 `python -m unittest tests.test_blob -v` 并确认失败，再实现有界流式读取、写入同一文件系统的临时文件、哈希/大小校验、`fsync` 和不可变发布，随后使测试通过。绝不能根据 Artifact 的 `name` 推断信任关系或文件系统访问权限。

### 任务 5 — 唯一权威记录与恢复基础

**文件：** 创建 `src/opena2a/{locking,store}.py`、`tests/test_store.py`、`tests/test_faults.py`。

- [ ] 测试跨进程锁互斥、待处理记录的发布、按相同 ID 查找、先写记录中的阶段再更新目录投影、迁移恢复、损坏记录隔离、重复版本冲突，以及提交边界上的 `commit_unknown`。
- [ ] 先运行针对性测试并确认失败，再实现永久锁文件、同一文件系统上的临时文件/替换/`fsync`，以及持锁时的投影修复，随后使测试通过。在写临时文件、同步文件、替换、同步目录和移动时注入故障；区分可确定失败与提交结果未知。绝不能按修改时间挑选胜者。
- [ ] 开始领取消息前，由主 Agent 审查崩溃边界和单记录权威性。最初经过测试的持久性保证仅针对 Linux 上的 `process-crash`；准确记录断电情况下的限制。

## 阶段 3：邮箱状态机与回执

### 任务 6 — 发送与状态查询

**文件：** 创建 `src/opena2a/mailbox.py`、`tests/test_mailbox.py`；扩展 `tests/test_process.py`。

- [ ] 测试目标已注册但离线、目标未知、完全重复、同 ID 但正文或发送方变化造成冲突、过期、无效 Blob、作用域错误、配额，以及 20 个进程并发发送相同 ID。断言只有一份有效记录，且原始 TTL/摘要保持稳定。
- [ ] 先运行针对性测试并确认失败，再使用任务 2–5 的成果实现校验及加锁的发送/状态查询，随后使测试通过。`stored` 只表示邮箱已持久接收消息。`status` 不得泄露其他调用方的领取令牌。

### 任务 7 — 领取、租约、重试与终态 ACK

**文件：** 扩展 `src/opena2a/mailbox.py`、`tests/test_mailbox.py`、`tests/test_process.py`。

- [ ] 测试并发轮询时仅有一次有效领取、`max_in_flight`、领取提交后响应丢失、租约过期/重新领取、拒绝旧令牌、旧实例轮询/续租/确认时被隔离、精确重复 ACK、冲突 ACK、重试退避、TTL、五次尝试及死信。注入时钟，使测试具有确定性；另行检查真实多进程锁。
- [ ] 先运行针对性测试并确认失败，再将每次状态转换实现为一次记录替换，随后更新可修复的投影，并使测试通过。处理消息期间不要持锁；ACK 必须保留 `processed` 与应用层 `accepted` 的区别。
- [ ] 由主 Agent 审查 `generation`、令牌、TTL 的判定顺序及重试状态机。保留 `claim A → expiry → claim B → ACK A` 的回归测试。

### 任务 8 — 终态回执发件箱与恢复

**文件：** 创建 `src/opena2a/receipts.py`、`tests/test_receipts.py`；扩展 `tests/test_faults.py`。

- [ ] 测试终态提交先于发送、目标提交先于源记录标记为已发布、恢复未物化事件的生成、当前所有者重放历史精确信封、拒绝任意旧实例 JSON、过期记为 `delivery_unknown`、重复/迟到回执，以及 `receipt_policy=none` 时不产生回执循环。
- [ ] 先运行针对性测试并确认失败，再在消息记录中创建事件，并实现不嵌套持锁的发送序列（源记录快照、释放锁、向目标发送、标记源记录），随后使测试通过。回执 ID、摘要和时间在重试间必须保持固定；绝不能同时持有源和目标的锁。
- [ ] CLI 集成前，由主 Agent 审查发件箱在崩溃窗口中的行为及授权。

## 阶段 4：可用的 CLI、Skill 与 M0 证据

### 任务 9 — CLI 与操作者流程

**文件：** 完成 `src/opena2a/{cli,__main__}.py`；创建 `docs/cli.md`、`skills/open-a2a/SKILL.md`；添加 `tests/test_cli.py`。

- [ ] 通过子进程调用测试 JSON 标准输出/错误体及 RFC 退出码。覆盖发送前的 `--save-envelope`、从同一文件重试、原子保存私有领取文件、`init/resume/list` 与静态 Card 查询、状态查询/恢复/发送回执、Blob 导入/读取及 `doctor`。保存领取文件失败时必须明确报告，不能暗示模型已经读到消息。
- [ ] 先运行 `python -m unittest tests.test_cli -v` 并确认失败，再实现不经过 Shell 插值的命令行参数映射，随后使测试通过。文档需说明会话开始或安全空闲时的显式轮询、作用域/操作授权及业务幂等性。

### 任务 10 — 验收与发布声明

**文件：** 创建 `docs/verification/M0-core-local.md`；仅在可安装行为已实现后调整 `README.md`。

- [ ] 运行 `python -m unittest discover -s tests -v`，并运行单独的多进程及故障注入命令，将其记录在报告中。记录命令、操作系统/文件系统/Python、实际结果及其证明的 M0 验收条件。可选的 Hypothesis 状态机检查仅用于测试，不能代替多进程/故障测试。
- [ ] 运行确定性的双程序流程：离线 → 轮询 → 处理固定文本/JSON Blob → ACK → 回执。然后让两个真实、不同品牌的 Agent 会话通过同一 CLI 跑通该流程。准确记录每个会话完成了哪一步；没有这项证据时，只能称为程序协议自测，不能称为跨品牌互操作。
- [ ] 验证核心无需 Orca、RR、科学计算库或模型 SDK 即可安装运行。由主 Agent 审查最终差异、失败证据及 M0 声明；不能根据 Linux 的结果宣称符合 macOS/Windows 要求，也不能宣称支持可选的唤醒/启动能力。

任务 1、状态机/崩溃边界及最终验收由主 Agent 决策。范围明确的测试样例创建、编解码器/模式检查、CLI 参数映射、文档及机械性测试，可以在明确文件归属、契约、命令和预期结果后交给 `gpt-6-sol`。主 Agent 审查每份委派产生的差异和证据；两个 Agent 不得同时编辑同一状态机。若执行会话获准提交，则每个通过测试的任务可单独提交；本计划任务本身不修改产品代码，也不提交。
