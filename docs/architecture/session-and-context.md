---
title: 会话与上下文
description: 用两轮对话、恢复和压缩理解会话历史怎样进入模型上下文。
---

# 会话与上下文

第一轮告诉 Agent「本会话的演示代号是青石-17，请只确认收到」。等它回答后，关闭会话，再打开同一条历史并问「我刚才给出的演示代号是什么？」。两轮各有自己的 `run_id`，共同的 `session_id` 让第二轮能读到第一轮保存的消息。

## 发两轮消息，再恢复同一条会话

在依赖和模型已配置的 ShoreKeeperCode 仓库根目录执行 `uv run sk`，用 `/new` 打开新聊天。可以用 `Ctrl+P` 先选一个演示项目，也可以在未归属项目的范围进行验证。使用上面的第一轮消息，随后按 `Ctrl+E` 结束会话。按 `Ctrl+O` 找到刚才的聊天，确认仍能看到第一轮。选中后用 `Ctrl+R` 继续，再提交第二轮问题。预期可以在原历史中看到新一轮消息，模型能从历史找回演示代号。若要验证跨守护进程的恢复，在再次打开历史前按指南重启本次使用的守护进程。 [用户指南](../guide/README.md) · [会话恢复集成测试](../../tests/integration/test_s75_tui_resume.py)

```mermaid
sequenceDiagram
    actor User as 用户
    participant TUI as Textual 工作台
    participant Manager as SessionManager
    participant Store as SessionStore
    participant Runner as AgentRunner
    User->>TUI: 发送第一条消息
    TUI->>Manager: session.send_message
    Manager->>Store: 追加用户消息和 run_id
    Manager->>Runner: 执行第一轮
    Runner->>Store: 追加新产生的消息
    User->>TUI: 结束并重新打开历史
    TUI->>Manager: session.get_history 和 session.reopen
    Manager->>Store: 读取同一个 session_id 的记录
    User->>TUI: 发送第二条消息
    TUI->>Manager: session.send_message
    Manager->>Runner: 按同一 session_id 执行第二轮
    Runner->>Store: 读取历史视图及检查点
```

`SessionManager` 在会话锁内检查状态，追加当前用户消息并登记运行标识。`AgentRunner` 从存储读取消息并组装模型输入，结束时保存本轮新增消息。`meta.json` 保存会话状态、项目归属和运行标识，`thread.jsonl` 保存消息，`runs/<run_id>/events.jsonl` 保存该轮事件。结束聊天会保留这些记录，使用继续会话入口可把它恢复为可输入状态。`sk run` 创建的一次性会话保留只读历史。 [会话模型](../../src/shorekeeper/core/session/model.py) · [会话管理](../../src/shorekeeper/core/session/manager.py) · [运行组装](../../src/shorekeeper/core/runner.py)

绑定项目后，`workspace_id` 为会话关联项目，其根目录也用于解析工具的相对路径。如果同一会话已经在运行，第二个请求会得到 `SESSION_BUSY`。打开历史时可以查看仍然有效的审批。窗口断开和主动结束会话是两种不同操作，审批和取消的连接行为见 IPC 专题。 [会话恢复与工具权限](../stages/s7.5.md) · [IPC 与事件](ipc-and-events.md)

## 从完整历史组装模型输入

历史窗口通过 `session.get_history` 读取已保存的消息。模型输入由 `SessionStore.read_messages()` 组装。它先读取全量历史，按已有检查点替换旧消息前缀，去除无法配对的 `tool_use` 和 `tool_result`，并按配置缩短过长的工具结果。默认超过 `8000` 字符时保留前 `4000` 字符。这个字符限制作用于模型输入。历史文件还可用于查看原始存储内容。 [存储实现](../../src/shorekeeper/core/session/store.py) · [上下文预算](../../src/shorekeeper/core/compact/budget.py) · [配置](../../src/shorekeeper/core/config.py)

运行时还会加载用户和项目的 `context.md`、会话笔记和状态。`EvidenceRun` 根据本轮问题和会话的范围授权选择少量记忆，发送请求前复核来源与修订。用 `Ctrl+O` 选中会话后，可查找其已完成轮次或阅读会话笔记。聊天恢复仍从同一会话的消息视图开始。 [上下文模型](../../src/shorekeeper/core/context.py) · [会话来源](../../src/shorekeeper/core/session/transcripts.py) · [记忆](memory.md) · [检索与引用](rag.md)

## 压缩之后怎样继续

自动压缩的默认 `compaction.auto_threshold` 为 `0.75`，可通过 `SK_COMPACT_THRESHOLD` 覆盖。值为 `0` 时关闭自动压缩。一次工具调用步结束后，若运行继续、模型报告了 `context_pct` 且达到阈值，`AgentLoop` 会尝试压缩用于推理的消息视图。在会话上下文中成功压缩时，它也会保存检查点。运行新增的消息仍由独立的消息列表保存，供历史恢复。 [配置](../../src/shorekeeper/core/config.py) · [自动压缩条件](../../src/shorekeeper/core/loop.py)

在上面的演示聊天中等运行结束，再输入 `/compact 保留演示代号和已完成的步骤`。仍需可用的模型服务。工作台成功时会显示摘要 Token 和估算节省量，随后发送「请根据本会话说出演示代号」可尝试检验摘要是否保留了指定内容。压缩会把重点传给摘要模型，摘要内容取决于模型输出。关闭、繁忙或一次性会话不接受手动压缩。 [手动压缩](../../src/shorekeeper/core/session/manager.py) · [工作台命令](../../src/shorekeeper/tui/app.py)

自动和手动压缩都使用 `compaction_checkpoint.json` 保存摘要消息与 `source_message_count`。下一轮用摘要替换检查点之前的历史前缀，再接上随后追加的原始消息。`thread.jsonl` 保留完整记录，供历史窗口和回溯读取。 [检查点存储](../../src/shorekeeper/core/session/store.py) · [S13.5 压缩修复](../stages/s13.5.md)

## 单独验证恢复和历史保存

在依赖已安装的仓库根目录执行以下检查。预期通过 IPC 会话重启恢复、结束后继续和损坏历史返回错误的检查，并核对压缩后本轮的新消息仍能保存。

```bash
uv run pytest tests/integration/test_s4_session_ipc.py tests/unit/test_s135_fixes.py::test_ac05_tools_permissions_and_compaction -q
```

若要用真实模型验证第一轮与第二轮之间的恢复，可以按[会话恢复集成测试](../../tests/integration/test_s75_tui_resume.py)的条件运行，使用它列出的模型配置。 [会话 IPC 测试](../../tests/integration/test_s4_session_ipc.py) · [压缩回归](../../tests/unit/test_s135_fixes.py)
