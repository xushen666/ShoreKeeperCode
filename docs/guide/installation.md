---
title: "安装与配置"
description: "配置模型、启动守护进程，并在明确的目录中执行首次只读任务。"
---

# 安装与配置

目标是让 Agent 读取当前项目的两个文件，并说清命令入口。准备 Python 3.12 或 3.13、Git、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和一个可用的模型服务。

常规 CI 在 Linux 和 Windows 上分别检查 Python 3.12 与 3.13，并在 macOS 上检查 Python 3.12。实际运行结果见 [CI 记录](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml) 与 [S16 验收](../stages/s16.md)。Windows 上运行 Shell 工具测试前，需要让 Git for Windows 的 Bash 可从 `PATH` 访问。

## 克隆和配置

在你存放项目的目录运行前两条命令。进入克隆的仓库后，运行依赖同步和配置向导。

```bash
git clone https://github.com/xushen666/ShoreKeeperCode.git
cd ShoreKeeperCode
uv sync
uv run sk init
```

`sk init` 默认配置用户目录。若想让向导写入当前仓库的 `.shorekeeper/`，使用 `uv run sk init --local`。在同一目录执行 `uv run sk --version`，可检查命令入口是否安装。要在任意目录直接使用 `sk`，也可以在此运行 `uv tool install .`。

## 选择模型协议

Anthropic 服务使用 `anthropic`。OpenAI、DeepSeek 和支持模型工具调用的 Ollama 端点可选择 `openai_compatible`。本地服务需要先启动并准备好对应模型。向导会根据选择提示填写模型名和端点。以下是 DeepSeek 示例，配置值按自己可用的服务填写。

```dotenv
SK_LLM_PROVIDER=openai_compatible
SK_LLM_DEFAULT_MODEL=deepseek-flash
SK_LLM_BASE_URL=https://api.deepseek.com/v1
SK_LLM_API_KEY=YOUR_API_KEY
```

配置覆盖顺序由低到高为内建值、用户 `~/.shorekeeper/config.toml`、项目 `.shorekeeper/config.toml`、用户 `~/.shorekeeper/.env`、项目 `.shorekeeper/.env`、项目 `.env`、进程环境变量。指定 `SK_CONFIG` 时，其路径替代常规 TOML 搜索。具体配置项可以对照 [示例环境文件](../../.env.example) 和 [配置加载](../../src/shorekeeper/core/config.py)。模型和 MCP 服务在守护进程启动时读取配置，修改后需重新启动对应守护进程。凭证使用环境变量或向导，避免进入 Git 或日志。

## 工作台与模型用量

配置模型后，在源码根目录执行 `uv run sk`。工作台会选中启动目录。更新版本后，如果工作台提示后台版本过旧，请先结束旧的守护进程再打开工作台。

OpenAI 兼容服务可在配置文件的 `[llm]` 下设置正整数 `context_window`，单位为 token，应用到默认模型。回环地址的服务未设置窗口时，上下文占比显示为待统计，不会按推测的容量触发自动压缩。`pricing` 默认值为 `"auto"`，回环地址按本地费用零美元处理，其余按模型估算。也可以选 `"local"`、`"estimate"` 或 `"unknown"`，分别表示本地、估算或费用未知。

## 一次真实的只读运行

在克隆的仓库根目录运行。默认监听 `127.0.0.1:7437`。若已有守护进程从其他目录启动，它不会随客户端切换工作目录。以下命令假定默认端口空闲，或者已有进程从当前仓库启动。

```bash
uv run sk core start
uv run sk ping
uv run sk run "只读取 README.md 和 pyproject.toml，说明项目的命令入口和对应文件" --approval-mode read-only
```

`sk ping` 应返回连接信息。运行成功时，可以看到运行标识和模型回答，核对 `sk`、`sk-core`、`sk-tui` 三个入口。端口可达只证明守护进程能响应，模型失败时按 [排查运行问题](troubleshooting.md) 查看原因。完成后，用同一环境中的 `uv run sk core stop` 停止自己刚启动的后台实例。

如果需要验证另一端口，在两个终端都指定同一个空闲 `SK_PORT`。在 PowerShell 用 `$env:SK_PORT = '17437'`，在 Bash 用 `export SK_PORT=17437`。第一个终端在目标目录运行 `uv run sk-core`，第二个运行 `sk ping` 和只读任务。用第一个终端的 `Ctrl+C` 停止这次前台进程。端口只隔离监听，持久化文件仍按启动用户的目录保存。

容器用户在仓库根目录准备模型环境变量后运行 `docker compose up -d sk-core`。Docker 的挂载目录、监听和持久卷见 [运维手册](../../RUNBOOK.md) 与 [Compose 配置](../../docker-compose.yml)。
