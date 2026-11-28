# ShoreKeeperCode

[![CI](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml/badge.svg)](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

一个基于 Python / `asyncio` 构建的**个人编程与个人知识 AI Agent**，围绕生产级可用性进行了系统化重构与扩展。项目采用跨平台守护进程与终端工作台（TUI）分离架构，内置确定性运行时护栏、双协议大模型流式接入（Anthropic 与 OpenAI 兼容协议）、开箱即用的个人/项目双域混合 RAG 记忆、零信任工具权限边界以及五层故障 Trace 定位系统。

![ShoreKeeperCode TUI Workbench](docs/assets/tui-splash.svg)

---

## 1. 目标用户、核心任务与量化成功标准

| 维度 | 说明 |
| --- | --- |
| **目标用户** | 个人开发者、需要快速上手陌生代码仓库的工程师，以及希望在本地构建“编程助手 + 个人长期记忆库”的效率型用户。 |
| **核心任务** | 1）大型仓库跨文件定位、源码读取、定向编辑以及命令行/Python 测试验证；<br>2）无论是未绑定目录的闲聊会话还是项目会话，默认自动开启个人/项目记忆与知识检索，答复强制附带可点击核验的内联引用（`[Ek]`）；<br>3）命令行单次运行与 CI 只读代码审查。 |
| **量化成功标准** | **28/28** 项固定确定性评测全部通过（`pass_rate = 100%`），完整覆盖四层记忆写入门禁、RAG 引用防幻觉、子 Agent 失败零重试与循环熔断、可选 Run 超时、敏感文件硬拒绝以及 MCP 写审批隔离；**0** 泄漏 `.env`/私钥文件；**100%** 运行事件按五层故障模型记录 Trace。 |

---

## 2. 系统架构

ShoreKeeperCode 将常驻本地的 JSON-RPC 2.0 守护进程（`sk-core`）与轻量客户端（`sk` Textual TUI、`sk chat`、`sk run` CLI）解耦，两者通过本机回环 NDJSON TCP（`127.0.0.1:7437`）双向通信：

```mermaid
flowchart TB
    User["用户入口（TUI / CLI / GitHub Actions）"] --> CLI["sk / sk-tui"]
    CLI <-->|"NDJSON JSON-RPC 2.0 + 事件推送 (127.0.0.1:7437)"| Core["sk-core 守护进程 (CoreApp)"]
    Core --> SessionMgr["SessionManager + Compactor（上下文压缩）"]
    Core --> Knowledge["KnowledgeService（默认开启记忆授权 + 混合 RAG）"]
    Core --> Perm["PermissionManager（四级策略 + 敏感边界硬拒绝）"]
    Core --> Trace["TraceWriter (daemon.jsonl · 五层故障定界)"]
    SessionMgr --> Runner["AgentRunner（可选超时 + 用量遥测 + TraceProvider）"]
    Runner --> Loop["AgentLoop（ReAct 循环 + 工具运行时守卫 + 重试）"]
    Loop --> LLM["LLM 工厂（AnthropicProvider / OpenAICompatibleProvider）"]
    Loop --> Tools["内置五大领域工具 + 子 Agent + McpServerManager"]
```

---

## 3. 可靠性、可观测性与长任务支持

- **默认自动开启记忆授权（无感接入知识库）**：无论会话是否绑定项目目录，系统都会默认开启 `personal` 个人记忆及重要偏好预加载；绑定项目后一并自动开启 `project` 项目记忆（仍可随时在 `/knowledge` 界面按需手动调整或关闭）。
- **无人工成本上限干扰**：不做会中途掐断大型重构/排查任务的硬性美元或总 Token 预算限制；同时在事件总线、`RunFinishedEvent`、TUI 侧栏与 `sk trace --summary` 中完整统计 Token 用量与估算费用（仅作被动监控与成本显示）。
- **结构化 JSON 日志（`SK_LOG_FORMAT=json`）**：通过 `json.dumps` 输出合法单行 JSON 日志，自动轮转写入 `~/.shorekeeper/logs/core.log`，并屏蔽底层 HTTP/SDK 冗余调试噪音。
- **五层故障 Trace（`sk trace`）**：全量 IPC 指令、运行时事件与 LLM 请求/响应均持久化至 `~/.shorekeeper/traces/daemon.jsonl`，并自动归类为 `prompt`、`retrieval`、`tool`、`model`、`state` 五个层级；执行 `sk trace <run_id> --summary` 即可输出首次故障层、耗时、Token 与估算费用摘要。
- **指数退避重试与防误重跑守卫**：
  - **大模型流式重试（`AnthropicProvider` 与 `OpenAICompatibleProvider`）**：遇到连接中断、超时、限流及 5xx 错误时自动按 `1s → 2s → 4s` 退避重试，且保证首轮流式文本不重复推送。
  - **工具调用重试与熔断（`invoke_tool` + `ToolRuntimeGuard`）**：仅对瞬时网络/限流错误退避重试，对 `schema_error`、`invalid_sql`、`not_found`、`permission_denied` 以及子 Agent 步数耗尽返回的 `deterministic_error` 零重试快速失败，彻底杜绝子 Agent 被整树重复重跑的问题；单工具连续失败自动触发熔断器（`circuit_open`），重复搜索死循环自动注入收敛引导（`loop_detected`）。
- **分层超时控制**：
  - `llm.timeout_s`（默认 `90s`）：单次大模型 HTTP 请求超时。
  - `agent.run_timeout_s`（默认 `0`，即不限制）：需要限时运行的脚本或 CI 任务可通过 `SK_RUN_TIMEOUT_S` 选配整次运行的端到端超时时间。

---

## 4. 零信任权限边界与人工确认机制

```mermaid
flowchart TD
    Call["发起工具调用"] --> HardDeny{"Tier 0：命中敏感文件或高危 Bash 命令？"}
    HardDeny -- 是 --> Block["硬拒绝 DENY（任何配置或缓存均不可绕过）"]
    HardDeny -- 否 --> CliMode{"检查 sk run 审批模式"}
    CliMode -- "read_only 且为写/Shell/MCP 写工具" --> Block
    CliMode -- "default / interactive / read_only 只读工具" --> ForceAsk{"目录外操作或 McpTool.requires_approval？"}
    ForceAsk -- 是 --> ModeCheck{"approval_mode == deny？"}
    ForceAsk -- 否 --> Cache["Tier 3-6：会话缓存 / 持久化策略 / 白名单 / 工具默认值"]
    Cache -- ALLOW --> Execute["放行执行"]
    Cache -- ASK --> ModeCheck
    Cache -- DENY --> Block
    ModeCheck -- 是 --> Block
    ModeCheck -- 否 --> Human["弹出人工确认（TUI 审批弹窗 / CLI y-a-n-d 交互确认）"]
    Human -- "允许一次 / 始终允许" --> Execute
    Human -- "拒绝 / 审批超时" --> Block
```

- **敏感凭证硬隔离**：`.env`、`.env.local`、`*.pem`、`*.key`、`id_rsa`、`id_ed25519`、`.aws/credentials`、`.ssh/*` 在 `read_file`、`write_file`、`glob_files`、`grep_search`、`db_*` 与 `bash` 中一律硬性拒绝（`.env.example` / `.env.sample` 等示例模板保持可读）。
- **工作区沙箱与只读安全网**：文件工具严格限制在相对工作区边界内（拦截 `..` 与符号链接逃逸）；`glob_files`/`grep_search` 自动跳过 `runs/`、`workspace/`、`.git/` 和 `.venv*` 目录；`code_exec` 在执行子进程前自动剥离宿主敏感环境变量；SQLite 工具强制采用只读 URI（`?mode=ro` + `PRAGMA query_only = ON`）并拦截全部写语句。
- **脚本单次执行默认安全底线（`sk run`）**：当以脚本方式执行单次非交互任务（`sk run "目标"`）时，默认策略为 `--approval-mode deny`（不弹框直接拒绝未预先放行的写文件或高危命令）；如在本地可信终端需要交互放行，可加 `--approval-mode interactive`，做代码审查时可加 `--approval-mode read-only`。

---

## 5. 快速上手与多模型配置

### 安装与启动（推荐使用 `uv`）

```bash
git clone https://github.com/xushen666/ShoreKeeperCode.git
cd ShoreKeeperCode
uv sync
uv run sk init          # 交互式配置向导 -> 生成 ~/.shorekeeper/{config.toml,.env}
uv run sk               # 自动在后台拉起 sk-core 并打开全屏 TUI 工作台
```

如果需要将 `sk`、`sk-core`、`sk-tui` 安装到全局 `PATH` 直接随处调用（在 WSL/跨磁盘场景尤其推荐）：

```bash
uv tool install .
sk init
sk
```

### 支持的模型与 Key 配置

ShoreKeeperCode 同时支持 **Anthropic 原生协议** 与 **OpenAI 兼容协议**（`openai_compatible`），支持按模型名前缀自动路由（`claude-*` 自动走 Anthropic；`gpt-*` / `deepseek*` / `qwen*` / `ollama/*` 自动走 OpenAI 兼容接口），也可通过 `[llm].provider` 显式指定：

| 模型服务商 | 环境变量 / `.shorekeeper/.env` 配置示例 | 模型名示例 |
| --- | --- | --- |
| **Anthropic Claude** | `ANTHROPIC_API_KEY=sk-ant-...` | `claude-sonnet-4-6` |
| **OpenAI** | `OPENAI_API_KEY=sk-...` | `gpt-4o-mini`、`gpt-4.1` |
| **DeepSeek** | `SK_LLM_PROVIDER=openai_compatible`、`SK_LLM_BASE_URL=https://api.deepseek.com/v1`、`SK_LLM_API_KEY=...` | `deepseek-chat` |
| **本地 Ollama** | `SK_LLM_PROVIDER=openai_compatible`、`SK_LLM_BASE_URL=http://127.0.0.1:11434/v1` | `qwen2.5-coder:7b` |

配置覆盖优先级（从高到低）：**系统环境变量（`SK_*`） → `./.env` → `./.shorekeeper/.env` → `~/.shorekeeper/.env` → `./.shorekeeper/config.toml` → `~/.shorekeeper/config.toml` → 代码内置默认值**。完整模板见 [.env.example](.env.example)。

---

## 6. 使用形态与部署方式

| 使用 / 部署形态 | 启动命令 / 配置文件 | 适用场景 |
| --- | --- | --- |
| **全屏交互 TUI 工作台（主力）** | `sk`（或 `sk tui`） | 三栏界面、实时 Token/成本监控、历史会话恢复、弹窗人工审批、`@file` 与 `/skill` 补全。 |
| **终端多轮对话 REPL** | `sk chat` | 纯命令行交互对话，遇到敏感/写操作时通过 `y/a/n/d` 审批。 |
| **命令行单次执行（适合脚本/CI）** | `sk run "分析 src/ 代码结构" --approval-mode deny` | 在非交互终端跑单个任务（支持 `deny` / `read-only` / `interactive` 三档审批）。 |
| **后台常驻守护进程** | `sk core start \| status \| stop`（或 `sk stop`） | 跨窗口共享状态、会话与持久化 RAG 索引（Windows/Linux/macOS 通用）。 |
| **Docker 与 Compose** | `docker compose up -d sk-core` | 容器隔离运行的守护进程与持久化 `sk_data` 卷（[Dockerfile](Dockerfile)、[docker-compose.yml](docker-compose.yml)）。 |
| **GitHub Actions CI 与 PR 审查** | [.github/workflows/ci.yml](.github/workflows/ci.yml)、[.github/workflows/agent-review.yml](.github/workflows/agent-review.yml) | 自动执行代码规范、严格类型、协议文档校验与 28 项评测门禁；支持 PR 只读自动审查。 |

---

## 7. 如何扩展工具、Skills、子 Agent 与 MCP 服务

- **扩展内置工具**：在 `src/shorekeeper/core/tools/builtin/` 下继承 `BaseTool`，声明 `name`、`description`、Pydantic `params_model`、`input_schema` 及异步 `invoke()`；并在 `src/shorekeeper/core/permissions/policy.py` 的 `DEFAULT_POLICIES` 和 `AgentRunner._build_registry()` 完成注册。
- **自定义斜杠 Skills**：将带 YAML Frontmatter（`name`、`description`、`allowed_tools`）的 Markdown 文件放入 `.shorekeeper/skills/<name>.md` 或 `~/.shorekeeper/skills/<name>.md`，即可在对话中通过 `/<name> [参数]` 调用。
- **自定义子 Agent 角色**：在 `.shorekeeper/agents/<role>.yaml` 中声明 `allowed_tools`、`model`、`max_steps` 与系统提示词；父 Agent 会自动发现并调用 `spawn_agent` 分派子任务，所有 Token 用量与费用汇总至主运行记录。
- **接入 MCP 服务器**：在 `config.toml` 中添加 `[[mcp.servers]]`（支持 `stdio` 或 `tcp`）；通过 `write_tools = [...]` 标记高危写工具后，`McpTool.requires_approval = True` 会强制触发不可绕过的人工审批或单次命令拒写保护。

---

## 8. 开发验证与已知限制

```bash
make verify   # 依次运行 uv sync + ruff + mypy --strict + 全量单测 + 协议同源检查 + 28 项评测基线对比
```

### 已知限制

1. **Shell 非容器级隔离**：`bash` 工具以本地子进程方式运行并依赖静态规则与人工确认防护，未启用 OS 级容器沙箱；处理不可信仓库或无人值守场景时，建议采用 `--approval-mode deny` / `read-only` 或直接通过 Docker 部署。
2. **正则启发式拦截边界**：`DEFAULT_BASH_DENY_PATTERNS` 与 `OUTSIDE_CWD_HEURISTICS` 能拦截常见危险命令与路径穿越，但无法穷尽诸如混淆解码执行（`base64 -d | sh`）的绕过手法。
3. **向量检索外置依赖**：未配置 `SK_EMBEDDING_API_URL` 与 `SK_RERANK_API_URL` 时，混合 RAG 会自动降级为纯本地 SQLite BM25/FTS 与词法检索。
4. **流式用量兜底估算**：当第三方 OpenAI 兼容服务端未返回 `stream_options.include_usage` 时，系统会依据本地中英文混排规则（`estimate_tokens`）推算展示 Token 与估算成本。

更多运维排障细节见 [RUNBOOK.md](RUNBOOK.md)，IPC 协议规范见 [WIRE_PROTOCOL.md](WIRE_PROTOCOL.md)。

---

## 9. 致谢与开源协议说明

ShoreKeeperCode 基于 **程序员Carl** 原创开源的 **KamaClaude** 项目在 [MIT License](LICENSE) 协议下进行扩展与独立重构（双版权保留：`Copyright (c) 2026 程序员Carl` & `Copyright (c) 2026 xushen666`）。

`xushen666` 在本仓库完成的主要独立扩展与工程化加固包括：

- **独立品牌体系、CLI 与跨平台守护进程**：完成包名与入口重命名（`sk` / `sk-core` / `sk-tui`），新增 `sk init` 配置向导、Windows/POSIX 跨平台后台自动拉起以及 `core.shutdown` 优雅停机协议。
- **双协议模型路由**：在加固 `AnthropicProvider` 退避重试的同时，新增基于官方 SDK 流式实现的 `OpenAICompatibleProvider`（兼容 OpenAI、DeepSeek、OpenRouter 与本地 Ollama）。
- **记忆自动授权与长任务护栏**：无论无项目或有项目会话均默认开启个人/项目记忆授权，修复子 Agent 失败重复重试问题，提供可选运行超时及全链路 Token/费用遥测。
- **零信任权限与单次执行安全模式**：落地面向文件/数据库/搜索/Shell 全链路的敏感凭证硬拒绝 `DENY`、危险命令黑名单、不可绕过的 `McpTool.requires_approval` 强制审批以及 `sk run --approval-mode {deny,interactive,read-only}`。
- **多形态部署、CI 与评测扩展**：新增容器化支持（`Dockerfile` / `docker-compose.yml`）、Linux/macOS 跨平台 CI 与只读 PR 审查工作流，并将固定确定性评测集扩充至 28 项。
