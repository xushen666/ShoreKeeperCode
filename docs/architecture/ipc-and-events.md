---
title: IPC 与事件
description: 从一次事件订阅区分 JSON-RPC 响应、运行事件、历史回放和取消请求。
---

# IPC 与事件

一次 `sk run` 既要拿到运行标识，也要接收模型文本、工具结果和结束状态。它先订阅感兴趣的事件，再提交 `agent.run`。响应和事件可以在同一条连接上交错到达，客户端根据消息的两种外壳分发。

## 一次订阅怎样工作

CLI 和工作台通过本机 TCP 与 `sk-core` 通信，默认端点为 `127.0.0.1:7437`。每帧是一条以换行结束的 JSON，也就是 NDJSON。JSON-RPC 请求带有 `id`、`method` 和 `params`，响应带同一个 `id`。服务端推送使用 `kind: "event"`，实际事件在 `event` 字段中。客户端把响应交给正在等待该请求的调用者，把事件交给已经登记的处理函数。 [协议模型](../../WIRE_PROTOCOL.md) · [SocketClient](../../src/shorekeeper/core/transport/socket_client.py)

```mermaid
sequenceDiagram
    participant CLI as sk run / Textual
    participant Socket as SocketServer
    participant Core as CoreApp
    participant Events as IpcEventBroadcaster
    CLI->>Socket: JSON-RPC event.subscribe
    Socket->>Core: 校验并分发订阅请求
    Core->>Events: 登记 topics 和 scope
    Socket-->>CLI: JSON-RPC 响应含 subscription_id
    CLI->>Socket: JSON-RPC agent.run
    Socket->>Core: 分发运行请求
    Core->>Core: 创建并登记运行任务
    Socket-->>CLI: JSON-RPC 响应含 run_id
    Core->>Events: EventBus 发布运行事件
    Events-->>CLI: kind=event 推送
```

图中列出一条常见路径。守护进程用独立协程处理每条命令，运行事件可能早于 `agent.run` 的响应到达。`sk run` 在取得 `run_id` 前暂存事件，随后选取本次运行及关联子运行。先订阅再发送运行请求，使第一批事件有接收者。 [CLI 订阅](../../src/shorekeeper/cli/commands/run.py) · [服务器分发](../../src/shorekeeper/core/transport/socket_server.py)

## 实时筛选与回放

`event.subscribe` 的 `topics` 用于匹配事件类型。例如 `tool.*` 匹配工具事件。实时推送还按 `scope` 筛选。

| `scope` | 接收范围 |
| --- | --- |
| `global` | 匹配主题的事件。CLI 取得 `run_id` 后继续在本地筛选。 |
| `run:<id>` | 指定运行，以及能从事件归属关系追溯到该运行的子运行。 |
| `session:<id>` | 指定会话的事件，以及能关联到该会话的运行事件。 |

要回放一次运行，订阅请求还可传入 `replay_from_run`。`CoreApp` 从对应的 `events.jsonl` 读取匹配 `topics` 的行，逐条发送历史事件，再登记实时订阅。订阅响应中的 `replayed_count` 记录本次发送的历史事件数。回放依赖已经保存的运行记录。 [订阅与回放](../../src/shorekeeper/core/app.py) · [广播范围](../../src/shorekeeper/core/transport/ipc_broadcaster.py) · [运行记录与 Trace](observability.md)

## 会话与记忆管理

`session.get_history` 保留原有会话恢复入口，`session.search_history` 与 `session.get_notes` 为会话选择界面提供关键词查找和笔记读取。后台按请求中的会话核对实际项目和历史范围。旧的 `knowledge.manage` 历史及笔记操作仍可调用。 [会话命令](../../src/shorekeeper/core/bus/commands.py) · [会话来源](../../src/shorekeeper/core/session/transcripts.py)

`knowledge.manage` 的 `status` 响应通过 `memory_revision=2` 告知新版记忆能力。个人和项目的会话读取授权独立保存，后台自动记忆另用 `configure_automation`。新版界面从状态结果读取两个范围的队列、待审数量及变更游标，通过 `changes` 查看变更，并用 `undo_change` 请求撤销。兼容客户端继续使用原有命令和字段。旧主题可查询归档与来源，创建和发布入口已退役。 [协议模型](../../WIRE_PROTOCOL.md) · [知识管理实现](../../src/shorekeeper/core/knowledge_service.py)

## 审批期间断连或取消

`session.send_message` 的响应会等这一轮完成。服务器继续读取同一连接的其他请求，因此可以在这段时间处理 `permission.respond`。审批请求以 `tool_use_id` 关联。审批过期或已经被处理时，返回的 `status` 为 `expired`。 [审批响应](../../src/shorekeeper/core/app.py) · [工具与权限](tools-and-permissions.md)

连接断开后，`SocketServer` 移除该连接的订阅，客户端的未完成请求收到连接错误。守护进程还会检查该连接关联的会话。如果某个会话已经失去所有关联连接，它会释放该会话的待审批请求，以拒绝一次处理等待中的工具调用。已有其他连接仍关联该会话时，审批可继续由该连接处理。 [服务器断连处理](../../src/shorekeeper/core/transport/socket_server.py) · [会话连接登记](../../src/shorekeeper/core/app.py) · [审批释放](../../src/shorekeeper/core/permissions/manager.py)

主动中断时，工作台用 `Ctrl+X` 发送 `session.cancel`，按会话 ID 查找运行。按单次运行 ID 取消使用 `agent.cancel`。两个命令都在找到仍在执行的任务时请求取消，并释放对应审批。用 `cancelled` 字段和终态事件区分取消请求的反馈与任务最终状态。 [工作台取消](../../src/shorekeeper/tui/app.py) · [取消契约](../../WIRE_PROTOCOL.md)

同一连接上的响应与事件共用服务器写锁。实时事件广播为一次写入的 `drain()` 设置时限，并移除写入失败或超时的订阅，减少慢连接对后续推送的影响。服务器用 `-32602` 表示已知命令的参数验证失败。 [写入与错误响应](../../src/shorekeeper/core/transport/socket_server.py) · [事件推送](../../src/shorekeeper/core/transport/ipc_broadcaster.py)

## 用一次运行验证订阅和回放

在依赖已安装的仓库根目录运行下面的双进程测试。它启动真实守护进程和客户端，预期核实 `agent.run` 返回的 `run_id`、两个客户端同时收到 `run.started`，以及断开后按运行标识回放历史。 [双进程集成测试](../../tests/integration/test_s2_dual_process.py)

```bash
uv run pytest tests/integration/test_s2_dual_process.py -q
```

如果有可用模型和一次已结束的示例运行，按[一次运行如何完成](runtime.md)记录 `[run]` 行中的完整标识。在同一仓库根目录和相同的守护进程配置下执行以下命令，将 `RUN_ID` 替换为记录的标识。预期工作台能呈现保存下来的运行内容。 [终端工作台](tui.md) · [回放入口](../../src/shorekeeper/tui/__main__.py)

```bash
uv run sk tui --replay RUN_ID
```
