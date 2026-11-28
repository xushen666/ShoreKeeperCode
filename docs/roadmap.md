# ShoreKeeperCode 改造路线

ShoreKeeperCode 保留 TUI 和本机后台程序，逐步完成记忆体系、RAG、主动任务、多 Agent 编排、多源工具接入、评测安全建设与全仓开源工程化交付。各阶段有独立的使用场景、测试入口和完成条件。阶段范围变化时更新对应的主文档，开发顺序变化时更新本页。 [项目开发约定](../AGENTS.md)

## 阶段安排

| 阶段 | 依赖 | 交付 | 验收示例 |
| --- | --- | --- | --- |
| [S7.5 · 会话恢复与工具权限](./stages/s7.5.md) | S7 会话、终端界面、工具系统 | 已在 `codex/stage-s7.5` 的 `cc03cea` 交付。 | 重启后台后沿用原会话继续对话，空工具名单禁止工具调用。 |
| [S8 · 记忆体系、RAG 与运行时容错重构](./stages/s8.md) | S7.5 会话与权限，S8.6 TUI 工作台 | 三层记忆（短期/会话/长期三类）与四项写入门禁、上下文工程、外部 API 驱动的高级自主 RAG、工具防错防循环守卫及 `[E1]` 统一引用核对（整合 S8.5 事务与权限边界）。 | 敏感或临时信息被门禁拦截；`smart` 模式触发查询改写与重排命中片段；重复调用被拦截；幻觉引用触发自我修正。 |
| [S8.6 · ShoreKeeperCode UI/UX 设计与前端重构](./stages/s8.6.md) | S7.5 会话与权限，S8 记忆与 RAG | 三栏终端工作台、高清像素首页、台账对话流、只读工具折叠与完整预览审批区。 | 启动直接进入可输入工作台，宽窄屏自适应，工具与审批键盘可控。 |
| [S9 · 本地主动任务](./stages/s9.md) | S7.5 后台程序及权限，S8 工作区和检索接口 | 手动后台执行、定时与文件事件触发、持久化 Job、取消、恢复和本地通知。 | 后台重启后仍可启动已登记的任务；重复触发只产生一个 Job，结果未知的写操作暂停核实。 |
| [S10 · 多 Agent 编排](./stages/s10.md) | S7.5 角色与子 Agent，S8 记忆/RAG/`EvidenceRun` 与守卫层，S11 只读检索工具 | 六类角色配置与动态发现、工具黑名单、按角色异构模型路由、只读知识工具注入、并发/派生上限与批量等待、`MultiAgentOrchestrator` 状态机与单/多 Agent 路由。 | 默认单 Agent 优先；只读探查并行批量回收；只读知识子 Agent 无法写入记忆；审查返工达上限终止且无阻断项自动放行。 |
| [S11 · 五大工具领域接入与统一证据包装](./stages/s11.md) | S7.5 工具审批，S8 运行时守卫与统一 `EvidenceLedger`，现有 MCP 模块 | 内置文件检索、只读数据库、沙箱代码执行工具，复用 `McpServerManager` 接入 Web 搜索与 Playwright 浏览器 MCP，统一输出可核查来源。 | 覆盖搜索、数据库、文件、浏览器、代码执行任务；只读 SQL 拦截写语句；审批拒绝后零副作用。 |
| [S12 · 固定评测集、Trace 定位与安全回归](./stages/s12.md) | S8 记忆/RAG/容错，S11 五大工具与现有权限和 Trace | 固定评测集与量化报告、五层故障 Trace 定位、危险工具人工确认清单与安全回归测试。 | 每次回归统计成功率、成本与延迟；Trace 指明故障所属层；三类安全攻击拦截通过。 |
| [S13 · 品牌独立化、生产护栏与多形态交付](./stages/s13.md) | S7.5–S12 全部核心能力 | 全仓品牌独立化与历史前缀清理、自动记忆授权与子 Agent 零重试修复、合法 JSON 日志、双协议模型、严格权限边界、跨平台 Daemon 自动拉起与配置向导、Docker / CI / PR Review 与全中文 README | 全仓历史前缀扫描为 0；`ruff`/`mypy`/单测/集成测试全过；28/28 固定评测集与安全边界全部拦截通过。 |

重构按两步推进：第一步完成 [S8](./stages/s8.md) 中的 Memory、RAG、运行时容错和统一引用；第二步依次推进 [S11](./stages/s11.md) 五大工具领域接入与 [S12](./stages/s12.md) 固定评测集与安全回归；随后通过 [S13](./stages/s13.md) 完成开源产品化、预算与权限护栏及多形态部署交付。

## 模块关系

```mermaid
flowchart LR
    TUI["本地 TUI / CLI"] <--> Core["sk-core：会话与 IPC"]
    Trigger["手动、定时与文件事件"] --> Jobs["S9：Job 和检查点"]
    Jobs --> Core
    Core --> Run["AgentRunner & 守卫层"]
    Run <-->|"三层记忆 / 自主 RAG / 统一引用"| S8["S8：Memory + RAG + 容错校验"]
    Run -->|"显式选择编排"| Supervisor["S10：Supervisor 与 Worker"]
    Run -->|"内置工具 + MCP 包装"| Tools["S11：五大工具领域"]
    S8 --> Checks["S12：固定评测、五层 Trace 与安全回归"]
    Jobs --> Checks
    Supervisor --> Checks
    Tools --> Checks
```

工作区记录用 `workspace_id` 区分。后台任务沿 `job_id` 查询，运行尝试沿 `run_id` 查询，子运行记录 `parent_run_id`。会话继续沿用 `session_id`。阶段间传递带来源的证据引用与经过验证的结果；审批、工具记录和任务结果在本地保存。

## 参考

- S7.5 按会话返回历史和待审批内容的实际设计及验证见 [S7.5 主文档](./stages/s7.5.md)。
- 各阶段参考资料包括 CoALA、Anthropic Agent Memory 与 Context Engineering、LangGraph/LangMem 及 Datawhale Hello-Agents 第八章。
