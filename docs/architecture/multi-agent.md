---
title: 多 Agent 协作
description: 从一次只读仓库核查追踪子 Agent 分工、共享任务、结果回传与运行终止。
---

# 多 Agent 协作

想确认一个项目的配置从哪里读入、各项设置谁覆盖谁，可以把「定位入口」「追踪加载顺序」「独立复核」分开。这样可以用代码核对执行者的判断，也能从任务清单看到还有哪一步未完成。

## 试一次只读分工

已安装依赖并配置可用模型后，在 ShoreKeeperCode 仓库根目录运行 `uv run sk`。在工作台按 `Ctrl+P` 登记并选择这个仓库，打开新会话，再发送下列文本。默认内建配置提供 `planner`、`executor`、`reviewer`，若你为同名角色或 Skill 配置了覆盖版本，实际行为以其配置为准。

```text
/orchestrate 只读核查本仓库的配置加载。请让 planner 拆分任务，executor 查明 uv run sk 启动工作台及守护进程读取配置的入口，并列出环境变量、项目配置和用户配置的覆盖顺序，再由 reviewer 独立核对。仅用文件读取和搜索获取源码证据，给出相对路径与行号。允许更新本轮任务清单。不要编辑仓库文件或执行 Shell 命令。
```

「只读」在此限制的是仓库操作，工作台仍保存会话、运行记录和任务清单。示例用提示词限制本轮操作，`executor` 的默认工具范围仍包含修改和运行命令的能力，遇到相应审批应拒绝。`sk run --approval-mode read-only` 使用固定的只读工具名单，其中没有 `spawn_agent`，适合单 Agent 的只读核查。 [CLI 只读策略](../../src/shorekeeper/core/permissions/manager.py#L40)

工作台应显示 `/orchestrate` 已触发。模型按要求发起派生时，主对话区会显示子 Agent 区块，任务面板随任务工具的调用结果更新。最终答复应给出加载顺序、源码位置和复核结论。若模型自行完成、缺少某个角色的产出或只给出无法复核的结论，应按实际事件判断本次执行覆盖了哪些步骤。 [内建 Skill](../../src/shorekeeper/core/skills/builtin/orchestrate.md) · [工作台事件处理](../../src/shorekeeper/tui/app.py#L1880)

## 一次派生如何经过会话、工具和事件

```mermaid
flowchart TD
    TUI["工作台发送 /orchestrate"] -->|"session.send_message"| Session["SessionManager 展开 Skill"]
    Session -->|"目标、提示词和工具名单"| Parent["AgentRunner 与主 AgentLoop"]
    Parent -->|"spawn_agent"| Spawn["角色、工具、步数和并发限制"]
    Spawn --> Child["子 ExecutionContext 与 AgentLoop"]
    Parent -->|"任务工具"| Tasks["同一轮的 TaskManager"]
    Child -->|"角色获准的任务工具"| Tasks
    Child -->|"前台工具结果或后台完成状态"| Result["spawn_agent 或 agent_result"]
    Result --> Parent
    Child -->|"子运行事件"| Bus["父 EventBus 与 IPC 广播"]
    Bus -->|"按 run_id 和 parent_run_id 归属"| TUI
```

1. `SessionManager.prepare_message()` 查找 `orchestrate`，将斜杠后的文字填入 `$ARGUMENTS`。运行时把展开后的正文交给模型，并用 `allowed_tools` 约束主运行的工具注册。传给子 Agent 的原始目标用斜杠后的任务文字，完整的 Skill 正文保留在主运行。 [会话预处理](../../src/shorekeeper/core/session/manager.py#L177) · [Skill 进入运行](../../src/shorekeeper/core/session/manager.py#L281)
2. `SpawnAgentTool` 接收子任务的 `prompt`、`subagent_type` 和描述。调用可附带 `original_goal` 与 `stop_criteria`。当原始目标与子任务提示不同时，运行时将它们分开写入子任务提示，便于检查分工后有没有偏离原任务。每个子运行有独立的 `run_id`、`ExecutionContext`、工具注册表与事件总线。 [派生实现](../../src/shorekeeper/core/subagent/tool.py#L241) · [输入契约](../../src/shorekeeper/core/subagent/contracts.py#L21)
3. 父总线发送带 `run_id`、`parent_run_id` 的 `subagent.started`。子总线将子运行事件转发给父总线，独立的 `events.jsonl` 记录子运行过程。IPC 订阅将事件送到工作台，后者据此归属会话并将子运行内容放进对应的可折叠区块。完成后，父总线接收 `subagent.finished` 和状态。 [子 Agent 事件契约](../../src/shorekeeper/core/bus/events.py#L197) · [广播会话归属](../../src/shorekeeper/core/transport/ipc_broadcaster.py#L62) · [工作台事件归属](../../src/shorekeeper/tui/app.py#L1858)

## 角色权限和共享任务清单

| 默认角色 | 此示例中的工作 | 运行时开放的工具 |
| --- | --- | --- |
| `planner` | 写出待核对的入口、配置来源和验收条件。 | 文件读取和搜索，`task_create`、`task_update`。 |
| `executor` | 按计划读代码，记录来源和结论，更新任务状态。 | 文件读取、搜索与写入，`bash`，`task_update`、`task_list`。修改类工具仍受审批策略约束。 |
| `reviewer` | 自己读取关键实现，检查加载顺序和路径引用，指出阻断问题。 | 文件读取和搜索，`task_list`、`task_get`。 |

角色文件是 TOML，项目配置、用户配置、内建设定依次查找。默认三种角色继承主运行的模型和提供者，分别设定 8、15、8 步上限，并受父运行最大步数约束。`allowed_tools` 与 `disallowed_tools` 限制子运行可见的工具。已注册的调用仍由当前会话的权限规则处理。默认三个角色都禁止再派生子 Agent。 [角色加载器](../../src/shorekeeper/core/agents/loader.py) · [内建角色](../../src/shorekeeper/core/agents/builtin) · [子运行工具注册](../../src/shorekeeper/core/subagent/tool.py#L451)

`AgentRunner` 在父运行目录下建立 `.tasks`，将同一个 `TaskManager` 交给父子运行中的任务工具。`task_create` 分配任务编号并保存 `task_<id>.json`。任务按 `pending`、`in_progress`、`completed` 更新。标记完成时，`TaskManager` 会从其他任务的 `blocked_by` 中删除该编号。共享清单让不同角色读写同一套状态，实际派生顺序仍由执行路径决定。 [共享管理器的创建](../../src/shorekeeper/core/runner.py#L239) · [任务保存与依赖](../../src/shorekeeper/core/task/manager.py)

## 结果和证据怎样返回

前台派生等待子运行完成，将截断后的文本作为工具结果交给主 Agent。后台派生立即返回 `run_id`，主 Agent 可用 `agent_result` 查询，也可以传入 `wait=true` 和一个或多个运行标识进行有界等待。等待超时只结束本次等待，后台运行在主运行退出时统一清理。子运行聊天上下文独立，主 Agent 通过工具结果和共享任务状态继续工作。 [前后台派生与结果查询](../../src/shorekeeper/core/subagent/tool.py) · [结果截断](../../src/shorekeeper/core/subagent/contracts.py#L134)

示例中的代码证据是子 Agent 读到的文件及其行号，需要用原文件复核。知识库证据走另一条路径。角色设置 `include_knowledge`、父运行已获知识访问授权且角色工具名单允许时，子运行可注册只读知识工具。当前会话路径为子运行创建独立 `EvidenceRun`，结束时将仍可解析的引用来源合并到父运行。父运行使用自己的证据编号和引用校验，引用编号以最终答复提供的来源为准。 [知识工具注册](../../src/shorekeeper/core/subagent/tool.py#L451) · [证据合并](../../src/shorekeeper/core/evidence.py#L435)

## 提示词编排与代码编排

| 路径 | 分工和停止由谁决定 | 怎样复核 |
| --- | --- | --- |
| 工作台 `/orchestrate` | 主模型遵循 Skill，判断简单任务能否自行完成，为复杂任务建清单、调用角色并处理审查意见。Skill 要求仅返工阻断项，最多返工两轮。实际调用以本次模型行为为准，运行时另有派生和步数限制。 | 查看 `skill.invoked`、工具结果、子运行开始及结束事件，并逐条核对最终答复。 |
| `MultiAgentOrchestrator.run()` | 独立 Python 入口使用 `recommend_execution_mode()` 判定执行方式。默认最多执行两轮审查，达到上限仍有阻断项时返回 `escalated`。每轮若无法解析显式审查结论，只重试 Reviewer 一次；仍无有效结论时返回 `reviewer_invalid_output`。 | 用现有单元测试直接调用该入口，核对放行、失败和到达上限时的输出。 |

`/orchestrate` 的会话入口展开提示词后运行普通 `AgentLoop`。独立编排器还定义了并行侦查路径，调用前需要对应角色处于可用状态。`explorer`、`researcher`、`critic` 的配置仍在源码中，S13.5 只默认启用三种经典角色。独立编排器会解析角色返回的结构化结果。审查文本解析失败时，现有实现将原文放入次要建议并放行，因此工程核查应结合证据和 `checked_artifacts` 判断。 [独立编排器](../../src/shorekeeper/core/subagent/orchestrator.py) · [路由规则](../../src/shorekeeper/core/subagent/router.py) · [S10 设计](../stages/s10.md) · [S13.5 角色与运行修复](../stages/s13.5.md)

## 失败、取消与复核

派生工具先检查角色、嵌套深度和派生总量。默认每轮最多派生 6 个子运行，最多 3 个子运行同时持有执行名额。缺少角色和模型初始化失败会返回工具错误。前台子运行耗尽步数等失败返回确定性错误，工具执行层不会自动重跑同一次派生。 [派生预算](../../src/shorekeeper/core/subagent/contracts.py#L12) · [确定性错误处理](../../src/shorekeeper/core/tools/guard.py#L15)

按 `Ctrl+X` 会请求取消本轮会话运行，Core 同时解除待审批操作。父运行在结束时取消并等待仍在运行的后台子任务，防止任务在用户已经收到结果后继续执行。取消结束的是运行，已经完成的工具操作需要按其自身效果处理。 [取消会话运行](../../src/shorekeeper/core/app.py#L323) · [父运行清理](../../src/shorekeeper/core/runner.py#L399) · [后台任务清理](../../src/shorekeeper/core/subagent/tool.py#L189)

在已同步依赖的仓库根目录运行以下命令，可复查工具调用、角色和任务清单的确定性行为。测试使用受控模型输出检查这些契约，工作台示例需用配置好的模型实际运行，才能核对本次角色选择、源码证据和答复。

```bash
uv run pytest tests/unit/test_spawn_agent_tool.py tests/unit/test_multi_agent_upgrade.py tests/unit/test_agent_profile_loader.py tests/unit/test_task_manager.py -q
```

`test_spawn_agent_tool.py` 覆盖前台结果、后台查询、派生深度与开始事件。`test_multi_agent_upgrade.py` 覆盖目标传递、角色工具范围、批量等待和独立编排器的审查上限。固定评测 `GRD-07` 验证子 Agent 步数耗尽时不会被工具层自动重跑。 [派生测试](../../tests/unit/test_spawn_agent_tool.py) · [编排测试](../../tests/unit/test_multi_agent_upgrade.py) · [任务清单测试](../../tests/unit/test_task_manager.py) · [GRD-07](../../tests/evals/cases.py#L571)
