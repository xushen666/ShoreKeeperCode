---
title: "会话恢复与长期记忆"
description: "沿两次项目会话追踪历史恢复、记忆四层、授权和后台整理。"
---

# 会话恢复与长期记忆

你在「琥珀灯塔」演示项目里告诉 Agent，发布探针的代号是 `Gull-Cobalt-47`。重开同一个会话时，Agent 可以从该会话恢复这条消息。在项目里新建会话时，要让 Agent 通过记忆找到代号，可以把它保存成一条项目记忆。两种操作从不同的存储读取内容。

## 从打开会话到模型收到上下文

```mermaid
flowchart TD
    User["TUI 聊天 / 知识库"] --> Session["SessionManager"]
    Session --> History["SessionStore：会话历史与压缩检查点"]
    Session --> Runner["AgentRunner"]
    History --> Runner
    Runner --> Knowledge["KnowledgeService"]
    Knowledge --> Grant["AccessStore：会话、项目、接收端和授权版本"]
    Knowledge --> Memory["MemoryManager：记忆和来源"]
    Memory --> Core["核心记忆视图"]
    Memory --> Evidence["EvidenceRun：预加载与检索证据"]
    Runner --> Loop["AgentLoop"]
    Core --> Loop
    Evidence --> Loop
    Session --> Worker["DreamingWorker：授权项目的已完成轮次"]
    Worker --> Review["待审核建议"]
    Review -->|"用户确认后生效"| Memory
```

`SessionManager` 用原会话 ID 读取历史，发送新消息时创建新运行。原始消息追加到 `~/.shorekeeper/sessions/<session_id>/thread.jsonl`。压缩后，`SessionStore.read_messages` 从独立的 `compaction_checkpoint.json` 读取摘要和原始消息偏移量，补上偏移量之后的消息，再清理未配对的工具块并截断超长工具结果。历史界面仍可查阅原始消息。 [SessionManager](../../src/shorekeeper/core/session/manager.py#L196) · [SessionStore](../../src/shorekeeper/core/session/store.py#L169)

`AgentRunner` 用这份消息视图初始化 `ExecutionContext`。同一轮模型和工具的交互形成运行上下文。会话工作状态保存在 `state.json`，可保存目标、事实、决定和待办。调用 `note_save` 时还会追加 `notes.md`。系统提示词优先注入结构化状态，状态为空时可使用会话笔记。 [AgentRunner](../../src/shorekeeper/core/runner.py#L200) · [ExecutionContext](../../src/shorekeeper/core/context.py#L34) · [NoteSaveTool](../../src/shorekeeper/core/tools/builtin/note_save.py)

## 跨会话可查的四层表示

| 层 | 保存的数据和读取方式 |
| --- | --- |
| L4 会话原始记录（Transcripts） | `TranscriptMemory` 按授权回读项目历史，使用会话和运行标识定位消息。项目归属和历史起点约束跨会话访问。原始记录无法读取时，已保存且通过核对的来源可以显示为快照。 [TranscriptMemory](../../src/shorekeeper/core/memory/layers/transcripts.py#L84) |
| L3 记忆笔记（Memory Notes） | `NoteMemory` 在 SQLite 保存经确认的事实、偏好、决定和经验，记录修订与来源。`memory_search` 可以检索活动笔记。 [NoteMemory](../../src/shorekeeper/core/memory/layers/notes.py#L110) |
| L2 主题表示（Memory Representations） | `RepresentationMemory` 保存经审核的主题摘要，并记录底层笔记的 ID、修订和正文指纹。来源更新或删除时撤下依赖它的活动主题，检索时可回看底层笔记。 [RepresentationMemory](../../src/shorekeeper/core/memory/layers/representations.py#L84) |
| L1 注入上下文（Injected Context） | `InjectedMemory` 在每次运行中按授权构建预加载视图，从活动证据中选取最多两条标为重要的偏好，仍受本轮证据预算约束。 [InjectedMemory](../../src/shorekeeper/core/memory/layers/injected_context.py#L19) |

四层描述信息的保存和读取方式。语义记忆、情景记忆与程序性知识描述内容用途。`MemoryManager` 提供语义笔记与偏好、任务经历和操作规则等接口，`episode_search` 可按授权查询以往经历。它还能从用户画像、活动规则和主题目录构建简短的核心记忆视图。 [MemoryManager](../../src/shorekeeper/core/memory/manager.py#L44) · [S8.5 四层设计](../stages/s8.5.md)

## 写入、授权和撤回

在知识库的「记忆」页手工保存事实会直接建立活动笔记。模型请求 `memory_remember` 时，工具审批与记忆写入是两次检查。工具先过权限策略，再核对范围和内容是否持久、可复用、已确认且不含凭证。符合条件的普通事实或经历可以写入。冲突更新和程序性内容走待审核流程。需要按资料做问答时，可走独立的[导入和检索链路](rag.md)。 [记忆写入](../../src/shorekeeper/core/memory/manager.py#L83) · [写入条件](../../src/shorekeeper/core/memory/base.py#L49) · [工具权限](../../src/shorekeeper/core/permissions/policy.py)

`AccessStore` 将读取范围绑定到会话、项目和模型接收端。尚无授权记录的会话默认开启个人范围和重要偏好预加载。创建时已有项目归属的会话同时开启项目范围。同一接收端下，未归属会话绑定项目时可迁移已有记录。个人范围已关闭且未有项目权限时，绑定不会自动打开权限。切换模型接收端时，旧记录保留，当前查询返回空授权，直到用户确认新接收端。 [默认授权](../../src/shorekeeper/core/knowledge_service.py#L80) · [授权迁移与读取](../../src/shorekeeper/core/access.py#L42)

撤回权限会增加授权版本，`EvidenceRun` 在继续发送证据前重新读取版本。撤权只影响后续读取和发送。会话中已保存的消息、已生成的回答和本地记录仍按各自的生命周期保留。用新会话验证检索关闭，以免之前的回答进入本次历史上下文。 [EvidenceRun](../../src/shorekeeper/core/evidence.py#L203)

## Dreaming 如何形成待审核建议

后台记忆按项目单独启用，需要确认模型接收端。符合条件的已完成轮次进入本地队列，带有授权版本和长度限制。包含凭证的片段会被过滤。一次回答用到个人证据时，后台队列只保存本轮用户侧片段。后台可以从单轮提取候选，也可以在周期到期、项目空闲且有可整理轮次时归纳或更新主题。两者均产生待审核建议，用户确认后才影响活动记忆。 [会话入队](../../src/shorekeeper/core/session/manager.py#L224) · [后台配置与入队](../../src/shorekeeper/core/dreaming/worker.py#L210) · [调度与提交](../../src/shorekeeper/core/dreaming/worker.py#L367)

关闭后台授权或变更接收端设置时，保存新的授权版本会使旧任务失效，并清除旧版本队列中保留的轮次正文和指纹。已有待审建议和已确认记录可在知识库中分别管理。配置外部 Embedding 或 Rerank 时，索引与检索也可能将正文发往相应服务，详见[检索配置和数据边界](rag.md#检索配置和数据边界)。 [后台授权版本](../../src/shorekeeper/core/dreaming/worker.py#L210) · [建议审核](../../src/shorekeeper/core/memory/layers/notes.py#L221)

## 复现记忆恢复

在项目安装仓库根目录运行 `uv run sk`。需要已完成[安装与模型配置](../guide/README.md)，并准备一个独立的本地空目录。用 `Ctrl+P` 登记该目录为「琥珀灯塔」，选择项目并创建会话。

1. 在会话里发送「本演示项目的发布探针代号为 Gull-Cobalt-47。请复述代号。」回答后用 `Ctrl+E` 结束会话。用 `Ctrl+O` 打开该会话，再按 `Ctrl+R` 继续。历史仍显示，发送「刚才的代号是什么？」可验证同一会话的上下文恢复。
2. 打开 `Ctrl+K`，在「项目范围」的「记忆」页用「新增记忆」保存「发布探针代号为 Gull-Cobalt-47」。在同一项目新建会话，打开「授权设置」确认项目授权已启用。发送「请用 memory_search 检索发布探针代号，给出引用。」模型命中活动笔记时，回答可带有本轮的 `[Ek]` 引用。选中答复下方的来源条目可查看记忆正文。
3. 另建一个新会话，取消「项目记忆和资料」并点「保存会话授权」，再发送同样的问题。预期本轮无法从项目记忆取得这条证据。仍可用知识库的项目管理界面查看原笔记。

在仓库根目录执行下列检查。需要已用 `uv sync` 安装依赖。预期历史和主题来源的检查通过，无需模型服务。

```bash
uv run pytest tests/unit/test_transcript_memory.py tests/unit/test_s85_representations.py::test_reviewed_theme_expires_when_source_revision_changes -q
```

真实模型的重开会话和 Dreaming 测试有独立的环境要求，分别在用例中声明。后台用例使用合成资料和临时数据库验证授权、审核状态与周期整理。 [重开会话测试](../../tests/integration/test_s75_tui_resume.py#L37) · [Dreaming 测试](../../tests/integration/test_s8_memory_worker.py#L36) · [开发文档](../development/README.md)
