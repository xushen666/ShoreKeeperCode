# ShoreKeeperCode 改造路线

ShoreKeeperCode 保留 TUI 和本机后台程序，逐步完成记忆体系、RAG、主动任务、多 Agent 编排、多源工具接入、评测安全建设与全仓开源工程化交付。各阶段有独立的使用场景、测试入口和完成条件。阶段范围变化时更新对应的主文档，开发顺序变化时更新本页。 [项目开发约定](../AGENTS.md)

## 阶段安排

| 阶段 | 依赖 | 交付 | 验收示例 |
| --- | --- | --- | --- |
| [S7.5 · 会话恢复与工具权限](./stages/s7.5.md) | S7 会话、终端界面、工具系统 | 已在 `codex/stage-s7.5` 的 `cc03cea` 交付。 | 重启后台后沿用原会话继续对话，空工具名单禁止工具调用。 |
| [S8 · 记忆体系、RAG 与运行时容错重构](./stages/s8.md) | S7.5 会话与权限，S8.6 TUI 工作台 | 三层记忆（短期/会话/长期三类）与四项写入门禁、上下文工程、外部 API 驱动的高级自主 RAG、工具防错防循环守卫及 `[E1]` 统一引用核对（整合 S8.5 事务与权限边界）。 | 敏感或临时信息被门禁拦截；`smart` 模式触发查询改写与重排命中片段；重复调用被拦截；幻觉引用触发自我修正。 |
| [S8.6 · ShoreKeeperCode UI/UX 设计与前端重构](./stages/s8.6.md) | S7.5 会话与权限，S8 记忆与 RAG | 三栏终端工作台、高清像素首页、台账对话流、只读工具折叠与完整预览审批区。 | 启动直接进入可输入工作台，宽窄屏自适应，工具与审批键盘可控。 |
| [S8.5 · 四层记忆架构](./stages/s8.5.md) | S8、S7.5 | 分离 Memory、RAG 和 Dreaming，补齐会话记录、记忆笔记、主题表示和上下文注入四层。 | 查看审核后的主题，回查原始记录，修改来源后重新核对活动主题。 |
| [S9 · 本地主动任务](./stages/s9.md) | S7.5 后台程序及权限，S8 工作区和检索接口 | 设计中的手动后台执行、定时与文件事件触发、持久化 Job、取消、恢复和本地通知。 | 设计场景见阶段文档。 |
| [S10 · 多 Agent 编排](./stages/s10.md) | S7.5 角色与子 Agent，S8 记忆/RAG/`EvidenceRun` 与守卫层，S11 只读检索工具 | 六类角色配置与动态发现、工具黑名单、按角色异构模型路由、只读知识工具注入、并发/派生上限与批量等待、`MultiAgentOrchestrator` 状态机与单/多 Agent 路由。 | 默认单 Agent 优先；只读探查并行批量回收；只读知识子 Agent 无法写入记忆；审查返工达上限终止且无阻断项自动放行。 |
| [S11 · 五大工具领域接入与统一证据包装](./stages/s11.md) | S7.5 工具审批，S8 运行时守卫与统一 `EvidenceLedger`，现有 MCP 模块 | 内置文件检索、只读数据库、沙箱代码执行工具，复用 `McpServerManager` 接入 Web 搜索与 Playwright 浏览器 MCP，统一输出可核查来源。 | 覆盖搜索、数据库、文件、浏览器、代码执行任务；只读 SQL 拦截写语句；审批拒绝后零副作用。 |
| [S12 · 固定评测集、Trace 定位与安全回归](./stages/s12.md) | S8 记忆/RAG/容错，S11 五大工具与现有权限和 Trace | 固定评测集与量化报告、五层故障 Trace 定位、危险工具人工确认清单与安全回归测试。 | 每次回归统计成功率、成本与延迟；Trace 指明故障所属层；三类安全攻击拦截通过。 |
| [S13 · 品牌独立化、生产护栏与多形态交付](./stages/s13.md) | S7.5–S12 全部核心能力 | 全仓品牌独立化与历史前缀清理、自动记忆授权与子 Agent 零重试修复、合法 JSON 日志、双协议模型、严格权限边界、跨平台 Daemon 自动拉起与配置向导、Docker / CI / PR Review 与全中文 README | 全仓历史前缀扫描为 0；`ruff`/`mypy`/单测/集成测试全过；28/28 固定评测集与安全边界全部拦截通过。 |
| [S13.5 · 权限、检索与运行链路修复](./stages/s13.5.md) | S7.5–S13 | 完善授权、检索和会话压缩，接通运行取消、默认三角色协作和终端审批。 | 看一次取消、一次引用回查和一次审批，核对终态及事件。 |
| [S14 · 独立网站](./stages/s14.md) | S13、S8.6 | Astro 官网、工作台实录、专题导航和 GitHub Pages 发布。 | 直接打开快速开始和专题页，核对子路径、资源与 404。 |
| [S15 · 文档维护](./stages/s15.md) | S13.5、S14 | README、用户指南、架构与扩展开发文档，官网共用指南和架构正文。 | 跑一次首次任务，核对源码、相对链接和两种网站构建。 |
| [S15.1 · 首次运行与审查结果修复](./stages/s15.1.md) | S10、S13、S15 | 更新 DeepSeek 示例，统一版本来源，复用仍在启动的守护进程，校验审查结论。 | 比较安装包和 CLI 版本；延迟 MCP 握手，核对 PID；检查无效审查结果的终态。 |
| [Memory Refactor · 长期记忆、Dreaming 与 TUI](./stages/memory-refactor/DESIGN.md) | S7.5、S8/S8.5/S8.6、S13.5 | 统一长期记忆、个人和项目自动授权、分级写入与撤销、历史数据迁移和三个管理页面。 | 在授权范围内自动保存明确陈述，核对另一项目隔离、变更撤销及旧引用。 |
| [S16 · 工程稳定性建设](./stages/s16.md) | S12、S13、S13.5、S15.1 与 Memory Refactor | 核对记忆和运行时边界，补验本地 Embedding，修复自动审查及跨平台 CI。 | 核对真实模型收尾、终端续接、索引一致性和各平台 CI 结果。 |
| [S17 · 终端工作台与编码任务](./stages/s17.md) | S16 | 从启动目录直接发起任务，查看审批和变更，继续会话。 | 用真实项目文件和 DeepSeek 核对修改、测试、撤销与草稿恢复。 |

S16 的跨平台 CI、守护进程修复和 Agent Review 已进入 `main`。Memory Refactor 已通过五组 GitHub CI，个人偏好在真实模型下仍有一次进入待审，自动写入继续验收。 [S16 合并记录](./stages/s16.md#最终合并验收) · [记忆验收记录](./stages/memory-refactor/ACCEPTANCE.md#十最终集成验收)

使用项目从 [用户指南](guide/README.md) 开始。要查当前调用链，可读 [技术架构](architecture/README.md)。要了解当时为什么修改某个模块，以及验收覆盖哪些行为，则打开对应的阶段记录。

## 模块关系

```mermaid
flowchart LR
    TUI["本地 TUI / CLI"] <--> Core["sk-core：会话与 IPC"]
    Trigger["手动、定时与文件事件 · S9 设计"] -.-> Jobs["Job 和检查点 · 待实施"]
    Jobs -.-> Core
    Core --> Run["AgentRunner & 守卫层"]
    Run <-->|"授权后的活动记忆与资料引用"| S8["Memory / RAG / 引用校验"]
    Core -->|"授权范围内的成功轮次"| Dreaming["Dreaming · 提取、整理与分级写入"]
    Dreaming -->|"应用或待审核"| S8
    Run -->|"模型可调用 spawn_agent"| Supervisor["多 Agent 工具与角色"]
    Run -->|"内置工具 + MCP 包装"| Tools["S11：五大工具领域"]
    S8 --> Checks["S12：固定评测、五层 Trace 与安全回归"]
    Jobs -.-> Checks
    Supervisor --> Checks
    Tools --> Checks
```

工作区记录用 `workspace_id` 区分。后台任务沿 `job_id` 查询，运行尝试沿 `run_id` 查询，子运行记录 `parent_run_id`。会话继续沿用 `session_id`。阶段间传递带来源的证据引用与经过验证的结果；审批、工具记录和任务结果在本地保存。

## 参考

- S7.5 按会话返回历史和待审批内容的实际设计及验证见 [S7.5 主文档](./stages/s7.5.md)。
- 各阶段参考资料包括 CoALA、Anthropic Agent Memory 与 Context Engineering、LangGraph/LangMem 及 Datawhale Hello-Agents 第八章。
