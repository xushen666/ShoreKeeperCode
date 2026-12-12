---
title: "工具与权限"
description: "跟踪一次终端工具调用，查看参数校验、权限判定和结果怎样返回模型。"
---

# 工具与权限

给 Agent 一个简单任务，在终端打印 `shorekeeper-demo`。这条命令本身没有文件副作用，但默认的 `bash` 策略仍要求确认。只读模式则会直接拒绝 Shell。观察这两次运行，就能看清模型提出工具请求之后，Core 还要做哪些判断。

## 从工具请求追到执行

```mermaid
flowchart TD
    Request["模型返回 tool_use"] --> Schema["ToolRegistry · 参数模型校验"]
    Schema --> Guard["运行守卫"]
    Guard --> Permission["PermissionManager"]
    Permission -->|"需要确认"| Prompt["permission.requested → 客户端"]
    Prompt -->|"permission.respond"| Permission
    Permission -->|"允许"| Invoke["执行工具"]
    Permission -->|"拒绝 / 超时"| Error["记录失败"]
    Invoke --> Result["工具结果与事件"]
    Error --> Loop["AgentLoop 观察结果"]
    Result --> Loop
```

[`invoke_tool`](../../src/shorekeeper/core/tools/invocation.py) 从注册表解析工具，校验参数，检查重复调用等运行状态，再进入权限管理。模型返回的工具名或参数出错时，当前步骤会收到失败结果。`ToolRegistry` 的工具名单还决定哪些工具会出现在模型请求中。普通工具结果会作为当前步骤的观察传回模型。知识检索证据的编号和使用范围见 [RAG](rag.md)。

## 为什么有些操作直接拒绝

[`PermissionManager`](../../src/shorekeeper/core/permissions/manager.py) 按实际请求叠加限制。工具默认值、项目或用户的允许规则和历史确认都受上层约束。

| 检查 | 看到的结果 |
| --- | --- |
| 命中敏感路径或高危 Shell 规则 | 硬拒绝，旧的允许记录也无法放行。 |
| `sk run --approval-mode read-only` | 工具必须在只读名单范围内，写入、Shell 和强制审批工具被拒绝。 |
| 工具已有长期拒绝 | 直接拒绝。 |
| 目录外风险或 MCP 声明需要审批 | 即使存在一般允许记录也要确认。无交互时该请求会被拒绝。 |
| 普通策略给出 `ASK` | 交互时发送审批事件，超时结束等待。`sk run` 默认模式为 `deny`。 |

在交互客户端确认 `allow_once` 后，等待本次请求的协程继续执行。`always_allow` 和 `always_deny` 会保存到策略文件。强制审批或目录范围不同的请求仍按完整规则重新判断。客户端断开时，Core 会处理挂起审批。细节见 [权限模型](../../src/shorekeeper/core/permissions/policy.py) 和 [IPC 与事件](ipc-and-events.md)。

工作台会在 `session.send_message` 提交权限模式。后台按运行保存模式和文件快照。`permission.requested.grant_scope` 指明可选范围。普通项目文本可以按会话授权自动编辑。Shell 的授权只匹配同一会话内的完整命令，绑定新项目时清除。强制确认的请求只允许本次决定。文件写入在审批前生成差异，提交和撤销前重新比对原始字节。 [文件快照](../../src/shorekeeper/core/workbench.py)

## 看一遍审批

在临时仓库目录运行，前提是已经配置可用模型、`bash` 可用、守护进程在该目录启动。

```bash
uv run sk run "请调用 bash 执行 printf shorekeeper-demo，仅打印这一行" --approval-mode interactive
```

当模型请求 Shell 时，核对命令后选 `y`，预期在工具结果中看到 `shorekeeper-demo`。新会话重复运行并选 `n`，预期显示工具被拒绝。使用 `--approval-mode read-only` 再运行时，Shell 受到只读策略限制。模型可能选择直接回答，这种情况下没有发出工具请求，不能据此判定审批是否通过。

在仓库根目录运行以下检查，可以复核实际审批分支和 S13.5 的策略调整。

```bash
uv run pytest tests/integration/test_s5_permission_flow.py tests/unit/test_s135_fixes.py -q
```

[审批集成测试](../../tests/integration/test_s5_permission_flow.py) 使用确定性的模型输入，执行实际的权限判断和工具分支。运行时只重试可恢复故障，确定性的参数错误和权限拒绝不会靠重复执行解决。Shell 在本地子进程运行，静态规则有边界。面向用户的配置和数据说明见 [权限与数据](../guide/permissions.md)。
