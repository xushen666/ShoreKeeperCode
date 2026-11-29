---
title: 扩展机制
description: 从一次 Skill 调用理解工具注册、角色派发和 MCP 工具怎样进入同一条执行链。
---

# 扩展机制

想让 Agent 每次审阅文档都按固定格式返回，可以用 `/review`。Skill 把既有的审阅要求和本次目标组装进模型输入。模型接下来使用哪些工具，取决于本次注册的工具、Skill 的名单和运行时权限。也可以把其中一项工作交给子 Agent，或者将外部服务提供的工具接入同一条执行链。

## 用一次 Skill 调用追踪提示和工具

在依赖和模型已配置的 ShoreKeeperCode 仓库根目录执行 `uv run sk`，按 `Ctrl+P` 选择该仓库，打开一个聊天后输入以下内容。此示例使用内置 `/review`，如果现有项目或用户配置覆盖了同名 Skill，以该配置为准。

```text
/review 只检查 README.md 中的项目入口说明，给出建议，不修改文件。
```

预期看到针对 `README.md` 的审阅。内置 Skill 要求按「严重」「建议」「可选」组织结果。可以展开工具记录，核对返回内容依据了哪些读取操作。该 Skill 的名单包含 `bash`，具体调用仍要通过当前会话的权限规则。 [内置 review Skill](../../src/shorekeeper/core/skills/builtin/review.md) · [工具与权限](tools-and-permissions.md)

```mermaid
flowchart TD
    User["用户发送 /review 和参数"] --> Session["SessionManager.prepare_message"]
    Session --> Loader["SkillLoader · 加载并渲染提示"]
    Loader --> Runner["AgentRunner · 创建本轮工具注册表"]
    Builtins["Python 内置工具"] --> Runner
    Mcp["McpServerManager · 外部工具"] --> Runner
    Roles["AgentProfileLoader · TOML 角色"] --> Spawn["SpawnAgentTool"]
    Spawn --> Runner
    Runner --> Model["模型按提示发起工具调用"]
    Model --> Check["invoke_tool · 参数和权限检查"]
    Check --> Result["执行工具或返回失败结果"]
    Result --> Model
```

`SkillLoader` 按项目目录、用户目录和内置资源的顺序查找 Markdown，可读取 `name.md` 和 `name/SKILL.md`。`SessionManager` 用用户输入替换 `$ARGUMENTS`，将渲染好的提示与名单交给 `AgentRunner`。省略 `allowed_tools` 时沿用该入口的默认工具范围，显式 `[]` 时该次运行的注册表不提供工具。名单限制可发现和可请求的工具，运行权限检查决定某次调用能否执行。 [Skill 加载器](../../src/shorekeeper/core/skills/loader.py) · [会话准备](../../src/shorekeeper/core/session/manager.py) · [工具注册表](../../src/shorekeeper/core/tools/registry.py) · [Skill 开发指南](../development/skills.md)

## 模型怎样获得其他工具

| 扩展入口 | 注册和执行链路 |
| --- | --- |
| Python 内置工具 | `AgentRunner._build_registry()` 注册 `BaseTool` 实例。模型看到工具名称、描述和参数结构。调用经 `invoke_tool()` 校验，结果作为 `tool_result` 回到当前运行。 [开发内置工具](../development/tools.md) |
| 子 Agent | `SpawnAgentTool` 根据角色 TOML 创建独立上下文和工具注册表。角色可以限制工具、模型和步数。后台派发的结果可用 `agent_result` 回收。 [多 Agent 协作](multi-agent.md) · [子 Agent 开发指南](../development/subagents.md) |
| MCP | 守护进程从 `[[mcp.servers]]` 读取连接配置，使用 `stdio` 或 TCP 完成 `initialize`，通过 `tools/list` 发现工具。注册的 `McpTool` 在执行时用 `tools/call` 请求服务。列入 `write_tools` 的工具触发强制审批规则。 [MCP 开发指南](../development/mcp.md) |

注册的工具只有通过名单及实际调用规则后才可执行。若模型选了不在当前注册表内的名称，调用层会返回失败结果。外部 MCP 服务连接失败时，可在工作台查看已登记服务的连接状态，再检查守护进程日志。 [运行组装](../../src/shorekeeper/core/runner.py) · [调用入口](../../src/shorekeeper/core/tools/invocation.py) · [MCP 管理](../../src/shorekeeper/core/mcp/server.py) · [运维手册](../../RUNBOOK.md)

## 核对名单的行为

在依赖已安装的仓库根目录执行下面的检查。预期验证 Skill 和角色名单配置的解析，以及省略名单、空名单、具名名单和错误配置在调用入口的行为。

```bash
uv run pytest tests/unit/test_skill_loader.py tests/unit/test_agent_profile_loader.py tests/unit/test_tool_allowlists.py -q
```

对应测试记录了各类配置的具体输入及断言，可在添加扩展时用作核对依据。 [Skill 测试](../../tests/unit/test_skill_loader.py) · [角色测试](../../tests/unit/test_agent_profile_loader.py) · [工具名单测试](../../tests/unit/test_tool_allowlists.py)
