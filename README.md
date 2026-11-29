# ShoreKeeperCode

在终端里读懂一个陌生仓库，沿调用链找到要改的代码，再运行相关检查。ShoreKeeperCode 把这些操作放在一次 Agent 会话里。你也可以导入技术资料、保存项目决定，在下一次会话里检索它们。

[![CI](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml/badge.svg)](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml)
![Python 3.12–3.13](https://img.shields.io/badge/Python-3.12%20%7C%203.13-blue)
[![MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[官网](https://xushen666.github.io/ShoreKeeperCode/) · [快速开始](#快速开始) · [用户指南](docs/guide/README.md) · [架构](docs/architecture/README.md) · [扩展开发](docs/development/README.md)

[![工作台中登记项目、导入资料并查看来源](docs/design/prototypes/s14/assets/runtime-still.png)](docs/design/prototypes/s14/assets/runtime.gif)

点击图像查看工作台实录。实录从登记仓库开始，接着创建会话、导入 README 并查看资料。

## 快速开始

准备 Python 3.12 或 3.13、Git、`uv`，以及一个可用的 Anthropic 或 OpenAI 兼容模型服务。在克隆后的 ShoreKeeperCode 根目录安装依赖并配置模型。

```bash
git clone https://github.com/xushen666/ShoreKeeperCode.git
cd ShoreKeeperCode
uv sync
uv run sk init
```

在同一目录发起一次只读任务。`sk run` 会复用已运行的守护进程，相对路径由守护进程解析。本例需要从当前目录启动的守护进程。本机已有从其他目录启动的守护进程时，可以使用下方的工作台步骤明确选中项目，或按安装指南为本次运行单独指定监听端口。

```bash
uv run sk run "只读取 README.md 和 pyproject.toml，说明项目的命令入口和对应文件" --approval-mode read-only
```

成功时，终端会显示运行标识和 Agent 的回答。你可以核对回答列出的 `sk`、`sk-core`、`sk-tui` 入口是否与 `pyproject.toml` 一致。只读模式限制写入和 Shell 操作。配置文件位置、模型服务示例和守护进程检查见 [安装与配置](docs/guide/installation.md)。

### 在工作台继续

```bash
uv run sk
```

按 `Ctrl+P` 登记并选择仓库，在项目下打开或创建会话。已有未归属会话可按 `Ctrl+B` 绑定项目。输入任务后，在对话区查看工具记录。需要执行写入时，先阅读审批项里的路径和参数，再按当前任务决定是否允许。

## 从一个任务展开

| 你想做的事 | 可以怎样开始 |
| --- | --- |
| 读代码、定位故障并实施改动 | 要求 Agent 找到入口和相关测试。需要写文件或执行受控命令时，在工作台审阅工具参数。 [工作台与命令](docs/guide/workbench.md) |
| 查找先前的项目决定 | 用 `Ctrl+K` 或 `/knowledge` 导入一份 Markdown 资料并查看读取范围。问一个只有该资料能回答的问题，在结果里打开可用的 `[E1]` 引用。 [会话与知识库](docs/guide/sessions-and-knowledge.md) |
| 把复杂任务交给不同角色 | 输入 `/orchestrate` 和任务目标。Skill 引导模型按需要调用 `planner`、`executor`、`reviewer`，实际过程可在工作台查看。 [多 Agent 协作](docs/architecture/multi-agent.md) |
| 看清一次失败发生在哪里 | 从输出找到运行标识，用 `sk trace RUN_ID --summary` 检查耗时、故障层和用量。 [排查运行问题](docs/guide/troubleshooting.md) |

Dreaming 可以在已启用的项目中生成待审核记忆建议。配置外部模型、Embedding、Rerank 或 MCP 服务时，服务可能接收对应的请求数据。访问范围、索引请求和工具审批各有控制入口。 [权限与数据](docs/guide/permissions.md)

## 一次运行经过哪些模块

```mermaid
flowchart LR
    Client["sk CLI / Textual TUI"] <-->|"本机 TCP · NDJSON / JSON-RPC"| Core["sk-core"]
    Core --> Session["SessionManager"]
    Session --> Runner["AgentRunner / AgentLoop"]
    Runner <-->|"消息与工具请求"| Model["Anthropic / OpenAI 兼容模型"]
    Runner --> Gate["工具校验与审批"]
    Gate --> Tools["内置工具 / 检索 / MCP / 子 Agent"]
    Runner --> Events["EventBus 与运行记录"]
    Events --> Core
```

`sk-core` 负责接收请求、维护会话和推送事件。`AgentRunner` 准备上下文、模型和工具。`AgentLoop` 把工具结果交回模型，决定是否继续。客户端断开连接、运行取消和会话恢复各有独立的处理路径。 [架构总览](docs/architecture/overview.md) · [沿一次运行读源码](docs/architecture/runtime.md) · [IPC 契约](WIRE_PROTOCOL.md)

## 文档与开发

- [用户指南](docs/guide/README.md)覆盖安装配置、CLI 和 TUI、会话、知识库、权限操作与排障。守护进程和 Docker 运维见[运维手册](RUNBOOK.md)。
- [技术架构](docs/architecture/README.md)从运行入口展开到会话、上下文、记忆、RAG、模型、子 Agent 与 Trace。
- [扩展开发](docs/development/README.md)包含开发检查与工具、Skill、子 Agent 和 MCP 的示例。
- [改造路线](docs/roadmap.md)、[S13.5 验收](docs/stages/s13.5.md#52-全量门禁验证结果)、[S14 官网](docs/stages/s14.md)与[S15 文档维护](docs/stages/s15.md)记录阶段进展。S9 的定时和文件事件任务仍处于设计阶段。

项目处于 Beta 阶段。提交修改前请阅读[开发约定](AGENTS.md)。在仓库根目录运行 `make verify`，或按照 [Makefile](Makefile) 逐项检查。问题报告可以附上运行平台、模型协议、复现步骤和脱敏后的 Trace 摘要。 [问题反馈](https://github.com/xushen666/ShoreKeeperCode/issues)

## 致谢与许可证

本项目基于程序员 Carl 的 [KamaClaude](https://github.com/youngyangyang04/KamaClaude) 扩展。守护进程、事件驱动、工具审批、会话和扩展机制沿用原项目的设计，ShoreKeeperCode 在此基础上实现和维护模型适配、记忆、知识库及新的终端工作台。记忆相关参考见 [S8.5 阶段记录](docs/stages/s8.5.md#参考资料与源码定位)。

项目采用 [MIT 许可证](LICENSE)，保留 `Copyright (c) 2026 程序员Carl` 与 `Copyright (c) 2026 xushen666`。
