# ShoreKeeperCode Operations Runbook

Production operations, fault diagnosis, cost governance, and security policy management for `sk` / `sk-core`.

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
    RunFail --> State["state: cost_budget_exceeded / token_budget_exceeded / session conflict"]
```

Useful trace commands:

```bash
# Summarize first fault layer, latency, tokens, and USD cost for one run
sk trace <run_id> --summary

# Stream live records formatted in terminal color
sk trace --follow

# Inspect only LLM boundary round-trips
sk trace <run_id> --layer llm

# Raw NDJSON for jq pipelines
sk trace <run_id> --raw | jq 'select(.fault_layer != null)'
```

## 3. Budget & Timeout Governance

Cost and latency limits are enforced uniformly across root runs and spawned subagents via `RunBudgetTracker`:

- `budget.max_cost_usd` (`SK_MAX_COST_USD`, default `1.0`): Hard per-run USD cap.
- `budget.session_max_cost_usd` (`SK_SESSION_MAX_COST_USD`, default `5.0`): Persistent cumulative cap stored in session `meta.json` (`spent_cost_usd`).
- `budget.max_total_tokens` (`SK_MAX_TOTAL_TOKENS`, default `200000`): Hard per-run token cap.
- `budget.warn_ratio` (`SK_BUDGET_WARN_RATIO`, default `0.8`): Single-fire convergence instruction injected into context at 80% consumption.
- `budget.run_timeout_s` (`SK_RUN_TIMEOUT_S`, default `300`): Whole-run wall-clock timeout via `asyncio.timeout`, failing cleanly with `reason="run_timeout"`.

For custom enterprise/local model pricing, add `[budget.pricing]` to `config.toml`:

```toml
[budget.pricing]
"deepseek-chat" = [0.27, 1.10]
"my-private-model" = [0.0, 0.0]
```

## 4. Zero-Trust Permission Policy

1. **Unbypassable Sensitive File Guard**: `.env`, `.env.local`, `.env.production`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `.aws/credentials`, and `.ssh/*` are denied across `read_file`, `write_file`, `db_*`, `grep_search`, `glob_files`, and `bash` (even if `ToolPolicy(default=ALLOW)` is set). Template files (`.env.example`, `.env.sample`, `.env.template`) remain readable.
2. **Destructive Shell Hard-Deny**: Commands matching `DEFAULT_BASH_DENY_PATTERNS` (`rm -rf /`, `rm -rf ~`, `sudo`, `mkfs`, `curl ... | sh`, fork bombs) and `[permission].bash_deny_patterns` are always denied before evaluation.
3. **Human Approval & Persistence**: Tools requiring approval (`bash`, `write_file`, `code_exec`, outside-cwd shell commands, and `McpTool(requires_approval=True)`) block until confirmed via TUI modal or `--approval-mode interactive`. Persistent `always` decisions are saved in `~/.shorekeeper/policy.toml`.
4. **Headless Automation**: `sk run` defaults to `--approval-mode deny` (fail-closed on any `ASK` tool). Use `--approval-mode read-only` for PR reviews or `--approval-mode interactive` in trusted local shells.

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
