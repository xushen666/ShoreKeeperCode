# ShoreKeeperCode S8 / S9：官方工程实践调研

核查日期：2026-11-23。本文是调研记录，不是已批准的实现规格。以下仅使用已读取的官方来源；日期是页面明确给出的发布日期。持续更新的 SDK 文档不推定其首次发布日期，也不声称本文穷尽截至核查日的全部最新实践。

## 1. Durable session 与模型上下文分离

**来源**：[Anthropic — Scaling Managed Agents: Decoupling the brain from the hands](https://www.anthropic.com/research/managed-agents)，2026-04-08。

官方做法：把 session、harness、sandbox 分离；session 是持久化的追加日志，harness 负责模型循环与工具路由，sandbox 承担执行。上下文压缩不应成为原始历史的唯一存储方式；持久日志可被重新查询。执行环境与凭证也需要隔离。

**适用推断**：S8 保留现有 CLI / daemon 架构，为 run 增加可持久化状态、工具调用日志和恢复入口；context 只是从历史生成的工作视图。先做单进程、单写者的 SQLite 实现，不必照搬云端基础设施。

## 2. 审批恢复不等于副作用恰好执行一次

**来源**：[OpenAI Agents SDK — Human-in-the-loop](https://openai.github.io/openai-agents-python/human_in_the_loop/)，持续更新文档，2026-11-23 读取。

官方文档介绍暂停、持久化 RunState、审批后恢复，并在 “Recovering after a crash” 明确区分审批与执行保证：外部操作完成、状态尚未保存时崩溃，旧快照恢复可能重复执行。建议使用由目的端原子去重的稳定幂等键；不能使用有效幂等保证时，先权威核实结果。无法确定则标记 unknown，避免自动重放。客户端携带的状态也不能直接视为可信状态。

**适用推断**：S8 在执行前记录 intent，执行后记录 result；恢复时区分可安全重试、可核实、结果未知的调用。普通 shell 不具备通用幂等性；不能仅靠 SQLite 的完成标记就宣称 exactly-once。审批绑定调用 ID、参数与权限上下文，并在服务端保存。

## 3. 长任务靠结构化交接与独立验证

**来源**：[Anthropic — Harness design for long-running application development](https://www.anthropic.com/research/harness-design-long-running-apps)，2026-03-24。

官方实验使用 planner、generator、evaluator，通过可执行任务拆分、结构化交接和评判标准推进长任务；也区分上下文 reset 与原位 compaction。该文展示的是特定任务上的实验，不能推出所有任务都应使用三 Agent。

**适用推断**：S9 选少量真实个人工作流，例如仓库调研、代码变更与测试、学习记录整理。任务进度与验收条件独立保存；先由脚本和测试验证结果，只有确实需要主观评判时再增加 evaluator。是否 reset 由测评决定，不硬编码成所有模型的必经步骤。

## 4. 仓库知识应可发现、可验证

**来源**：[OpenAI — Harness engineering: leveraging Codex in an agent-first world](https://openai.com/index/harness-engineering/)，2026-02-11。

官方经验强调工程师设计环境与反馈回路，把仓库中的知识作为记录依据，让架构约束、文档和验证工具能被 Agent 发现并执行。这是具体团队的实践报告，不是完成任意项目的性能承诺。

**适用推断**：为个人 Agent 提供可检索的项目事实、决策与验收记录；memory 应记录来源和更新时间，能追溯到文件或工具结果。先完善 README、可运行 demo 和确定性验收，再扩展复杂编排。

## 5. 评测应从 S8 开始贯穿

**来源**：[Anthropic — Demystifying evals for AI agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)，2026-01-09。

官方区分 task、trial、grader、transcript 与最终 outcome，强调 Agent 的多轮行为及环境变化应被检查，并使用多次试验应对随机性。不同维度可以组合不同 grader。

**适用推断**：S8 用故障注入验证工具执行前后、审批中、日志落盘时的崩溃恢复；S9 用固定任务集验证跨会话事实召回、来源准确性与最终交付。记录任务成功率、恢复成功率、重复副作用次数、延迟和 token 成本。区分 mock 的确定性正确性测试与真实模型端到端评测，不把 mock 通过率当作 Agent 能力。

## 6. 长期记忆不能等同无限历史注入

**来源**：[Anthropic — Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)，2025-09-29。

官方讨论有限上下文中的信息选择、按需检索、压缩、结构化笔记和子 Agent。重点是为当前决策组织有用信息，而不是把所有资料塞进上下文。

**适用推断**：S9 将原始历史、任务状态、可复用长期事实分开。memory 最小记录包含内容、项目/用户作用域、来源、更新时间及失效状态；先用 SQLite FTS 做可解释召回，向量检索应由实际漏召回问题驱动。用户更正需要覆盖或撤销旧事实，不能只不断追加。

## 7. 会话持久化与运行中断状态是两个问题

**来源**：[OpenAI Agents SDK — Sessions](https://openai.github.io/openai-agents-python/sessions/)，持续更新文档，2026-11-23 读取。

官方提供跨 run 的会话历史管理，以及多种持久化实现；中断恢复还需要与 RunState 配合，压缩也涉及并发修改与恢复控制。

**适用推断**：已有 session resume 不应直接被描述为 run 崩溃恢复。S8 分开存储 conversation 历史与执行检查点，明确单个 session 的写入顺序，先建立单写者约束。S9 的长期记忆另外管理，避免三种状态互相替代。

## 建议取舍

- **S8：可恢复运行时**。优先交付 run 状态机、工具 intent/result、持久审批、结果未知处理与故障注入验证。
- **S9：有来源的跨会话记忆 + 少量个人工作流**。建立记忆更正、遗忘与召回机制，用真实交付物证明价值。
- **贯穿：评测与 trace**。每阶段保留可复现任务、原始轨迹和结果；简历数字必须来自实际实验。

以上阶段安排是针对 ShoreKeeperCode 目标的设计推断，不代表两家官方建议采用相同编号或模块划分。
