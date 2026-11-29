---
title: 系统架构总览
description: 从一次 sk ping 和一次仓库阅读任务理解客户端、守护进程、模型、工具和本地记录的边界。
---

# 系统架构总览

两个终端可以连接同一个 `sk-core`。一个终端提交任务，另一个终端可以检查连接或查看对应的运行记录。要理解两边怎样配合，先看 `sk ping` 能验证哪一段链路，再看读取仓库文件的任务怎样继续走到模型和工具。

## 从一次握手找到进程边界

在 ShoreKeeperCode 仓库根目录执行过 `uv sync` 后，用两个终端确认连接。第一个终端从该目录执行 `uv run sk-core` 并保持运行。第二个终端也在仓库根目录，使用同样的监听地址和端口执行以下命令。如果已经有本次要检查的守护进程在运行，可以直接在第二个终端执行。

```bash
uv run sk ping
```

正常结果以 `pong server=` 开头，随后是服务版本、运行时长和往返延迟。默认连接 `127.0.0.1:7437`。CLI 将 `core.ping` 编码为一行 JSON-RPC 请求，守护进程处理后返回一行响应，CLI 用 `PongResult` 验证内容。这条命令验证客户端到守护进程的请求和响应。模型是否可用需要通过实际任务验证。 [CLI 入口](../../pyproject.toml) · [Ping 命令](../../src/shorekeeper/cli/commands/ping.py) · [IPC 协议](../../WIRE_PROTOCOL.md)

## 一次任务经过哪些模块

CLI 和 Textual 工作台通过本机 TCP 提交请求并读取事件。`CoreApp` 接收请求，`SessionManager` 管理会话和工作区，`AgentRunner` 组装本次运行所需的上下文、模型和工具，`AgentLoop` 决定何时向模型提交下一步输入。对话记录、运行事件和启用的 Trace 各有自己的用途。

```mermaid
flowchart LR
    User["开发者"] --> Client["sk CLI / Textual 工作台"]
    Client <-->|"JSON-RPC 请求与响应 · NDJSON"| Core["sk-core · CoreApp"]
    Core --> Session["SessionManager"]
    Session --> Runner["AgentRunner"]
    Session --> History["会话存储"]
    Runner --> Loop["AgentLoop"]
    Loop <-->|"消息、工具描述与流式响应"| Model["已配置的模型服务"]
    Loop -->|"工具请求"| Policy["工具校验与权限审批"]
    Policy --> Tools["内置工具 / 子 Agent / 已配置的 MCP"]
    Tools <-->|"授权后的资料与来源"| Knowledge["记忆与知识库"]
    Loop -->|"运行与工具事件"| Bus["本次运行的 EventBus"]
    Bus --> Files["本次运行的 events.jsonl"]
    Bus --> DaemonBus["守护进程的 EventBus"]
    DaemonBus -->|"事件推送"| Client
    DaemonBus --> Trace["守护进程 Trace"]
    Core -->|"IPC 记录"| Trace
    Runner -->|"模型调用记录"| Trace
```

守护进程持有会话锁并管理运行。客户端从同一条连接读取命令响应和主动推送，用请求 ID 配对 RPC 响应，用 `run_id` 等字段区分运行事件。运行事件可由多个已订阅客户端消费，历史回放读取已经保存的事件。 [守护进程](../../src/shorekeeper/core/app.py) · [SocketClient](../../src/shorekeeper/core/transport/socket_client.py) · [双进程集成测试](../../tests/integration/test_s2_dual_process.py)

KamaClaude 的 S0 用一次握手建立进程间契约，S2 再把 Agent 执行迁入守护进程，让两个客户端能订阅同一份运行事件。ShoreKeeperCode 沿用这个进程边界，并通过标识关联会话、项目和子运行。 [阶段沿革](../stages/s15.md)

工作区是另一条边界。工作台中已经绑定项目的会话，将相对文件路径解析到那个项目。`sk run` 创建未绑定项目的一次性会话，读取相对路径时从守护进程的工作目录解析。若已有守护进程从别处启动，切换当前终端目录后执行 `sk run` 仍会连接到原进程。复现一次仓库任务时，从目标仓库启动本次使用的守护进程，或在工作台明确选择项目。 [运行入口](../../src/shorekeeper/core/app.py) · [路径解析](../../src/shorekeeper/core/workspace_paths.py) · [用户指南](../guide/README.md)

## 按手上的问题继续读

| 我想查什么 | 从哪里读 |
| --- | --- |
| 一条命令怎样进入模型循环，工具执行结果怎样回到下一步 | [一次运行如何完成](runtime.md) · [模型接入](llm.md) |
| 工作台怎样发出消息，客户端怎样接收和回放事件 | [IPC 与事件](ipc-and-events.md) · [终端工作台](tui.md) |
| 会话怎样继续，长对话如何保存和压缩 | [会话与上下文](session-and-context.md) |
| 写入为什么被拒绝，如何加载扩展或派发子 Agent | [工具与权限](tools-and-permissions.md) · [扩展机制](extensibility.md) · [多 Agent 协作](multi-agent.md) |
| 项目事实从哪里找回，引用怎样指向原文 | [记忆](memory.md) · [检索与引用](rag.md) · [Dreaming](dreaming.md) |
| 如何从运行标识找到失败环节 | [运行记录与 Trace](observability.md) · [运维手册](../../RUNBOOK.md) |
