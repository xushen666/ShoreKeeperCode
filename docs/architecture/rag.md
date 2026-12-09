---
title: "资料检索与引用"
description: "从导入一份项目文档出发，理解检索模式、证据核对和外部服务的边界。"
---

# 资料检索与引用

「琥珀灯塔部署失败后要等待多久才回退？」假设答案只写在一份没有加入会话消息的本地手册里。用知识库导入手册后，Agent 可以调用 `knowledge_search` 找到有答案的段落。查阅回答下方的 `[E1]` 来源条目时，可以看到当时命中的文档修订、标题和行号。

## 导入一份可以复查的资料

在 ShoreKeeperCode 安装仓库的根目录运行 `uv run sk`。需要已安装依赖并[配置可用的模型](../guide/README.md)。在另一个独立的本地空目录中创建 UTF-8 文件 `amber-lighthouse.md`，内容如下。

```markdown
# 琥珀灯塔发布手册

## 回退手册

琥珀灯塔部署失败后，等待 17 分钟再执行回退。
```

1. 在 TUI 中按 `Ctrl+P`，登记该目录为「琥珀灯塔」，选择项目并新建会话。
2. 按 `Ctrl+K`，选择「项目范围」的 RAG 页，输入相对项目目录的 `amber-lighthouse.md`，点击「导入」。预期看到「资料已导入」并能在资料列表中找到该文件。用「授权设置」确认当前会话开启「项目记忆和资料」。
3. 回到聊天，发送「请只用 knowledge_search 查阅琥珀灯塔发布手册。琥珀灯塔部署失败后要等待多久才回退？请附证据引用。」模型完成检索并引用命中片段时，答案应为 17 分钟，回答下方出现来源条目。选中条目按 Enter，可核对手册章节及原文。

## 从文件到本轮证据

```mermaid
flowchart TD
    UI["TUI 资料导入"] --> Service["KnowledgeService：核对工作区"]
    Service --> Import["RAGPipeline：读取、解析、分块"]
    Import --> SQLite["SQLite：活动修订与 FTS5"]
    SQLite -->|"配置向量后端时同步"| Chroma["Chroma：可重建向量索引"]
    Chat["AgentLoop 调用 knowledge_search"] --> Evidence["EvidenceRun：授权、命中与预算"]
    Evidence --> Search["HybridRetriever：检索、融合、复核"]
    SQLite --> Search
    Chroma --> Search
    Search -->|"可选：查询和候选正文"| Rerank["重排服务"]
    Search --> Verify["证据台账与 CitationVerifier"]
    Rerank --> Verify
    Verify --> View["TUI 答复与来源条目"]
```

`CoreApp` 根据已登记项目验证作用域。`RAGPipeline` 使用解析子进程读取文件快照，识别 Markdown 标题、文本行号、PDF 物理页码或 Python 顶层符号。项目资料真实路径必须位于项目目录内。个人资料使用本地绝对路径。支持 UTF-8 Markdown、TXT 和常见代码或配置文件，以及带可读文本层的未加密 PDF。上限为原文件 12 MiB、正文 768 KiB 和 PDF 500 页。 [工作区校验](../../src/shorekeeper/core/app.py#L259) · [文档解析](../../src/shorekeeper/core/rag/document.py)

文档解析成功后，`DocumentStore` 在 SQLite 的一个事务中保存活动修订、证据片段和待同步向量。导入相同内容会复用记录。同一路径的内容改变后重新导入，会使旧修订失效。解析失败时，已有修订仍可查询。SQLite 保存正文及词法索引，Chroma 保存向量和过滤所需的元数据。向量索引可从活动资料重建。 [文档事务](../../src/shorekeeper/core/rag/pipeline.py#L72) · [活动证据](../../src/shorekeeper/core/storage/sqlite_store.py#L250) · [向量索引](../../src/shorekeeper/core/storage/chroma_store.py)

资料向量由标题和正文生成。引用使用 SQLite 保存的原始定位，继续显示章节、行号或页码。向量集合升级到 v3 后，刷新和检索按作用域从活动修订重建向量。旧集合留在本地索引目录，当前检索使用 v3 集合。 [索引刷新](../../src/shorekeeper/core/retrieval/hybrid.py)

## 检索配置和数据边界

| 条件或操作 | 本轮行为 |
| --- | --- |
| 启动时未配置外部 Embedding，且没有本地模型文件 | 使用 SQLite FTS5 词法检索。匹配受查询词和索引内容影响。 |
| 配置本地 Embedding 或外部 Embedding API | 使用 FTS5 与 Chroma 向量候选，以倒数排名融合（RRF）合并。已配置后端加载或调用失败时报告索引不可用。 |
| 模型选择 `knowledge_search(mode="basic")` | 使用原查询。 |
| 模型选择 `knowledge_search(mode="smart")` | 使用规则形成查询变体。守护进程当前没有为 `QueryRewriter` 注入模型。 |
| 配置 Rerank API | 对融合后通过 SQLite 活动修订和正文指纹核对的候选重排，词法模式也可配置该服务。 |

本地模型路径用 `SK_EMBEDDING_MODEL` 配置。外部 Embedding 使用 `SK_EMBEDDING_API_URL`、`SK_EMBEDDING_MODEL_NAME` 和服务所需的 `SK_EMBEDDING_API_KEY`。外部重排使用 `SK_RERANK_API_URL`、`SK_RERANK_MODEL` 和服务所需的 `SK_RERANK_API_KEY`。设置变更后，从读取新配置的目录重启守护进程。 [环境变量示例](../../.env.example) · [配置加载](../../src/shorekeeper/core/config.py#L582) · [混合检索](../../src/shorekeeper/core/retrieval/hybrid.py#L134)

导入或更新资料、手工保存记忆及重建索引时，外部 Embedding 服务可接收用于索引的文本。使用外部服务检索时，Embedding 接收查询，Rerank 接收查询和候选正文。Dreaming 用本地 SQLite 挑选后台输入，提交后登记待同步向量。已保存的活动记忆可在之后的前台检索和重建时进入外部索引。向聊天模型发送证据受当前会话、范围、模型接收端和授权版本约束。管理端索引与搜索仍按配置的检索服务运行。使用外部服务时，演示只使用上述合成资料。 [刷新索引](../../src/shorekeeper/core/knowledge_service.py) · [Embedding 请求](../../src/shorekeeper/core/retrieval/embedding.py#L59) · [Rerank 请求](../../src/shorekeeper/core/retrieval/rerank.py#L44)

## 引用核对和查不到资料时的行为

`EvidenceRun` 为授权范围内的命中分配本轮的 `[Ek]` 编号，对来源、修订、定位和内容指纹重新核对，将正文放进发给模型的请求副本。运行记录可保留稳定引用，供后续查证。回答结束时，`CitationVerifier` 检查引用编号及活动来源，并以对应片段中的数值和代码符号核对部分带引用的断言。条件允许时，`AgentLoop` 可要求模型修正一次。仍有问题时，答复会附核验提示。 [证据组装](../../src/shorekeeper/core/evidence.py#L469) · [引用核对](../../src/shorekeeper/core/citation_verifier.py#L64) · [修正流程](../../src/shorekeeper/core/loop.py#L159)

| 想验证什么 | 操作与预期 |
| --- | --- |
| 资料修订改变 | 将合成手册中的 17 改为 19，保存后按相同路径重新导入。打开第一次答复的来源条目，预期提示原修订不可访问或已变化。在新会话发起同样的问题可检索新修订。 |
| 授权关闭 | 保留已导入的资料，在另一个新会话取消「项目记忆和资料」并保存。发送同一问题，预期此轮无法通过项目知识授权取得手册证据。 |
| 没有匹配资料 | 到另一个未导入该资料的空项目，在项目范围搜索「琥珀灯塔」。预期没有匹配条目。运行中的检索工具同样可以返回明确空结果，并区分重复命中和预算用完。 |

在仓库根目录执行下列检查。需要已用 `uv sync` 安装依赖。预期测试通过，验证真实文档解析、SQLite 活动修订、项目隔离和来源失效。

```bash
uv run pytest tests/unit/test_s85_rag.py::test_rag_pipeline_keeps_parse_failure_atomic tests/integration/test_s8_knowledge_ipc.py::test_knowledge_ipc_isolates_scopes_and_revisions -q
```

验证 TUI 中真实模型的引用入口可使用已有集成测试。该用例需要 Anthropic 模型凭证及本地 Embedding 模型，凭证通过环境变量提供。会话历史和长期记忆的读取范围见[会话恢复与长期记忆](memory.md)。 [TUI 引用测试](../../tests/integration/test_s8_knowledge_tui.py#L309) · [S8 检索设计](../stages/s8.md)
