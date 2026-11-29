# ShoreKeeperCode 运维手册

安装和第一次运行见 [用户指南](docs/guide/README.md)。这里按实际运行顺序核对守护进程、诊断记录、工具审批和容器。已全局安装时直接用 `sk`，在源代码仓库根目录也可以用 `uv run sk`。

## 1. Daemon Lifecycle & Health Checks

| Task | Command | Notes |
|---|---|---|
| Guided first-time setup | `sk init` | Writes `~/.shorekeeper/{config.toml,.env}` (`--local` for project dir) |
| Launch TUI + auto-start core | `sk` | Auto-spawns `sk-core` detached if `127.0.0.1:7437` is not listening |
| Start daemon explicitly | `sk core start` | Cross-platform background spawn (`CREATE_NEW_PROCESS_GROUP` / `start_new_session`) |
| Check daemon health | `sk core status` | TCP probe (`sk ping` performs full JSON-RPC `core.ping`) |
| Graceful shutdown | `sk stop` or `sk core stop` | Sends JSON-RPC `core.shutdown`, falls back to PID termination |

## 2. Five-Layer Fault Localization (`sk trace`)

Every daemon event, IPC message, and LLM API request/response is streamed to `SK_TRACE_FILE` (`~/.shorekeeper/traces/daemon.jsonl`). Failures are automatically classified into five layers:

```mermaid
flowchart LR
    RunFail["Run / Tool Failure"] --> Prompt["prompt: injection or system gate"]
    RunFail --> Retrieval["retrieval: index unavailable / embed API"]
    RunFail --> Tool["tool: schema / SQL / permission_denied / circuit_open"]
    RunFail --> Model["model: llm_error / run_timeout / max_steps / citation"]
    RunFail --> State["state: session conflict / revision mismatch"]
```

Useful trace commands:

```bash
# Summarize first fault layer, latency, tokens, and estimated USD cost for one run
sk trace <run_id> --summary

# Stream live records formatted in terminal color
sk trace --follow

# Inspect only LLM boundary round-trips
sk trace <run_id> --layer llm

# Raw NDJSON for jq pipelines
sk trace <run_id> --raw | jq 'select(.fault_layer != null)'
```

## 3. Memory Authorization, Subagents & Timeouts

- **记忆授权**。建立记录时可采用默认范围，已有授权按会话、项目和模型接收端检查。从 `/knowledge` 查看或调整。Dreaming 由项目另行启用。 [授权和审核](docs/guide/sessions-and-knowledge.md)
- **Unbounded Cost for Long Tasks**: No artificial USD or total-token hard caps interrupt long-running tasks. Token usage and estimated USD cost remain tracked passively in `LlmUsageEvent`, `RunFinishedEvent`, TUI telemetry, and `sk trace --summary`.
- **Optional Run Timeout**: `agent.run_timeout_s` (`SK_RUN_TIMEOUT_S`, default `0` = unlimited) can be set to enforce a wall-clock timeout via `asyncio.timeout` (failing cleanly with `reason="run_timeout"`), alongside `llm.timeout_s` (`90s`) for per-request HTTP calls.
- **No Duplicate Subagent Retries**: Exhausted child runs (`exceeded_max_steps`) return `error_type="deterministic_error"` so `invoke_tool` never re-runs the full subagent tree repeatedly.

## 4. Zero-Trust Permission Policy

1. **Unbypassable Sensitive File Guard**: `.env`, `.env.local`, `.env.production`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `.aws/credentials`, and `.ssh/*` are denied across `read_file`, `write_file`, `db_*`, `grep_search`, `glob_files`, and `bash` (even if `ToolPolicy(default=ALLOW)` is set). Template files (`.env.example`, `.env.sample`, `.env.template`) remain readable.
2. **Destructive Shell Hard-Deny**: Commands matching `DEFAULT_BASH_DENY_PATTERNS` (`rm -rf /`, `rm -rf ~`, `sudo`, `mkfs`, `curl ... | sh`, fork bombs) and `[permission].bash_deny_patterns` are always denied before evaluation.
3. **Human Approval & Persistence**: Tools requiring approval (`bash`, `write_file`, `code_exec`, outside-cwd shell commands, and `McpTool(requires_approval=True)`) block until confirmed via TUI modal or `--approval-mode interactive`. Persistent `always` decisions are saved in `~/.shorekeeper/policy.toml`.
4. **One-Shot CLI Safety (`sk run`)**: `sk run` defaults to `--approval-mode deny` (fail-closed on any `ASK` tool). Use `--approval-mode read-only` for PR reviews or `--approval-mode interactive` in trusted local shells.

## 5. Logging & Secret Hygiene

在解析日志的环境将 `SK_LOG_FORMAT` 设为 `json`。这会使日志按单行 JSON 输出。当前 Trace 可保存模型请求与响应内容。排障时仅需用量和耗时，可以在启动守护进程前设置 `SK_TRACE_INCLUDE_LLM_PAYLOAD=0`，或在 TOML 中将 `trace.include_llm_payload` 设为 `false`。IPC、事件和本地会话记录各自保留。需要分享诊断材料时先核对记录内容并脱敏。 [Trace 与运行记录](docs/architecture/observability.md)

## 6. Docker Operations

```bash
cp .env.example .env
# Edit .env with your API key
docker compose up -d sk-core
docker compose run --rm sk-cli run --approval-mode deny "summarize src/"
docker compose logs -f sk-core
```

See [WIRE_PROTOCOL.md](WIRE_PROTOCOL.md) for JSON-RPC 2.0 and NDJSON event schemas.
