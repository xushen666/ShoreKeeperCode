---
title: 终端工作台
description: 从选择项目和发出一条消息看 Textual 如何筛选事件、展示工具、恢复会话并处理审批。
---

# 终端工作台

在依赖和模型已配置的 ShoreKeeperCode 仓库根目录执行 `uv run sk`。工作台用启动目录登记或复用项目，查询该项目的会话，默认展示新对话和最近聊天入口。首条消息触发会话创建。工作台通过 `session.send_message` 发送当前模式与消息，通过 `session.control` 补充要求、读取差异和请求撤销。草稿留在客户端，文件快照由后台按会话保留最近一轮。 [工作台操作](../guide/workbench.md)

## 从输入区追到事件

`ShoreKeeperTuiApp` 负责项目和会话选择、输入与展示。它通过 `SocketClient` 连接守护进程，订阅会话、模型、工具和审批等事件。点击历史会话时，工作台读取保存的消息和当前状态。提交消息时，它将 `session_id` 和用户内容发送给守护进程。 [Textual 入口](../../src/shorekeeper/tui/__main__.py) · [工作台实现](../../src/shorekeeper/tui/app.py) · [IPC 与事件](ipc-and-events.md)

```mermaid
flowchart LR
    User["选择项目、打开聊天、提交消息"] --> App["ShoreKeeperTuiApp"]
    App <-->|"IPC 请求、响应和推送"| Core["sk-core"]
    Core --> Session["SessionManager"]
    Session --> Run["本轮 Agent 执行"]
    Run --> Push["模型、工具和审批等事件"]
    Push --> App
    App --> Filter["按会话和父子运行筛选"]
    Filter --> View["对话流、运行状态和侧栏"]
    Filter --> Approval["待审批面板"]
    Approval -->|"提交用户决定"| App
```

工作台订阅全局事件后，在客户端按当前 `session_id` 和关联运行筛选。切到另一条会话时，它重新读取会话快照，更新历史与待审批请求。加载快照期间收到的实时事件先暂存，待会话视图建立后再处理。显示聊天历史与接收模型新消息可以共用同一个会话标识。 [回放与实时路由](../../src/shorekeeper/tui/app.py) · [会话与上下文](session-and-context.md)

## 一次运行怎样显示

| 收到的信息 | 工作台的操作 |
| --- | --- |
| `llm.token` | 在当前模型文字块中增加文本，按运行阶段结束文字块并渲染 Markdown。 |
| 工具开始、成功或失败 | 建立并更新工具块，连续的只读工具可以折叠为一组。任务工具及写入结果也可以更新相应侧栏。 |
| `llm.usage` | 更新用量与上下文进度。 |
| 子 Agent 开始和结果 | 用关联的子运行标识将事件放进对应的子 Agent 区块。 |
| `permission.requested` | 将请求加入当前会话的审批队列，并在可操作时显示参数。 |

侧栏按事件更新同一轮任务的显示。例子中可以收窄终端观察布局切换，已有会话和工具记录可继续从工作台入口访问。 [对话控件](../../src/shorekeeper/tui/widgets.py) · [侧栏实现](../../src/shorekeeper/tui/panels.py) · [工作台集成测试](../../tests/integration/test_s86_tui_workbench.py)

## 会话入口与记忆管理

`Ctrl+K` 打开 Memory、RAG 和 Dreaming。Memory 按范围、类别和状态浏览记忆，RAG 管理导入的资料，Dreaming 展示托管范围、待审核建议和已应用变更。「授权设置」中的会话读取开关分别控制个人和项目，Dreaming 页单独保存自动写入授权。 [记忆界面](../../src/shorekeeper/tui/knowledge.py) · [Dreaming](dreaming.md)

`Ctrl+O` 选中会话后，使用「查找历史」或「会话笔记」查看原始会话内容。`/notes` 直接打开当前会话笔记。侧栏单独显示读取授权、后台状态、队列和待审数量。工作台定期请求当前可见范围的变更游标，提交新变更后显示提示，草稿和焦点仍留在原处。 [工作台实现](../../src/shorekeeper/tui/app.py) · [侧栏实现](../../src/shorekeeper/tui/panels.py)

## 审批、重连和回放

需要审批时，`F4` 将焦点移到审批区。选择决定后，工作台把 `tool_use_id` 和决定发给 `permission.respond`。守护进程返回请求已过期时，工作台移除该请求并更新审批区。长任务中按 `Ctrl+X`，工作台向守护进程发送 `session.cancel`。 [工作台实现](../../src/shorekeeper/tui/app.py) · [工具与权限](tools-and-permissions.md)

断连后，工作台清理旧连接的视图并尝试重连。若上一个会话仍在重连后得到的会话列表中，工作台会尝试打开它。`Ctrl+O` 也可以手动选择要继续查看的历史。用 `sk tui --replay RUN_ID` 打开已保存运行时，工作台请求历史事件并进入回放状态。 [会话与知识库操作](../guide/sessions-and-knowledge.md) · [IPC 与事件](ipc-and-events.md)

## 核对工作台的实际显示

在依赖已安装的仓库根目录执行如下测试。预期验证宽窄布局、连续只读工具的合并与展开、审批正文和输入草稿，以及项目切换和会话归属。

```bash
uv run pytest tests/integration/test_s86_tui_workbench.py tests/integration/test_s8_workspace_tui.py -q
```

这些集成测试通过 Textual Pilot 操作工作台，并核查对应视图和交互状态。 [工作台集成测试](../../tests/integration/test_s86_tui_workbench.py) · [项目切换集成测试](../../tests/integration/test_s8_workspace_tui.py)
