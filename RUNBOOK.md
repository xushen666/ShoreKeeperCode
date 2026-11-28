# ShoreKeeperCode Operations Runbook

Production operations, fault diagnosis, timeouts, and security policy management for `sk` / `sk-core`.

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

- **Default Memory Authorization**: All sessions automatically enable `personal` memory + important memory preloading; project-bound sessions also enable `project` memory automatically. Users can toggle scopes at any time in `/knowledge`.
- **Unbounded Cost for Long Tasks**: No artificial USD or total-token hard caps interrupt long-running tasks. Token usage and estimated USD cost remain tracked passively in `LlmUsageEvent`, `RunFinishedEvent`, TUI telemetry, and `sk trace --summary`.
- **Optional Run Timeout**: `agent.run_timeout_s` (`SK_RUN_TIMEOUT_S`, default `0` = unlimited) can be set to enforce a wall-clock timeout via `asyncio.timeout` (failing cleanly with `reason="run_timeout"`), alongside `llm.timeout_s` (`90s`) for per-request HTTP calls.
- **No Duplicate Subagent Retries**: Exhausted child runs (`exceeded_max_steps`) return `error_type="deterministic_error"` so `invoke_tool` never re-runs the full subagent tree repeatedly.

## 4. Zero-Trust Permission Policy

1. **Unbypassable Sensitive File Guard**: `.env`, `.env.local`, `.env.production`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `.aws/credentials`, and `.ssh/*` are denied across `read_file`, `write_file`, `db_*`, `grep_search`, `glob_files`, and `bash` (even if `ToolPolicy(default=ALLOW)` is set). Template files (`.env.example`, `.env.sample`, `.env.template`) remain readable.
2. **Destructive Shell Hard-Deny**: Commands matching `DEFAULT_BASH_DENY_PATTERNS` (`rm -rf /`, `rm -rf ~`, `sudo`, `mkfs`, `curl ... | sh`, fork bombs) and `[permission].bash_deny_patterns` are always denied before evaluation.
3. **Human Approval & Persistence**: Tools requiring approval (`bash`, `write_file`, `code_exec`, outside-cwd shell commands, and `McpTool(requires_approval=True)`) block until confirmed via TUI modal or `--approval-mode interactive`. Persistent `always` decisions are saved in `~/.shorekeeper/policy.toml`.
4. **One-Shot CLI Safety (`sk run`)**: `sk run` defaults to `--approval-mode deny` (fail-closed on any `ASK` tool). Use `--approval-mode read-only` for PR reviews or `--approval-mode interactive` in trusted local shells.

## 5. Logging & Secret Hygiene

Set `SK_LOG_FORMAT=json` (default in Docker and `sk init`) to emit machine-parseable single-line JSON logs with `httpx` and SDK transport debug logs silenced. In private/personal-memory runs, prompts and secrets are isolated from persistent trace payloads (`trace.include_llm_payload = false` overrides).

## 6. Docker Operations

```bash
cp .env.example .env
# Edit .env with your API key
docker compose up -d sk-core
docker compose run --rm sk-cli run --approval-mode deny "summarize src/"
docker compose logs -f sk-core
```

See [WIRE_PROTOCOL.md](WIRE_PROTOCOL.md) for JSON-RPC 2.0 and NDJSON event schemas.
