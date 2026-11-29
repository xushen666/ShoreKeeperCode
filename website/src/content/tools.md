---
title: 工具与权限
description: 查看内置工具和人工审批规则，选择 CLI 审批模式并配置 MCP 扩展。
---

## 使用工具浏览项目

内置工具可以读取文件、列出目录、搜索文本、尝试写入文件或执行命令。`read_file`、`list_dir`、`glob_files` 和 `grep_search` 适合查看代码结构。`bash` 使用本地子进程执行，隔离边界取决于运行环境，项目自身在工具层应用权限校验。 [内置工具源码](https://github.com/xushen666/ShoreKeeperCode/tree/main/src/shorekeeper/core/tools/builtin)

## 理解拦截和人工审批

权限规则先检查操作参数。内置硬拒绝会拦截访问 `.env`、私钥等凭证文件的操作，也会拦截命中明确禁止规则的 Shell 命令。配置为强制审批的 MCP 写工具，以及命中目录外规则的 Bash 命令，都按权限模式处理。常规放行记录无法跳过强制审批。工作台会显示待审批的工具及其参数。 [权限管理源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/permissions/manager.py) · [工作台与命令](../workbench/)

## 为单次任务选择审批模式

| `--approval-mode` | 行为 |
| --- | --- |
| `deny` | 默认值。按权限规则允许已获准的操作，遇到需确认的操作直接拒绝。 |
| `read-only` | 仅允许受支持的只读工具，适合自动化代码审查。 |
| `interactive` | 在终端显示当前运行的审批请求，可查看参数并作出决定。 |

```sh
uv run sk run --approval-mode read-only "阅读 README.md 和 src/，列出可核实的配置入口"
```

## 扩展 Skills、子 Agent 和 MCP

- **Skills** 可以放在 `.shorekeeper/skills/` 或 `~/.shorekeeper/skills/`。技能 Markdown 的 YAML 元数据包含 `name`、`description`，也可设置 `allowed_tools`。在工作台用 `/<name> [参数]` 调用。 [Skills 加载源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/skills/loader.py)
- **子 Agent** 可使用 `.shorekeeper/agents/` 中的角色定义，为角色指定系统提示、模型、步数和允许使用的工具。 [角色加载源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/agents/loader.py)
- **MCP** 在 `config.toml` 的 `[[mcp.servers]]` 中添加服务配置，支持 `stdio` 和 `tcp`。将需要强制审批的工具名写入 `write_tools`。Web 搜索与浏览器操作由所配置的 MCP 服务提供。 [MCP 配置源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/config.py) · [模型与配置](../models/)
