---
title: 工作台与命令
description: 在终端发起任务、恢复会话、查看工具审批，并用 CLI 执行单次只读任务。
---

## 打开终端工作台

完成安装和模型配置后，在 ShoreKeeperCode 仓库运行 `uv run sk`。如果已全局安装，可以在要处理的项目目录运行 `sk`。工作台会连接 `sk-core`，本机默认端口未运行守护进程时会尝试启动它。输入具体任务，例如「根据 README 和源码说明 CLI 的入口」。在对话流中可以查看工具动作、任务进度和模型用量。 [快速开始](../../quickstart/) · [工作台源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/tui/app.py)

## 管理项目和会话

| 操作 | 快捷键或命令 |
| --- | --- |
| 选择或登记项目 | `Ctrl+P` |
| 将当前会话归入项目 | `Ctrl+B` |
| 浏览当前范围内的会话 | `Ctrl+O` 或 `/resume` |
| 新建会话 | `/new` |
| 结束或继续当前会话 | `Ctrl+E` 或 `Ctrl+R` |
| 查看可用的斜杠命令 | `/help` |

## 查看工具动作和审批

工具需要审批时，查看操作名称和参数，再选择放行或拒绝。按 `F4` 可以聚焦审批控件。按 `Ctrl+K` 或输入 `/knowledge` 可以查看当前会话使用的记忆范围。 [工具与权限](../tools/) · [记忆与知识库](../knowledge/)

## 在 CLI 与脚本中运行

多轮终端对话可用 `uv run sk chat`。需要交互审批时，在终端工作台查看并处理审批请求。若要在脚本或 CI 中执行一次只读审查，可以用以下命令。

```sh
uv run sk run --approval-mode read-only "检查 src/ 目录，说明命令行入口与主要模块"
```

`sk run` 会输出本次运行标识。需要排查异常时，可以用该标识查找 Trace。 [架构与排障](../operations/) · [CLI 命令源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/cli/main.py) · [只读审查工作流](https://github.com/xushen666/ShoreKeeperCode/blob/main/.github/workflows/agent-review.yml)
