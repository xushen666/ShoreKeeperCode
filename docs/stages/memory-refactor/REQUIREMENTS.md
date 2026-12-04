# 需求审查

需求来源为 [GitHub Issue #8](https://github.com/xushen666/ShoreKeeperCode/issues/8)。设计决策以当前 `main` 为基准。 [阶段主文档](DESIGN.md)

## 一、需求审查

| Issue 需求 | 当前实现 | 本阶段决定 |
| --- | --- | --- |
| 取消强制四层，统一长期记忆 | `MemoryManager` 同时组装语义、情景、程序性、主题和注入视图 | 长期数据归入 `MemoryRecord`，Session 和上下文组装各自管理原有职责 |
| 事实、偏好、目标、决定、经验和规则 | 笔记只有四类，另外有画像键值、情景记录和结构化规则 | 六类使用同一字段，同一检索与修订机制 |
| 原始会话记录归 Session | `SessionStore` 已保存原文和压缩检查点，授权搜索与来源回读在 `TranscriptMemory` | 保留物理位置，把历史查询和来源定位交给 Session |
| 注入归上下文组装 | `Runner` 注入画像、规则和主题目录，`EvidenceRun` 另有重要偏好预加载 | 合并到 `Runner` 与 `EvidenceRun` 的请求组装，统一预算、引用和授权复核 |
| 精简独立主题 | 有主题表、依赖表、失效队列、生成和审批流程及独立界面 | 停止生成主题，现有主题只保留历史来源的精确解析与兼容清理 |
| 个人与项目范围、检索、来源、写入门禁 | `AccessStore` 已记录会话的个人和项目读取授权。笔记管理、工具写入和 Dreaming 建议走不同路径 | 项目会话可独立开启或关闭个人读取和当前项目读取。两项均开启时可同时使用两种记忆。保留来源与写入门禁，集中校验写入、修订和数据范围 |
| Dreaming 独立、个人与项目自动记忆 | 已有独立 worker 和 pipeline，设置与召回拒绝个人范围 | 复用后台任务，分别授权项目和个人 |
| 单轮提取与周期整理 | 已有成功轮次入队、单轮提取和约每日周期整理 | 保留两种触发。周期内合并观察与建议为一次有界模型调用 |
| 去重、更新、整合与遗忘 | 笔记按正文去重，建议支持更新、合并与停用，遗忘逻辑独立于 worker | 同一提交路径处理重复、更新、合并、停用，按分级策略决定应用或审核 |
| 分级写入、授权、变更查看和撤销 | 所有 Dreaming 输出待审，已有审计仅覆盖部分显式写入 | 允许低风险自动新增，保留待审操作，复用审计表记录与撤销自动变更 |
| RAG 独立、复用索引和存储 | 已有独立 `RAGPipeline`，与 Memory 共用 SQLite、FTS5、Chroma 和混合检索 | 保留 RAG 导入、版本、片段和引用，沿用现有数据库与依赖 |
| Ctrl+K 三页、统一列表与筛选、移除主题页 | `KnowledgeScreen` 包含记忆、资料、待审、会话、主题及授权视图，类别筛选主要用于编辑 | 三个主页分别为 Memory、RAG、Dreaming，Memory 按范围、类别和状态筛选 |
| 历史与笔记归 Session，待审归 Dreaming | `Ctrl+O` 已有会话浏览，`/notes` 打开知识库内部视图，历史搜索与建议审核在知识库 | 从会话入口读历史和笔记，待审操作移到 Dreaming |
| 自动设置、侧栏、非阻塞提示与交互一致 | 侧栏已有授权、重要记忆预加载和项目待处理状态，后台提交没有独立提示 | 增加两种范围的自动设置和计数状态，复用通知、焦点、窄屏和键盘行为 |

现状依据见 [记忆架构](../../architecture/memory.md)、[Dreaming 架构](../../architecture/dreaming.md)、[TUI 架构](../../architecture/tui.md)、[RAG 架构](../../architecture/rag.md)、[现行 IPC 契约](../../../WIRE_PROTOCOL.md)。其中 [Session 轮次入队](../../../src/shorekeeper/core/session/manager.py#L196)、[Dreaming 提交](../../../src/shorekeeper/core/dreaming/worker.py#L442)、[写入门禁](../../../src/shorekeeper/core/memory/base.py#L49) 和 [知识管理入口](../../../src/shorekeeper/core/knowledge_service.py#L211) 是本阶段直接改造的行为入口。

## 二、按五步法审查

| 步骤 | 审查结果 |
| --- | --- |
| 质疑需求 | 用户需要跨会话找回有用记录、控制数据发布与自动修改。类别是查找与管理属性。Session 原文、外部知识和授权记录有独立生命周期，继续由各自入口管理。 |
| 删除 | 删除新主题的生成、拓扑关系、主题目录预加载和独立页面。删除长期记忆按认知类型拆分的存储路径。删除周期任务的中间模型摘要调用。保留旧主题的有界兼容读路径。 |
| 简化 | 合并长期条目、写入门禁和修订校验，复用现有 SQLite 事务、待审表与审计表。自动写入采用明确的条件，依靠原文证据与范围复核。 |
| 加快 | 聊天终态只登记持久化轮次，后台处理模型与检索。先做正文去重再提交更新。使用原来的请求字节预算、退避和单任务上限。 |
| 自动化 | 只自动提交风险有限、依据明确的新增和精确重复处理。语义更新、合并与停用由用户确认，自动提交可查看和撤销。 |

## 三、参考资料与取舍

| 资料 | 查证结果与本项目取舍 |
| --- | --- |
| 卡码笔记 | 会话工作状态、长期记忆与 RAG 各有用途，长期写入要判断稳定性、复用性、确认状态和敏感性。沿用现有分工，长期内容用类别字段表达。 [Agent 的记忆](https://notes.kamacoder.com/llm/app/agent_memory.html) |
| Anthropic | 原始记录可用于后台纠错和跨会话归纳，过多预加载会占用上下文。文中 wiki 在需要综合多来源的部分任务有收益，在另一些任务与直接搜索差距不清晰，甚至超过原文大小。保留有限注入和原文追溯，移除新主题的独立存储和生成。 [The Components of Agent Memory](https://www.anthropic.com/research/components-of-agent-memory) |
| OpenAI Codex | 开源实现区分会话提取和后台整合，设有启用条件、后台领取与限制。复用这一调度分工，沿用现有 SQLite 和 Session，省去独立整理 Agent 和摘要文件树。 [记忆流水线](https://github.com/openai/codex/blob/main/codex-rs/memories/README.md#when-it-runs) |
| Mem0 | 当前自动提取采用新增路径，并提供明确的更新、删除和范围筛选接口。采纳写前去重和范围过滤，留在现有数据库和检索实现。 [工作原理](https://docs.mem0.ai/core-concepts/how-it-works) · [开源实现](https://github.com/mem0ai/mem0/blob/main/mem0/memory/main.py) |
| Claude-Mem | 会话钩子触发后台处理，存储使用 SQLite 与全文索引。使用现有 Session 完成信号、后台程序和 TUI，省去全量工具捕获、额外后台进程及 Web 查看器。 [架构](https://github.com/thedotmack/claude-mem/blob/main/docs/public/architecture/overview.mdx#data-flow) · [会话钩子](https://github.com/thedotmack/claude-mem/blob/main/plugin/hooks/hooks.json) |

五步法依据 SpaceX 对需求审查、删除、优化、缩短周期和自动化顺序的说明。 [SpaceX S-1](https://www.sec.gov/Archives/edgar/data/1181412/000162828026036936/spaceexplorationtechnologi.htm)

## 四、交付边界

保留已有显式记忆工具、来源回查、RAG、Session 恢复与本地管理。个人与项目范围独立授权。只处理授权后完成的轮次，用户可管理已保存结果。项目约定、系统提示、现有工具审批和运行隔离继续发挥原有作用。本阶段可以独立验收，交付条件见 [验收方案](ACCEPTANCE.md)。
