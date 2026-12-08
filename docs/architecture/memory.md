---
title: "会话恢复与长期记忆"
description: "沿两次项目会话追踪历史恢复、长期记忆、读取授权和后台整理。"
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
    Memory --> Evidence["EvidenceRun：预加载与检索证据"]
    Runner --> Loop["AgentLoop"]
    Evidence --> Loop
    Session --> Worker["DreamingWorker：授权范围的已完成轮次"]
    Worker -->|"符合低风险新增条件"| Memory
    Worker -->|"更新、停用或需确认"| Review["待审核建议"]
    Review -->|"用户确认后生效"| Memory
```

`SessionManager` 用原会话 ID 读取历史，发送新消息时创建新运行。原始消息追加到 `~/.shorekeeper/sessions/<session_id>/thread.jsonl`。压缩后，`SessionStore.read_messages` 从独立的 `compaction_checkpoint.json` 读取摘要和原始消息偏移量，补上偏移量之后的消息，再清理未配对的工具块并截断超长工具结果。历史界面仍可查阅原始消息。 [SessionManager](../../src/shorekeeper/core/session/manager.py#L196) · [SessionStore](../../src/shorekeeper/core/session/store.py#L169)

`AgentRunner` 用这份消息视图初始化 `ExecutionContext`。同一轮模型和工具的交互形成运行上下文。会话工作状态保存在 `state.json`，可保存目标、事实、决定和待办。调用 `note_save` 时还会追加 `notes.md`。系统提示词优先注入结构化状态，状态为空时可使用会话笔记。 [AgentRunner](../../src/shorekeeper/core/runner.py#L200) · [ExecutionContext](../../src/shorekeeper/core/context.py#L34) · [NoteSaveTool](../../src/shorekeeper/core/tools/builtin/note_save.py)

## 跨会话使用长期记忆

| 职责 | 保存的数据和读取方式 |
| --- | --- |
| Session | 用会话和运行标识定位用户原始消息。项目归属和历史起点约束跨会话访问。可在允许读取时显示已保存且通过核对的来源快照。 [历史与来源](../../src/shorekeeper/core/session/transcripts.py) |
| Memory | 在 SQLite 中统一保存事实、偏好、目标、决定、经验和规则。每条记录属于个人或一个项目，并有自己的修订与来源。`memory_search` 查询活动记录，`episode_search` 查询经验类别。 [MemoryManager](../../src/shorekeeper/core/memory/manager.py) · [记录存储](../../src/shorekeeper/core/memory/store.py) |
| 请求组装 | `EvidenceRun` 根据当前问题、会话读取授权和证据预算准备预加载内容。会话允许预加载重要项时，标记为重要的记录也可进入该预算。每次构造请求时复核授权及来源。 [证据组装](../../src/shorekeeper/core/evidence.py) |

升级时，历史画像、经历和规则迁入统一记忆。普通记忆的已有活动索引须与原记录的范围、类型、修订和正文吻合，索引缺失时按原记录重建。已有主题放入归档，只有范围、修订、指纹和底层来源仍匹配时才可解析旧引用。查看详情时，在取得来源快照后复核引用以拒绝已被并发修改的来源。归档主题不参与活动检索。 [迁移与降级](../stages/memory-refactor/DESIGN.md#五历史数据迁移与降级)

## 写入、授权和撤回

在 `Ctrl+K` 的 Memory 页可手工新增、编辑和删除记忆。模型请求 `memory_remember` 时，工具审批与记忆写入是两次检查。工具先过权限策略，再核对范围和内容是否持久、可复用、已确认且不含凭证。符合条件的普通事实或经历可以写入。冲突更新和模型提出的规则进入待审核流程。 [记忆写入](../../src/shorekeeper/core/memory/manager.py) · [写入条件](../../src/shorekeeper/core/memory/base.py) · [工具权限](../../src/shorekeeper/core/permissions/policy.py) · [资料检索](rag.md)

编辑正文或类别时保存被替换版本的指纹。删除记忆或撤销自动新增时，同范围的后台任务不会再次从同一来源写回被移除的正文。需要恢复时可手工新建记忆。 [去重及撤回](../../src/shorekeeper/core/memory/store.py)

`AccessStore` 将读取范围绑定到会话、项目和模型接收端。尚无授权记录的会话默认开启个人范围和重要记忆预加载。创建时已有项目归属的会话同时开启项目范围。用户可以在「授权设置」中独立开关「项目记忆和资料」和「个人记忆和资料」，保存后可以只允许一个范围、允许两者或同时关闭。切换模型接收端时，需重新授权。 [默认授权](../../src/shorekeeper/core/knowledge_service.py) · [授权迁移与读取](../../src/shorekeeper/core/access.py)

撤回权限会增加授权版本，`EvidenceRun` 在继续发送证据前重新读取版本。撤权只影响后续读取和发送。会话中已保存的消息、已生成的回答和本地记录仍按各自的生命周期保留。用新会话验证检索关闭，以免之前的回答进入本次历史上下文。 [EvidenceRun](../../src/shorekeeper/core/evidence.py#L203)

## Dreaming 后台写入

在 Dreaming 页可分别启用个人和项目的自动记忆。已绑定项目的会话只向该项目提交后台任务。未绑定会话向个人范围提交。后台仅使用符合条件的本轮用户原文。低风险新增可自动保存，更新、合并、停用与需要确认的内容进入待审。已应用变更可以查看；如果记录的后续修订没有变化，可以撤销。 [Dreaming 执行链](dreaming.md)

## 复现记忆恢复

在项目安装仓库根目录运行 `uv run sk`。需要已完成[安装与模型配置](../guide/README.md)，并准备一个独立的本地空目录。用 `Ctrl+P` 登记该目录为「琥珀灯塔」，选择项目并创建会话。

1. 在会话里发送「本演示项目的发布探针代号为 Gull-Cobalt-47。请复述代号。」回答后用 `Ctrl+E` 结束会话。用 `Ctrl+O` 打开该会话，再按 `Ctrl+R` 继续。历史仍显示，发送「刚才的代号是什么？」可验证同一会话的上下文恢复。
2. 打开 `Ctrl+K`，在项目范围的 Memory 页用「新增记忆」保存「发布探针代号为 Gull-Cobalt-47」。在同一项目新建会话，打开「授权设置」确认开启「项目记忆和资料」。发送「请用 memory_search 检索发布探针代号，给出引用。」模型命中时，回答可带有本轮的 `[Ek]` 引用。选中答复下方的来源可查看记忆正文。
3. 另建一个新会话，取消「项目记忆和资料」并点「保存会话授权」，再发送同样的问题。预期本轮无法从项目记忆取得这条证据。Memory 页仍可供用户管理这条记忆。

在仓库根目录执行下列检查。需要已用 `uv sync` 安装依赖。预期原始历史、记忆授权和预加载的检查通过，无需模型服务。

```bash
uv run pytest tests/unit/test_transcript_memory.py tests/unit/test_knowledge_access.py -q
```

真实模型的重开会话和 Dreaming 测试有独立的环境要求，分别在用例中声明。后台用例使用合成资料和临时数据库验证授权、审核状态与周期整理。 [重开会话测试](../../tests/integration/test_s75_tui_resume.py#L37) · [Dreaming 测试](../../tests/integration/test_s8_memory_worker.py#L36) · [开发文档](../development/README.md)
