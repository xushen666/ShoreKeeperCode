# ShoreKeeperCode

在终端里读懂一个陌生仓库，沿调用链找到要改的代码，再运行相关检查。ShoreKeeperCode 把这些操作放在一次 Agent 会话里。你也可以导入技术资料、保存项目决定，在下一次会话里检索它们。

[![CI](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml/badge.svg)](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml)
![Python 3.12–3.13](https://img.shields.io/badge/Python-3.12%20%7C%203.13-blue)
[![MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[官网](https://xushen666.github.io/ShoreKeeperCode/) · [快速开始](#快速开始) · [用户指南](docs/guide/README.md) · [架构](docs/architecture/README.md) · [扩展开发](docs/development/README.md)

![真实工作台中的文件差异和写入授权](docs/guide/assets/workbench.png)

工作台读出示例项目的 `value.txt`，展示把 `red` 改为 `green` 的差异，等待用户审批。完整的编辑、测试和撤销场景见 [工作台集成测试](tests/integration/test_s17_workbench.py)。

## 从工作台跟到源码

| 场景 | 阅读入口 | 可以观察什么 |
| --- | --- | --- |
| 追加指令、取消任务 | [TCP 通信](src/shorekeeper/core/transport/socket_server.py) · [执行循环](src/shorekeeper/core/loop.py) · [架构](docs/architecture/runtime.md) | 守护进程接收请求，模型和工具事件经 EventBus 回传。多工具回合按调用 ID 匹配结果。 |
| 在新会话继续工作 | [压缩](src/shorekeeper/core/compact/compactor.py) · [检查点](src/shorekeeper/core/session/store.py) · [记忆](src/shorekeeper/core/memory/store.py) | 长对话从摘要和后续消息恢复，个人与项目记忆按授权范围读取。 |
| 查找更新过的资料 | [检索](src/shorekeeper/core/retrieval/hybrid.py) · [失效引用验证](tests/unit/test_s85_rag.py) | FTS5 与 ChromaDB 召回后用 RRF 合并，重新核对活动版本、内容和作用域。 |
| 审核写入、回退修改 | [权限](src/shorekeeper/core/permissions/manager.py) · [文件快照](src/shorekeeper/core/workbench.py) | 仅撤销最近一轮文件工具支持的文本修改，撤销前检查当前内容。Shell 的副作用不在范围内。 |

## 验证记录

在 Windows、Python 3.12 下，固定评测 28/28 通过，单元测试 420 项通过、5 项跳过。另选工作台、权限与工具用例复测，31 项通过，包含一次 DeepSeek 工作台集成测试。各组有重叠。

[检索与摘要实验](scripts/check_retrieval.py)采用 8 份规则、16 个固定问题。以下结果按目标文本在前一条或前三条中出现的次数统计。向量使用 text-embedding-v4，未开启重排。

| 方法 | 首条命中 | 前三条命中 |
| --- | ---: | ---: |
| SQLite FTS5 | 11/16 | 11/16 |
| ChromaDB 向量检索 | 16/16 | 16/16 |
| RRF 融合 | 14/16 | 16/16 |

其中两次融合把首位正确结果移到第二位。这个小样本用于观察排序行为，不能推断线上收益。复现方法和历史导入耗时见 [S17](docs/stages/s17.md) 和 [S16](docs/stages/s16.md)。

## 快速开始

准备 Python 3.12 或 3.13、Git、`uv`，以及一个可用的 Anthropic 或 OpenAI 兼容模型服务。在克隆后的 ShoreKeeperCode 根目录安装依赖并配置模型。

```bash
git clone https://github.com/xushen666/ShoreKeeperCode.git
cd ShoreKeeperCode
uv sync
uv run sk init
uv run sk
```

工作台显示当前目录，默认打开新对话。直接输入「帮我检查这个项目，修复发现的问题并运行相关测试」。首次写入前可以查看文件差异，运行命令时可以核对完整命令。点击「变更」查看或撤销本轮文件写入。下次打开时，点「继续最近」回到上次的对话，或点「项目」切换目录。

安装完成后，在源码根目录运行 `uv run python main.py` 也会进入同一个工作台。DeepSeek 配置示例见 [安装与配置](docs/guide/installation.md)，权限和快捷键见 [工作台与命令](docs/guide/workbench.md)。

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
