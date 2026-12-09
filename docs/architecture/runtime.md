---
title: 一次运行如何完成
description: 沿 sk run 追踪守护进程、一次性会话、模型循环、工具结果和结束事件。
---

# 一次运行如何完成

让 ShoreKeeperCode 读取 `README.md` 和 `pyproject.toml`，根据文件内容说明项目有哪些命令入口。终端会先显示 `[run]` 和运行标识。模型选择读取文件时会出现 `[tool]` 记录。任务结束时可以根据同一个运行标识查看 Trace，核对哪些工具参与了结果。

## 在目标仓库发起只读任务

在 ShoreKeeperCode 仓库根目录完成 `uv sync` 和模型配置。确认本次连接的 `sk-core` 从该目录启动。没有守护进程在监听时，`sk run` 会尝试从当前目录启动一个。若已经有另一个项目的守护进程，请按[用户指南](../guide/README.md)使用独立监听端口，或用工作台打开目标项目再发起任务。

自动启动按监听地址保存 PID 和进程创建时间。重复启动在文件锁内核对进程身份。身份匹配时等待原实例，记录失效时启动新实例。 [启动与停止实现](../../src/shorekeeper/cli/commands/core.py)

```bash
uv run sk run "只读取 README.md 和 pyproject.toml，说明项目的命令入口并列出依据文件。" --approval-mode read-only
```

成功时，终端给出有文件依据的入口说明和运行结束状态。`read-only` 模式在服务端限制会话可执行的操作。提示词请模型只读这两个文件，实际读取范围可在工具记录中核对。 [运行命令](../../src/shorekeeper/cli/commands/run.py) · [权限管理](../../src/shorekeeper/core/permissions/manager.py)

## 请求怎样到达 AgentLoop

```mermaid
sequenceDiagram
    actor User as 用户
    participant CLI as sk run
    participant Core as sk-core
    participant Session as SessionManager
    participant Runner as AgentRunner / AgentLoop
    participant Model as 模型服务
    participant Tool as 权限与文件工具
    User->>CLI: 提交只读仓库任务
    CLI->>Core: event.subscribe
    CLI->>Core: agent.run
    Core->>Session: 创建一次性会话并安排执行
    Core-->>CLI: 返回 run_id
    Session->>Runner: 传入目标、会话与运行标识
    Runner->>Model: 发送消息和工具描述
    Model-->>Runner: 请求 read_file
    Runner->>Tool: 校验参数和权限后读取
    Tool-->>Runner: 返回工具结果
    Runner->>Model: 将工具结果送回下一步
    Model-->>Runner: 返回答复
    Runner-->>Core: 发布运行结束事件
    Core-->>CLI: 推送运行结束事件
```

1. `sk run` 确认守护进程可用，先发 `event.subscribe`，再发 `agent.run`。守护进程返回 `run_id` 与第一批运行事件的顺序受异步调度影响。CLI 在取得 `run_id` 前暂存事件，随后筛选本次运行及关联子运行。 [CLI 订阅和事件处理](../../src/shorekeeper/cli/commands/run.py)
2. `CoreApp` 验证运行参数，创建 `one_shot` 会话并把任务交给 `SessionManager`。这条 IPC 请求只携带目标和审批模式。一次性会话的相对路径由文件工具按守护进程的工作目录解析。项目会话使用已登记工作区，`SessionManager` 会把工作区根目录传给 `AgentRunner`。 [命令契约](../../WIRE_PROTOCOL.md) · [守护进程](../../src/shorekeeper/core/app.py) · [会话管理](../../src/shorekeeper/core/session/manager.py)
3. `AgentRunner.run_and_capture()` 加载会话历史、可用的背景信息和记忆，建立 `ExecutionContext`，组装本次运行的工具，并创建任务清单和事件文件。`AgentLoop` 每步将当前消息和工具描述一起发给所配置的模型。 [运行组装](../../src/shorekeeper/core/runner.py) · [AgentLoop](../../src/shorekeeper/core/loop.py) · [会话与上下文](session-and-context.md) · [模型接入](llm.md)

## 文件内容怎样回到模型

模型返回工具请求时，`AgentLoop` 先把模型的消息记入当前上下文。`invoke_tool()` 查找工具，验证输入参数并判断权限，允许时才调用工具。成功的文件内容和可返回的失败结果都会作为 `tool_result` 追加到后续模型输入。保留工具调用的 ID，模型就能知道每条结果对应哪次请求。 [工具调用](../../src/shorekeeper/core/tools/invocation.py) · [上下文模型](../../src/shorekeeper/core/context.py) · [工具与权限](tools-and-permissions.md)

模型结束回答时，有关知识证据会按条件进入引用核验。一次运行还可能因模型错误、达到步数上限、超时或取消而结束。工具受拒绝时，运行循环收到失败结果，模型可以改变后续操作或说明为何无法完成。连续四个调用都失败、没有结果或重复得到近期同一调用的结果时，模型只能用已有证据作一次阶段答复，运行以 `no_progress` 结束。新的工具结果会清除无进展计数，长任务可以继续。启用了 Trace 时，可以用运行标识定位相应事件及故障。 [AgentLoop](../../src/shorekeeper/core/loop.py) · [工具守卫](../../src/shorekeeper/core/tools/guard.py) · [检索与引用](rag.md) · [运行记录与 Trace](observability.md)

## 任务清单怎样参与复杂任务

系统提示会引导模型在复杂任务中使用 `task_create` 和 `task_update`。`TaskManager` 将任务条目分别保存到本次运行的 `.tasks/` 目录。创建条目时会检查依赖 ID 是否存在，完成某项任务时会从其他条目的 `blocked_by` 中移除该 ID。`blocked_by` 供模型查看待完成的依赖，任务执行顺序由模型选择。配置允许时，子 Agent 可以共享父运行的任务清单，回收结果后再由主 Agent 决定下一步。 [任务数据](../../src/shorekeeper/core/task/manager.py) · [子 Agent 工具](../../src/shorekeeper/core/subagent/tool.py) · [多 Agent 协作](multi-agent.md)

本示例使用 `read-only`，任务工具只允许执行 `task_list` 和 `task_get`。要单独核对创建条目和解除依赖的行为，在依赖已安装的仓库根目录运行下面的测试。测试使用临时目录，无须模型凭证，预期全部通过。 [任务管理测试](../../tests/unit/test_task_manager.py)

```bash
uv run pytest tests/unit/test_task_manager.py -q
```

## 用运行标识核对结果

如果守护进程启用了 Trace，在相同配置下从仓库根目录执行以下命令，把 `RUN_ID` 换成 `[run]` 行中的完整值。预期看到工具调用次数、耗时、Token 数和估算费用。Trace 识别到故障时，摘要还会显示相应的层级。 [Trace 命令](../../src/shorekeeper/cli/commands/trace.py)

```bash
uv run sk trace RUN_ID --summary
```

按运行保存的 `events.jsonl` 供历史回放。Trace 则可以把 IPC、运行事件和模型调用串到同一时间线上。两者按 `run_id` 关联。双进程集成测试还验证了 `agent.run` 返回的标识与 `run.started` 一致，以及断开连接后能回放已保存的事件。 [IPC 与事件](ipc-and-events.md) · [双进程集成测试](../../tests/integration/test_s2_dual_process.py)
