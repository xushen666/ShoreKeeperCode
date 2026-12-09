# 实施计划

实施在设计审查通过后开始。每一步保留同阶段的可运行交付，正式升级使用已覆盖迁移和兼容测试的完整实现。 [阶段主文档](DESIGN.md)

## 一、实施顺序与检查

| 顺序 | 任务 | 进入下一步的条件 |
| --- | --- | --- |
| 1 | 收拢 Memory 持久化、门禁、审计与分类。接通 SQLite v0/v1 到 v2 的迁移和旧引用读取。 | 临时库升级、重复启动、回滚、数据清点与旧引用用例通过。 |
| 2 | 把历史回读移入 Session，合并上下文注入。改接显式记忆工具与只读子 Agent。 | 同会话恢复、跨会话记忆、来源、权限变化和预算用例通过。 |
| 3 | 改造 Dreaming 范围调度、授权版本、分级写入与撤销。 | 队列、授权竞争、重启、重复候选及变更事务用例通过。 |
| 4 | 接通 IPC 和 TUI 三页、Session 操作与通知，重生成协议文档。 | 旧客户端兼容、真实守护进程的 IPC 和 Textual Pilot 用例通过。 |
| 5 | 更新现行指南、架构与路线图，完成真模型和终端验收，在本阶段文档记录交付。 | 按 [验收方案](ACCEPTANCE.md) 核对。不以跳过的模型或终端用例计为通过。 |

每阶段采用对应现有测试文件的最小子集。实现和迁移完成后运行仓库规定的完整检查。现有集成测试和固定评测中依赖旧层类的用例改走现行接口，保留原行为断言。

## 二、文件处置

下表路径相对于仓库根目录。目录中未列出的文件保持所属模块职责。

| 文件 | 处置 | 调整内容 |
| --- | --- | --- |
| `src/shorekeeper/core/memory/base.py`、`manager.py`、`store.py`、`__init__.py` | 保留并修改 | 统一类别、写入策略与对外接口。把 `layers/notes.py` 的 SQLite 实现并入 `store.py`。精确解析旧来源的兼容逻辑留在存储层，主题相关的旧格式仅用于归档和迁移。 |
| `src/shorekeeper/core/memory/credentials.py` | 保留 | 共用于队列片段、模型建议、写入及来源展示。 |
| `src/shorekeeper/core/memory/archive.py`、`migration.py` | 新增 | 旧主题的历史来源读取与清理，以及 SQLite v0/v1 到 v2 的一次性转换。 |
| `src/shorekeeper/core/memory/semantic.py`、`episodic.py`、`procedural.py`、`themes.py` | 合并后删除 | 活动数据、审核和检索归统一入口。移除独立画像、经历、规则、主题管理和主题索引目录。 |
| `src/shorekeeper/core/memory/layers/notes.py`、`representations.py`、`injected_context.py`、`__init__.py` | 合并后删除 | 分别接入存储、归档兼容和请求证据组装。 |
| `src/shorekeeper/core/memory/layers/transcripts.py` | 移至 `src/shorekeeper/core/session/transcripts.py` | 保留历史查询、绑定之前和之后的范围限制、路径核验与来源回读。 |
| `src/shorekeeper/core/memory/access.py`、`documents.py`、`evidence.py`、`loader.py`、`retrieval.py`、`service.py`、`worker.py` | 删除旧转发器 | 仓库生产调用已使用实际模块。更新仍引用旧导入路径的测试。 |
| `src/shorekeeper/core/storage/sqlite_store.py` | 修改 | 接入数据库版本、备份与迁移事务，复用 FTS5 和向量待处理记录。 |
| `src/shorekeeper/core/retrieval/base.py`、`hybrid.py`、`src/shorekeeper/core/storage/chroma_store.py` | 保留 | 保留旧 `EvidenceRef` 可解析值及混合检索接口。限于 Memory 类别匹配和操作所需的过滤点。 |
| `src/shorekeeper/core/rag/document.py`、`pipeline.py` | 保留 | 外部文档、分块、导入、版本和索引接口继续独立。 |
| `src/shorekeeper/core/session/manager.py`、`store.py` | 修改 | 轮次来源登记、个人范围选择、笔记与历史读取，保持原有会话存储格式。 |
| `src/shorekeeper/core/runner.py`、`context.py`、`evidence.py`、`tools/builtin/memory_tool.py` | 修改 | 收敛请求注入，保留预算与引用验证。旧工具入参在入口映射。 |
| `src/shorekeeper/core/access.py` | 修改 | 原子初始化首次会话授权，避免状态读取与显式保存并发时覆盖用户选择。 |
| `src/shorekeeper/core/permissions/policy.py`、`tools/guard.py`、`subagent/tool.py`、`agents/builtin/researcher.toml` | 保留并核对 | 复用已建立的工具权限，现有 `episode_search`、`memory_search` 与写入限制仍能工作。 |
| `src/shorekeeper/core/dreaming/worker.py`、`pipeline.py` | 修改 | 改造范围和授权、队列输入、单次周期提取、输出校验与事务调用。 |
| `src/shorekeeper/core/app.py`、`knowledge_service.py`、`bus/commands.py` | 修改 | 启动时迁移，管理请求范围校验、状态、变更与兼容分发。 |
| `src/shorekeeper/tui/knowledge.py`、`app.py`、`panels.py` | 修改 | 三个主页、范围与类别筛选、Session 入口、撤销、后台状态和提示。 |
| `scripts/gen_protocol_doc.py` 与 `WIRE_PROTOCOL.md` | 修改与生成 | 登记新增命令与类型，保留旧命令及结果字段说明。 |
| `tests/unit/test_s85_migration.py`、`test_s8_memory_store.py`、`test_s8_refactor.py`、`test_knowledge_access.py`、`test_transcript_memory.py`、`test_memory_worker.py` | 修改或扩展 | 验证各类历史迁移、统一入口、范围与授权、后台提交及回滚。 |
| `tests/unit/test_s85_representations.py`、`test_s85_retrieval.py`、`test_s85_rag.py`、`tests/evals/cases.py` | 迁移相关断言 | 主题专用测试改测归档引用与失效，检索、RAG 和既有评测场景保持覆盖。 |
| `tests/integration/test_s8_knowledge_ipc.py`、`test_s8_knowledge_tui.py`、`test_s8_memory_worker.py`、`test_s75_tui_sessions.py` | 修改或扩展 | 真实进程的新旧接口、Pilot 键盘交互、作用域与重连、真模型自动与待审路径。 |
| `docs/architecture/{memory,dreaming,session-and-context,ipc-and-events,tui,rag}.md`、`docs/guide/{sessions-and-knowledge,workbench,permissions}.md`、`docs/roadmap.md` | 实施时同步 | 以验收后的行为更新界面、权限、架构和阶段链接。原 `docs/stages/` 历史记录保留。 |

## 三、迁移发布和回滚顺序

1. 先用 S8 和当前版本的临时库试迁并记录升级前快照。覆盖已有引用、主题、待审、外部文档及跨项目数据。
2. 正式守护进程启动时验证备份可读，再开始写事务。事务提交后才启动监听和后台任务。向量索引使用现有同步与重建流程，失败时保持权威数据和可诊断的索引状态。
3. 文档明确降级的备份时间。回滚演练使用临时库，验证旧版可打开备份、正确检索及读取来源。
4. 完成验收后，在 `DESIGN.md` 更新实际分支、交付范围、图和状态，在 `ACCEPTANCE.md` 记录实际命令、结果与仍待验证的项目。

## 四、长任务停止行为

| 顺序 | 修改范围 | 验收 |
| --- | --- | --- |
| 1 | `core/config.py`、`core/context.py`、`core/subagent/tool.py`、`cli/commands/init.py` | 缺省配置允许主 Agent 按任务结束。TOML 和环境变量中的正整数继续生效。子 Agent 按角色或缺省值确定步数。新生成的配置省略 `max_steps`。 |
| 2 | `core/loop.py`、`core/llm/`、真实模型集成测试 | 无上限任务可超过 20 步。有限运行的最后一次调用保留先前的工具结果并关闭工具选择，整理阶段答复。提前完成的短任务正常结束，一步预算可执行首次调用。 |
| 3 | `core/session/manager.py`、`tui/app.py`、`tui/panels.py`、用户指南与架构文档 | TUI 显示阶段答复和停止原因。用户中断后可在原会话使用已有工具结果继续。协议沿用原结束事件，旧显式配置可按指南去掉对应行。 |

## 五、专项审查与稳定性检查

围绕 Issue #8 和 PR #9，在现有 `56284ba` 上分开检查记忆与界面、运行与连接、本地 Embedding。

| 工作 | 修改范围 | 验收 |
| --- | --- | --- |
| 记忆与界面 | 迁移、存储、Dreaming、来源和现有知识界面 | 用旧库、真实 SQLite 与终端操作核对数据迁移、范围、引用、写入和撤销。 |
| 运行与连接 | 主 Agent、子 Agent、Session 和本地 IPC 测试 | 用实际长任务、真实子进程与连接验证取消、停止、回收和恢复。 |
| 本地索引与引用 | 已有本地 Embedding、混合检索、来源与 Trace | 使用固定版本文件和临时数据，补验导入、引用、检索、更新删除与隔离，并核对送往模型的检索原文未进入历史或 Trace。 |

按独立分支交付验证结果，协调 Agent 在集成分支核对冲突、运行完整检查并更新本阶段验收记录。
