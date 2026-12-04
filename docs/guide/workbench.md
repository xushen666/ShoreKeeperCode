---
title: "工作台与命令"
description: "用工作台管理项目和会话，按使用场景选择交互或一次性命令。"
---

# 工作台与命令

先完成 [安装与配置](installation.md)。在 ShoreKeeperCode 仓库根目录执行 `uv run sk`。如果已经用 `uv tool install .` 安装，可直接执行 `sk`。`sk tui` 和 `sk-tui` 也进入 Textual 工作台。

## 先选项目，再发消息

1. 按 `Ctrl+P`，登记或选择你要分析的目录。
2. 在项目下新建会话，或按 `Ctrl+O` 选择已有会话。已有未归属会话可以用 `Ctrl+B` 归入项目。
3. 输入「只读检查 README，告诉我程序从哪里启动」。成功时，对话区显示模型回答和实际发生的工具调用。

可以用 `@` 触发文件补全，用 `/` 查看命令和已加载的 Skill。任务和变更随工具事件更新。详细呈现方式见 [终端工作台架构](../architecture/tui.md)。

主对话默认按任务完成情况结束，可以在运行中按 `Ctrl+X` 中断，在同一会话补充指示后继续。旧配置若包含 `[agent]` 下的 `max_steps = 20`，这项设置仍然生效。如需使用新的默认行为，从原配置删除这一行，并重启守护进程。另有 `SK_MAX_STEPS` 环境变量时，以环境变量为准。

| 操作 | 快捷键或命令 |
| --- | --- |
| 项目列表、绑定当前会话 | `Ctrl+P`、`Ctrl+B` |
| 打开会话列表、创建会话 | `Ctrl+O`、`/new` |
| 查找已完成轮次或查看会话笔记 | 在 `Ctrl+O` 中选定会话。用 `/notes` 打开当前会话笔记 |
| 结束当前会话、继续已结束的会话 | `Ctrl+E`、`Ctrl+R` |
| 请求取消当前运行 | `Ctrl+X` |
| 管理记忆、导入资料或审核后台变更 | `Ctrl+K` 或 `/knowledge`，进入 Memory、RAG 或 Dreaming |
| 压缩当前上下文 | `/compact`，可附一段希望保留的重点 |
| 复制回答、退出工作台 | `Ctrl+Y`、`Ctrl+Q` |

## 何时用命令行

| 命令 | 场景 |
| --- | --- |
| `uv run sk chat` | 多轮终端对话。收到审批时按提示用 `y/a/n/d`，分别允许一次、始终允许、拒绝一次和始终拒绝。 |
| `uv run sk run "任务" --approval-mode read-only` | 脚本中的单次只读任务。运行从后台的工作目录解析相对路径。 |
| `uv run sk core status` 或 `uv run sk ping` | 查看后台监听状态，或验证 JSON-RPC 是否能响应。 |
| `uv run sk tui --replay RUN_ID` | 回看已保存的运行事件。用实际运行 ID 替换示例值。 |

要继续之前的上下文，选择同一个聊天会话。一次性运行可以查看历史，继续对话时建立聊天会话。 [会话与知识库](sessions-and-knowledge.md) · [权限与数据](permissions.md)
