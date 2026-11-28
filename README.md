# ShoreKeeperCode

[![CI](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml/badge.svg)](https://github.com/xushen666/ShoreKeeperCode/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

A **personal Coding + Knowledge AI Agent** built in Python/`asyncio`, refactored and extended for standalone production use. It pairs a cross-platform daemon/TUI architecture with deterministic runtime guards, multi-provider LLM streaming (Anthropic & OpenAI-compatible), hybrid project/personal RAG memory, zero-trust tool permissions, hard USD/token cost ceilings, and a 5-layer fault trace.

![ShoreKeeperCode TUI Workbench](docs/assets/tui-splash.svg)

---

## 1. Target Users, Tasks & Success Criteria

| Dimension | Definition |
|---|---|
| **Target Users** | Solo developers, engineers onboarding unfamiliar repositories, and power users building a local-first personal knowledge + coding assistant. |
| **Core Tasks** | (1) Multi-file codebase exploration, targeted editing, and shell/Python verification; (2) Project-scoped & personal memory recall across sessions with inline verified citations (`[Ek]`); (3) Headless CI/PR read-only code review. |
| **Quantitative Success Criteria** | **28/28** deterministic evaluation cases passing (`pass_rate = 1.0`) covering memory write-gates, RAG grounding, runtime loop/circuit-breaker guards, USD cost & timeout caps, sensitive-file denials, and MCP approval isolation; **0** leaked `.env`/key reads; **100%** run events traced into 5 fault layers. |

---

## 2. System Architecture

ShoreKeeperCode decouples a persistent local JSON-RPC 2.0 daemon (`sk-core`) from thin clients (`sk` Textual TUI, `sk chat`, `sk run` CLI) over loopback NDJSON TCP (`127.0.0.1:7437`):

```mermaid
flowchart TB
    User["User (TUI / CLI / GitHub Action)"] --> CLI["sk / sk-tui"]
    CLI <-->|"NDJSON JSON-RPC 2.0 + Push Events (127.0.0.1:7437)"| Core["sk-core Daemon (CoreApp)"]
    Core --> SessionMgr["SessionManager + Compactor"]
    Core --> Knowledge["KnowledgeService (Hybrid RAG + DreamingWorker)"]
    Core --> Perm["PermissionManager (4-Tier Policy + Hard Deny)"]
    Core --> Trace["TraceWriter (daemon.jsonl · 5 Fault Layers)"]
    SessionMgr --> Runner["AgentRunner (RunBudgetTracker + Timeout + TraceProvider)"]
    Runner --> Loop["AgentLoop (ReAct + ToolRuntimeGuard + Retry)"]
    Loop --> LLM["LLM Factory (AnthropicProvider / OpenAICompatibleProvider)"]
    Loop --> Tools["Builtin Tools + Subagents + McpServerManager"]
```

---

## 3. Reliability, Observability & Cost Control

- **Structured JSON Logging (`SK_LOG_FORMAT=json`)**: Single-line serialized JSON records with rotating log files (`~/.shorekeeper/logs/core.log`) and silenced HTTP client debug noise.
- **5-Layer Fault Trace (`sk trace`)**: Every IPC command, runtime event, and LLM request/response is recorded in `~/.shorekeeper/traces/daemon.jsonl` and auto-classified into `prompt`, `retrieval`, `tool`, `model`, or `state`. Summarize any run with `sk trace <run_id> --summary`.
- **Exponential Backoff Retries**:
  - **LLM streaming (`AnthropicProvider` & `OpenAICompatibleProvider`)**: Retries transient connection, timeout, rate-limit, and 5xx errors (`1s → 2s → 4s`) before emitting duplicate tokens.
  - **Tool execution (`invoke_tool`)**: Retries retryable tool failures with exponential backoff while fast-failing deterministic `schema_error`, `invalid_sql`, `not_found`, and `permission_denied` errors; trips a circuit breaker on consecutive tool failures and breaks duplicate tool loops.
- **Dual Timeouts**:
  - `llm.timeout_s` (`90s` default): Per-model-request HTTP timeout.
  - `budget.run_timeout_s` (`300s` default): End-to-end wall-clock timeout per run via `asyncio.timeout`, failing cleanly with `reason="run_timeout"`.
- **Dual USD & Token Cost Ceilings (`RunBudgetTracker`)**:
  - Tracks input, output, and cache-read/write tokens across **parent + all spawned subagents**.
  - Injects a single-fire `[Budget Warning]` convergence prompt at `80%` consumption (`budget.warn_ratio`).
  - Hard circuit-breaks at `100%` of `budget.max_cost_usd` (`$1.00`), `budget.session_max_cost_usd` (`$5.00`, persisted in session `meta.json`), or `budget.max_total_tokens` (`200,000`).

---

## 4. Permission Boundaries & Human Confirmation

```mermaid
flowchart TD
    Call["Tool Call"] --> HardDeny{"Tier 0: Sensitive Path or Destructive Bash?"}
    HardDeny -- Yes --> Block["Hard DENY (Non-bypassable)"]
    HardDeny -- No --> HeadlessMode{"Headless Mode?"}
    HeadlessMode -- "read_only & Write/Shell/MCP-Write" --> Block
    HeadlessMode -- "default / interactive / read_only-safe" --> ForceAsk{"outside-cwd or McpTool.requires_approval?"}
    ForceAsk -- Yes --> ModeCheck{"approval_mode == deny?"}
    ForceAsk -- No --> Cache["Tier 3-6: Session/Policy Cache, Allow Patterns, Default"]
    Cache -- ALLOW --> Execute["Execute Tool"]
    Cache -- ASK --> ModeCheck
    Cache -- DENY --> Block
    ModeCheck -- Yes --> Block
    ModeCheck -- No --> Human["Human Confirmation (TUI Modal / CLI y-a-n-d Prompt)"]
    Human -- "Allow Once / Always" --> Execute
    Human -- "Deny / Timeout" --> Block
```

- **Sensitive File Protection**: `.env`, `.env.local`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `.aws/credentials`, and `.ssh/*` are blocked across all file, DB, search, glob, and shell tools (`.env.example` / `.env.sample` remain readable).
- **Workspace Confinement & Sandbox**: `read_file`, `write_file`, `glob_files`, `grep_search`, and `db_*` enforce strict relative path containment; `code_exec` strips host environment credentials and temp-isolates execution; SQL tools enforce read-only SQLite URI mode (`?mode=ro` + `PRAGMA query_only = ON`).
- **Headless Safety**: `sk run` defaults to `--approval-mode deny`, failing closed rather than hanging or auto-approving writes; CI workflows use `--approval-mode read-only`.

---

## 5. Quickstart & Multi-Provider Setup

### Install & Run (`uv` recommended)

```bash
git clone https://github.com/xushen666/ShoreKeeperCode.git
cd ShoreKeeperCode
uv sync
uv run sk init          # Interactive wizard -> writes ~/.shorekeeper/{config.toml,.env}
uv run sk               # Auto-starts sk-core daemon & launches the interactive TUI
```

To install `sk`, `sk-core`, and `sk-tui` globally on your `PATH`:

```bash
uv tool install .
sk init
sk
```

### Supported LLM Providers

ShoreKeeperCode supports both **Anthropic** and **OpenAI-compatible** protocols (`openai_compatible`) with automatic provider routing by model prefix (`claude-*` → Anthropic; `gpt-*` / `deepseek*` / `qwen*` / `ollama/*` → OpenAI-compatible) or explicit `[llm].provider`:

| Provider | Env / `.shorekeeper/.env` | Model Example |
|---|---|---|
| **Anthropic Claude** | `ANTHROPIC_API_KEY=sk-ant-...` | `claude-sonnet-4-6` |
| **OpenAI** | `OPENAI_API_KEY=sk-...` | `gpt-4o-mini`, `gpt-4.1` |
| **DeepSeek** | `SK_LLM_PROVIDER=openai_compatible`, `SK_LLM_BASE_URL=https://api.deepseek.com/v1`, `SK_LLM_API_KEY=...` | `deepseek-chat` |
| **Local Ollama** | `SK_LLM_PROVIDER=openai_compatible`, `SK_LLM_BASE_URL=http://127.0.0.1:11434/v1` | `qwen2.5-coder:7b` |

Configuration resolution priority (highest first): **OS env vars (`SK_*`) → `./.env` → `./.shorekeeper/.env` → `~/.shorekeeper/.env` → `./.shorekeeper/config.toml` → `~/.shorekeeper/config.toml` → built-in defaults**. See [.env.example](.env.example).

---

## 6. Deployment Modes

| Mode | Command / File | Use Case |
|---|---|---|
| **Interactive TUI Workbench** | `sk` (or `sk tui`) | Full-screen 3-pane Textual UI, live token/cost telemetry, session resume, inline permission cards, `@file` & `/skill` completion. |
| **Headless Automation CLI** | `sk run "analyze src/" --approval-mode deny` | Scriptable CI/cron execution with fail-closed approvals (`deny`, `read-only`, `interactive`). |
| **CLI Multi-Turn Chat** | `sk chat` | Terminal REPL with interactive `y/a/n/d` approvals. |
| **Persistent Daemon** | `sk core start \| status \| stop` | Background daemon shared across TUI and CLI windows (`~/.shorekeeper/sk-core.pid`). |
| **Docker & Compose** | `docker compose up -d sk-core` | Isolated containerized daemon + persistent `sk_data` volume ([Dockerfile](Dockerfile), [docker-compose.yml](docker-compose.yml)). |
| **GitHub Actions CI & PR Review** | [.github/workflows/ci.yml](.github/workflows/ci.yml), [.github/workflows/agent-review.yml](.github/workflows/agent-review.yml) | Automated lint/type/protocol/eval gates + read-only USD-capped PR review (`--approval-mode read-only`). |

---

## 7. Extending Tools, Skills, Subagents & MCP Servers

- **Built-in Tools**: Subclass `BaseTool` in `src/shorekeeper/core/tools/builtin/`, define `name`, `description`, Pydantic `params_model`, `input_schema`, `async def invoke()`, register in `DEFAULT_POLICIES` (`src/shorekeeper/core/permissions/policy.py`), and register in `AgentRunner._build_registry()`.
- **Custom Slash Skills**: Drop Markdown files with YAML frontmatter (`name`, `description`, `allowed_tools`) into `.shorekeeper/skills/<name>.md` or `~/.shorekeeper/skills/<name>.md`, then invoke with `/<name> [args]`.
- **Custom Subagents**: Define specialized subagent profiles (`allowed_tools`, `model`, `max_steps`, `system_prompt`) in `.shorekeeper/agents/<role>.yaml`; the parent agent automatically discovers and spawns them via `spawn_agent` while sharing the unified `RunBudgetTracker`.
- **MCP Servers**: Add `[[mcp.servers]]` entries (`stdio` or `tcp`) in `config.toml`; mark mutating tools in `write_tools = [...]` so `requires_approval = True` forces human/headless gating.

---

## 8. Development, Verification & Honest Limitations

```bash
make verify   # uv sync + ruff + mypy --strict + unit tests + protocol doc check + 28 deterministic evals
```

### Known Limitations

1. **Non-containerized Shell**: `bash` runs directly as a subprocess with pattern-based hard denies and human confirmation rather than an OS container/VM jail; in untrusted automation, always use `--approval-mode deny` or `read-only`, or run inside Docker.
2. **Heuristic Regex Guards**: `DEFAULT_BASH_DENY_PATTERNS` and `OUTSIDE_CWD_HEURISTICS` catch common destructive commands and path escapes, not obfuscated shell eval chains (`base64 -d | sh`).
3. **Optional External Embedding/Rerank**: Without configured embedding/rerank APIs, hybrid RAG gracefully operates on local SQLite BM25/FTS + lexical scoring instead of dense semantic vectors.
4. **Approximate Fallback Token Costing**: If a third-party OpenAI-compatible server omits `stream_options.include_usage`, token counts and USD costs fall back to local CJK-aware estimation (`estimate_tokens`) and configurable `[budget.pricing]` rates.

See [RUNBOOK.md](RUNBOOK.md) for operations and [WIRE_PROTOCOL.md](WIRE_PROTOCOL.md) for the JSON-RPC schema.

---

## 9. Acknowledgements & License Attribution

ShoreKeeperCode is refactored and extended from **KamaClaude** (originally authored by **程序员Carl**) under the [MIT License](LICENSE).

Key independent extensions and production hardening added by `xushen666`:

- **Standalone Brand, CLI & Cross-Platform Daemon**: Full package/CLI migration (`sk` / `sk-core` / `sk-tui`), `sk init` setup wizard, Windows/POSIX detached daemon auto-launch, and `core.shutdown` graceful RPC termination.
- **Dual-Protocol LLM Support**: Hardened `AnthropicProvider` with rate-limit/timeout retries alongside a new streaming `OpenAICompatibleProvider` supporting OpenAI, DeepSeek, OpenRouter, and local Ollama.
- **Dual-Layer Cost & Timeout Ceilings**: Unified `RunBudgetTracker` shared across root runs and spawned subagents, 80% convergence prompt injection, 100% per-run/per-session USD & token circuit breakers, and `asyncio.timeout`-backed `run_timeout_s`.
- **Zero-Trust Security & Headless Modes**: Non-bypassable sensitive-file hard-`DENY` (`.env`, private keys, cloud credentials), destructive `bash` command blocklist, enforced `McpTool.requires_approval`, and `--approval-mode {deny,interactive,read-only}`.
- **Deployments, Evals & CI**: `Dockerfile`, `docker-compose.yml`, GitHub Actions CI & read-only PR review workflows, and expanded 28-case deterministic evaluation suite.
