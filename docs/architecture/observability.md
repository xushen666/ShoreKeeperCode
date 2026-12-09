---
title: "运行事件、日志与 Trace"
description: "用一次运行的 ID 找到模型、工具和客户端活动，并按故障层缩小排查范围。"
---

# 运行事件、日志与 Trace

一条仓库分析请求没有给出预期结果时，可以先看终端中的最后一个事件，再用完整的 `run_id` 查模型请求、工具结果和结束状态。日志、每轮事件文件和守护进程 Trace 记录不同的数据。

## 一次运行留下的记录

```mermaid
flowchart TD
    Client["CLI / TUI"] <-->|"JSON-RPC"| Socket["SocketServer"]
    Socket -->|"命令和响应摘要"| Trace["TraceWriter：守护进程时间线"]
    Socket --> Session["CoreApp / SessionManager"]
    Session --> Runner["AgentRunner"]
    Runner --> Loop["AgentLoop"]
    Loop -->|"运行、模型、工具和审批事件"| Bus["EventBus"]
    Bus --> RunFile["EventWriter：每轮 events.jsonl"]
    Bus --> IPC["IpcEventBroadcaster"]
    IPC -->|"实时事件"| Client
    Bus -->|"核心事件和故障标签"| Trace
    Loop --> Model["TracingProvider"]
    Model <-->|"模型请求和响应"| Provider["模型服务"]
    Model --> Trace
    RunFile -->|"按运行 ID 回放"| Socket
```

| 记录 | 常用位置和用途 |
| --- | --- |
| 进程日志 | 默认 `~/.shorekeeper/logs/core.log`。查看守护进程启动、运行错误和服务连接信息。自动启动阶段的输出写入同一日志目录下的 `daemon-boot.log`。 |
| 运行事件 | 会话轮次默认写入 `~/.shorekeeper/sessions/<session_id>/runs/<run_id>/events.jsonl`，记录该轮步骤、工具、模型输出和结束状态。标记为临时的事件不写入。 |
| 守护进程 Trace | 默认 `~/.shorekeeper/traces/daemon.jsonl`。按 JSON 行记录 IPC、核心事件和模型调用，供 `sk trace` 查询。 |

`TraceWriter` 用队列接收记录，后台任务按顺序追加到 Trace 文件。`CoreApp` 订阅事件并添加故障标签，`TracingProvider` 记录完整调用的开始、响应或错误和耗时。重试发生在底层适配器内部，可结合进程日志连续查看相关记录。 [进程日志](../../src/shorekeeper/core/logging_setup.py#L30) · [运行事件](../../src/shorekeeper/core/events/writer.py#L14) · [Trace 写入](../../src/shorekeeper/core/trace/writer.py#L13) · [事件标签](../../src/shorekeeper/core/app.py#L132) · [模型追踪](../../src/shorekeeper/core/trace/provider.py#L44)

## 区分记录层和故障层

`layer` 表示记录进入时间线的位置。它有三个值，`ipc` 记录客户端命令、响应和推送，`event` 记录核心事件，`llm` 记录模型调用。方向字段区分客户端到 Core、Core 到客户端、Core 内部、Core 到模型和模型到 Core。`run_id`、步骤和客户端标识在对应记录拥有这些信息时填入。 [TraceRecord](../../src/shorekeeper/core/trace/record.py#L43)

| `fault_layer` | 目前用于定位的信号 |
| --- | --- |
| `prompt` | 失败原因提到提示词或注入。 |
| `retrieval` | 指定知识或记忆检索工具报出索引或 API 错误，或运行失败原因指向检索。 |
| `tool` | 工具调用失败、权限拒绝或参数格式错误等。 |
| `model` | 运行失败原因指向模型调用、最大运行步数、超时或引用。 |
| `state` | 运行失败原因指向会话、修订或状态，或没有命中更具体的运行失败标签。 |

故障层根据事件类型和错误字段判断。一次工具失败可能在后续回合得到处理，仍可出现在成功运行的 Trace 中。结合第一次带标签的事件、后续模型响应和 `run.finished` 判断任务结果。`--summary` 汇总命中过滤条件的记录，报告首次故障层、工具计数、token、估算费用及延迟之和。延迟之和可包含多条调用及事件。 [故障分类](../../src/shorekeeper/core/trace/record.py#L11) · [汇总字段](../../src/shorekeeper/cli/commands/trace.py#L140)

## 查一次运行的时间线

在 ShoreKeeperCode 仓库根目录完成[模型工具回合示例](llm.md#验证真实模型和工具往返)，需要守护进程开启 Trace，且客户端读取同一 `trace.file`。将命令中的 `RUN_ID` 替换为运行输出中 `[run]` 后的完整 ID。

```bash
uv run sk trace RUN_ID --summary
uv run sk trace RUN_ID --layer llm
uv run sk tui --replay RUN_ID
```

预期可以看到摘要 JSON、模型调用和响应，以及 TUI 回放的历史事件。回放只读取事件文件。`sk trace RUN_ID` 按完整 ID 匹配，查看子运行需使用自己的 ID。查看不带运行 ID 的 IPC 命令或响应时，用 `uv run sk trace --layer ipc`，以请求标识和时间戳定位。 [单次运行输出](../../src/shorekeeper/cli/commands/run.py#L39) · [Trace 过滤](../../src/shorekeeper/cli/commands/trace.py#L24) · [回放](../../src/shorekeeper/core/app.py#L404)

## 控制 Trace 的保存范围

默认 Trace 启用，并保存模型请求正文及响应中的文本和工具调用。可在守护进程启动时设置 `SK_TRACE_INCLUDE_LLM_PAYLOAD=0`，令模型调用记录改存消息数、工具数、停止原因、耗时和用量。独立的 IPC、事件、会话历史及错误内容仍按各自规则记录。需要禁用该守护进程 Trace 时，设置 `SK_TRACE_ENABLED=0`。以上配置在重启后生效，提交问题前应先检查日志和原始 Trace 中的内容。 [Trace 配置](../../src/shorekeeper/core/config.py#L44) · [模型追踪字段](../../src/shorekeeper/core/trace/provider.py#L44) · [IPC 日志字段](../../src/shorekeeper/core/transport/socket_server.py#L183)

资料和长期记忆的检索原文只进入本轮模型请求。Trace 保存注入之前的消息，检索工具结果保留引用信息。模型内部推理和签名从 Trace 排除。模型收到资料后，随后生成的内部推理仍随工具结果在本轮内回传，写入会话历史时只保存可见消息和工具调用。用户直接输入的内容和模型公开答复仍按 Trace 设置记录。 [证据组装](../../src/shorekeeper/core/evidence.py) · [运行循环](../../src/shorekeeper/core/loop.py)

在仓库根目录运行下列测试。需要已用 `uv sync` 安装依赖。预期通过，覆盖 Trace 写盘、顺序、后台提交及重启后追加，无需连接模型。

```bash
uv run pytest tests/unit/test_trace_writer.py -q
```

[写盘测试](../../tests/unit/test_trace_writer.py) · [摘要回归](../../tests/unit/test_s135_fixes.py#L333) · [S12 评测与追踪](../stages/s12.md)
