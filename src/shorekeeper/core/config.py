from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 7437
_DEFAULT_LOG_LEVEL = "INFO"
_DEFAULT_LOG_FILE = "~/.shorekeeper/logs/core.log"
_DEFAULT_LOG_FORMAT = "text"
_DEFAULT_CONFIG_PATH = "~/.shorekeeper/config.toml"
_DEFAULT_MAX_STEPS = 20
_DEFAULT_MODEL = "claude-sonnet-4-6"
_DEFAULT_TRACE_FILE = "~/.shorekeeper/traces/daemon.jsonl"
_ALLOWED_PROVIDERS = frozenset({"auto", "anthropic", "openai_compatible"})


@dataclass
class LoggingConfig:
    level: str = _DEFAULT_LOG_LEVEL
    file: str = _DEFAULT_LOG_FILE
    format: str = _DEFAULT_LOG_FORMAT  # "text" | "json"


@dataclass
class AgentConfig:
    max_steps: int = _DEFAULT_MAX_STEPS


@dataclass
class LlmConfig:
    provider: str = "auto"  # "auto" | "anthropic" | "openai_compatible"
    default_model: str = _DEFAULT_MODEL
    api_key: str = field(default="", repr=False)
    base_url: str = ""
    timeout_s: float = 90.0
    router: str = "static"  # "static" | "rule_based" | "cost_budget"


@dataclass
class TraceConfig:
    enabled: bool = True
    file: str = _DEFAULT_TRACE_FILE
    include_llm_payload: bool = True  # false 时 LLM 记录只保留摘要


@dataclass
class PermissionConfig:
    timeout_s: float = 60.0  # 审批超时秒数；0 表示不超时
    bash_allow_patterns: list[str] = field(default_factory=list)
    bash_deny_patterns: list[str] = field(default_factory=list)


@dataclass
class BudgetConfig:
    max_cost_usd: float = 1.0         # 单次 run 费用上限（0 表示不限）
    session_max_cost_usd: float = 5.0  # 单会话累计费用上限（0 表示不限）
    max_total_tokens: int = 200_000   # 单次 run 总 token 上限（0 表示不限）
    run_timeout_s: float = 300.0      # 单次 run 总超时秒数（0 表示不限）
    warn_ratio: float = 0.8           # 触发预算收敛提示的比例
    pricing: dict[str, tuple[float, float]] = field(default_factory=dict)


@dataclass
class CompactionConfig:
    auto_threshold: float = 0.75   # context_pct 触发自动压缩的阈值（0 表示禁用）
    tool_result_limit: int = 8_000  # tool_result 截断触发字符数
    tool_result_keep: int = 4_000   # 截断后保留的前缀字符数


@dataclass
class RetrievalConfig:
    embedding_api_url: str = ""
    embedding_api_key: str = field(default="", repr=False)
    embedding_model: str = ""
    rerank_api_url: str = ""
    rerank_api_key: str = field(default="", repr=False)
    rerank_model: str = ""
    timeout_s: float = 30.0
    evidence_max_hits: int = 15
    evidence_max_bytes: int = 24_576


@dataclass
class McpServerConfig:
    name: str
    transport: str = "stdio"       # "stdio" | "tcp"
    command: str = ""              # stdio 专用：可执行文件路径
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    host: str = "localhost"        # tcp 专用
    port: int = 3000               # tcp 专用
    domain: str = "mcp"            # "web" | "browser" | "mcp"
    write_tools: list[str] = field(default_factory=list)
    max_output_chars: int = 8_000
    allowed_origins: list[str] = field(default_factory=list)


@dataclass
class McpConfig:
    servers: list[McpServerConfig] = field(default_factory=list)


@dataclass
class ShoreKeeperConfig:
    host: str = _DEFAULT_HOST
    port: int = _DEFAULT_PORT
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    trace: TraceConfig = field(default_factory=TraceConfig)
    permission: PermissionConfig = field(default_factory=PermissionConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    mcp: McpConfig = field(default_factory=McpConfig)


# 构建并返回运行时配置：默认值 → TOML → .env/.shorekeeper/.env → 系统环境变量（后者优先级最高）
def get_config() -> ShoreKeeperConfig:
    config = ShoreKeeperConfig()

    # 按优先级从高到低调用 load_dotenv(override=False)，使局部 .env 优先于全局 ~/.shorekeeper/.env
    load_dotenv(".env", override=False)
    load_dotenv(Path(".shorekeeper/.env"), override=False)
    load_dotenv(Path("~/.shorekeeper/.env").expanduser(), override=False)

    explicit = os.environ.get("SK_CONFIG")
    if explicit:
        config_paths = [Path(explicit).expanduser()]
    else:
        config_paths = [
            Path(_DEFAULT_CONFIG_PATH).expanduser(),
            Path(".shorekeeper/config.toml"),
        ]

    for config_path in config_paths:
        if config_path.exists():
            try:
                with open(config_path, "rb") as f:
                    data = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                raise SystemExit(f"Config parse error ({config_path}): {e}") from e
            _apply_toml(config, data)

    _apply_env(config)
    return config


# 将已解析的 TOML 根表写入 config；未知小节或类型错误时退出进程
def _apply_toml(config: ShoreKeeperConfig, data: dict[str, Any]) -> None:
    allowed_top = {
        "core", "logging", "agent", "llm", "trace", "permission",
        "budget", "compaction", "retrieval", "mcp",
    }
    unknown = set(data.keys()) - allowed_top
    if unknown:
        raise SystemExit(f"Unknown top-level config keys: {', '.join(sorted(unknown))}")

    if "core" in data:
        core = data["core"]
        if not isinstance(core, dict):
            raise SystemExit("Config error: [core] must be a table")
        unknown_core: set[str] = set(core.keys()) - {"host", "port"}
        if unknown_core:
            raise SystemExit(f"Unknown [core] keys: {', '.join(sorted(unknown_core))}")
        if "host" in core:
            val = core["host"]
            if not isinstance(val, str):
                raise SystemExit("Config error: core.host must be a string")
            config.host = val
        if "port" in core:
            val = core["port"]
            if isinstance(val, bool) or not isinstance(val, int):
                raise SystemExit("Config error: core.port must be an integer")
            config.port = val

    if "logging" in data:
        log = data["logging"]
        if not isinstance(log, dict):
            raise SystemExit("Config error: [logging] must be a table")
        unknown_log: set[str] = set(log.keys()) - {"level", "file", "format"}
        if unknown_log:
            raise SystemExit(f"Unknown [logging] keys: {', '.join(sorted(unknown_log))}")
        for key in ("level", "file", "format"):
            if key in log:
                val = log[key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: logging.{key} must be a string")
                setattr(config.logging, key, val)

    if "agent" in data:
        agent = data["agent"]
        if not isinstance(agent, dict):
            raise SystemExit("Config error: [agent] must be a table")
        unknown_agent: set[str] = set(agent.keys()) - {"max_steps"}
        if unknown_agent:
            raise SystemExit(f"Unknown [agent] keys: {', '.join(sorted(unknown_agent))}")
        if "max_steps" in agent:
            val = agent["max_steps"]
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise SystemExit("Config error: agent.max_steps must be a positive integer")
            config.agent.max_steps = val

    if "llm" in data:
        llm = data["llm"]
        if not isinstance(llm, dict):
            raise SystemExit("Config error: [llm] must be a table")
        allowed_llm = {"provider", "default_model", "api_key", "base_url", "timeout_s", "router"}
        unknown_llm: set[str] = set(llm.keys()) - allowed_llm
        if unknown_llm:
            raise SystemExit(f"Unknown [llm] keys: {', '.join(sorted(unknown_llm))}")
        if "provider" in llm:
            val = llm["provider"]
            if not isinstance(val, str) or val not in _ALLOWED_PROVIDERS:
                raise SystemExit(
                    "Config error: llm.provider must be one of "
                    "'auto', 'anthropic', 'openai_compatible'"
                )
            config.llm.provider = val
        for key in ("default_model", "api_key", "base_url", "router"):
            if key in llm:
                val = llm[key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: llm.{key} must be a string")
                setattr(config.llm, key, val)
        if "timeout_s" in llm:
            val = llm["timeout_s"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                raise SystemExit("Config error: llm.timeout_s must be a positive number")
            config.llm.timeout_s = float(val)

    if "trace" in data:
        trace = data["trace"]
        if not isinstance(trace, dict):
            raise SystemExit("Config error: [trace] must be a table")
        unknown_trace: set[str] = set(trace.keys()) - {"enabled", "file", "include_llm_payload"}
        if unknown_trace:
            raise SystemExit(f"Unknown [trace] keys: {', '.join(sorted(unknown_trace))}")
        if "enabled" in trace:
            val = trace["enabled"]
            if not isinstance(val, bool):
                raise SystemExit("Config error: trace.enabled must be a boolean")
            config.trace.enabled = val
        if "file" in trace:
            val = trace["file"]
            if not isinstance(val, str):
                raise SystemExit("Config error: trace.file must be a string")
            config.trace.file = val
        if "include_llm_payload" in trace:
            val = trace["include_llm_payload"]
            if not isinstance(val, bool):
                raise SystemExit("Config error: trace.include_llm_payload must be a boolean")
            config.trace.include_llm_payload = val

    if "permission" in data:
        perm = data["permission"]
        if not isinstance(perm, dict):
            raise SystemExit("Config error: [permission] must be a table")
        allowed_perm = {"timeout_s", "bash_allow_patterns", "bash_deny_patterns"}
        unknown_perm: set[str] = set(perm.keys()) - allowed_perm
        if unknown_perm:
            raise SystemExit(f"Unknown [permission] keys: {', '.join(sorted(unknown_perm))}")
        if "timeout_s" in perm:
            val = perm["timeout_s"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                raise SystemExit("Config error: permission.timeout_s must be a non-negative number")
            config.permission.timeout_s = float(val)
        for list_key in ("bash_allow_patterns", "bash_deny_patterns"):
            if list_key in perm:
                val = perm[list_key]
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise SystemExit(
                        f"Config error: permission.{list_key} must be an array of strings"
                    )
                setattr(config.permission, list_key, list(val))

    if "budget" in data:
        budget = data["budget"]
        if not isinstance(budget, dict):
            raise SystemExit("Config error: [budget] must be a table")
        allowed_budget = {
            "max_cost_usd", "session_max_cost_usd", "max_total_tokens",
            "run_timeout_s", "warn_ratio", "pricing",
        }
        unknown_budget: set[str] = set(budget.keys()) - allowed_budget
        if unknown_budget:
            raise SystemExit(f"Unknown [budget] keys: {', '.join(sorted(unknown_budget))}")
        for num_key in ("max_cost_usd", "session_max_cost_usd", "run_timeout_s"):
            if num_key in budget:
                val = budget[num_key]
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    raise SystemExit(
                        f"Config error: budget.{num_key} must be a non-negative number"
                    )
                setattr(config.budget, num_key, float(val))
        if "max_total_tokens" in budget:
            val = budget["max_total_tokens"]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise SystemExit(
                    "Config error: budget.max_total_tokens must be a non-negative integer"
                )
            config.budget.max_total_tokens = val
        if "warn_ratio" in budget:
            val = budget["warn_ratio"]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not (0.0 <= val <= 1.0)
            ):
                raise SystemExit("Config error: budget.warn_ratio must be between 0 and 1")
            config.budget.warn_ratio = float(val)
        if "pricing" in budget:
            pricing = budget["pricing"]
            if not isinstance(pricing, dict):
                raise SystemExit("Config error: [budget.pricing] must be a table")
            parsed_pricing: dict[str, tuple[float, float]] = {}
            for model_name, rates in pricing.items():
                if (
                    not isinstance(rates, list)
                    or len(rates) != 2
                    or any(isinstance(r, bool) or not isinstance(r, (int, float)) or r < 0
                           for r in rates)
                ):
                    raise SystemExit(
                        f"Config error: budget.pricing.{model_name!r} "
                        "must be [input_per_1m, output_per_1m]"
                    )
                parsed_pricing[str(model_name)] = (float(rates[0]), float(rates[1]))
            config.budget.pricing = parsed_pricing

    if "compaction" in data:
        comp = data["compaction"]
        if not isinstance(comp, dict):
            raise SystemExit("Config error: [compaction] must be a table")
        allowed_comp = {"auto_threshold", "tool_result_limit", "tool_result_keep"}
        unknown_comp: set[str] = set(comp.keys()) - allowed_comp
        if unknown_comp:
            raise SystemExit(f"Unknown [compaction] keys: {', '.join(sorted(unknown_comp))}")
        if "auto_threshold" in comp:
            val = comp["auto_threshold"]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not (0.0 <= val <= 1.0)
            ):
                raise SystemExit("Config error: compaction.auto_threshold must be between 0 and 1")
            config.compaction.auto_threshold = float(val)
        if "tool_result_limit" in comp:
            val = comp["tool_result_limit"]
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise SystemExit(
                    "Config error: compaction.tool_result_limit must be a positive integer"
                )
            config.compaction.tool_result_limit = val
        if "tool_result_keep" in comp:
            val = comp["tool_result_keep"]
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise SystemExit(
                    "Config error: compaction.tool_result_keep must be a positive integer"
                )
            config.compaction.tool_result_keep = val

    if "retrieval" in data:
        ret = data["retrieval"]
        if not isinstance(ret, dict):
            raise SystemExit("Config error: [retrieval] must be a table")
        allowed_ret = {
            "embedding_api_url", "embedding_api_key", "embedding_model",
            "rerank_api_url", "rerank_api_key", "rerank_model",
            "timeout_s", "evidence_max_hits", "evidence_max_bytes",
        }
        unknown_ret: set[str] = set(ret.keys()) - allowed_ret
        if unknown_ret:
            raise SystemExit(f"Unknown [retrieval] keys: {', '.join(sorted(unknown_ret))}")
        for str_key in (
            "embedding_api_url", "embedding_api_key", "embedding_model",
            "rerank_api_url", "rerank_api_key", "rerank_model",
        ):
            if str_key in ret:
                val = ret[str_key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: retrieval.{str_key} must be a string")
                setattr(config.retrieval, str_key, val)
        if "timeout_s" in ret:
            val = ret["timeout_s"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                raise SystemExit("Config error: retrieval.timeout_s must be a positive number")
            config.retrieval.timeout_s = float(val)
        for int_key in ("evidence_max_hits", "evidence_max_bytes"):
            if int_key in ret:
                val = ret[int_key]
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    raise SystemExit(
                        f"Config error: retrieval.{int_key} must be a positive integer"
                    )
                setattr(config.retrieval, int_key, val)

    if "mcp" in data:
        mcp = data["mcp"]
        if not isinstance(mcp, dict):
            raise SystemExit("Config error: [mcp] must be a table")
        unknown_mcp: set[str] = set(mcp.keys()) - {"servers"}
        if unknown_mcp:
            raise SystemExit(f"Unknown [mcp] keys: {', '.join(sorted(unknown_mcp))}")
        servers_raw = mcp.get("servers", [])
        if not isinstance(servers_raw, list):
            raise SystemExit("Config error: mcp.servers must be an array of tables")
        for i, srv in enumerate(servers_raw):
            if not isinstance(srv, dict):
                raise SystemExit(f"Config error: mcp.servers[{i}] must be a table")
            name = srv.get("name")
            if not isinstance(name, str) or not name:
                raise SystemExit(f"Config error: mcp.servers[{i}].name must be a non-empty string")
            transport = srv.get("transport", "stdio")
            if transport not in ("stdio", "tcp"):
                raise SystemExit(
                    f"Config error: mcp.servers[{i}].transport must be 'stdio' or 'tcp'"
                )
            s = McpServerConfig(name=name, transport=transport)
            if "command" in srv:
                val = srv["command"]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: mcp.servers[{i}].command must be a string")
                s.command = val
            if "args" in srv:
                val = srv["args"]
                if not isinstance(val, list):
                    raise SystemExit(f"Config error: mcp.servers[{i}].args must be an array")
                s.args = [str(a) for a in val]
            if "env" in srv:
                val = srv["env"]
                if not isinstance(val, dict):
                    raise SystemExit(f"Config error: mcp.servers[{i}].env must be a table")
                s.env = {str(k): str(v) for k, v in val.items()}
            if "host" in srv:
                val = srv["host"]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: mcp.servers[{i}].host must be a string")
                s.host = val
            if "port" in srv:
                val = srv["port"]
                if isinstance(val, bool) or not isinstance(val, int):
                    raise SystemExit(f"Config error: mcp.servers[{i}].port must be an integer")
                s.port = val
            if "domain" in srv:
                val = srv["domain"]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: mcp.servers[{i}].domain must be a string")
                s.domain = val
            if "write_tools" in srv:
                val = srv["write_tools"]
                if not isinstance(val, list):
                    raise SystemExit(f"Config error: mcp.servers[{i}].write_tools must be an array")
                s.write_tools = [str(item) for item in val]
            if "max_output_chars" in srv:
                val = srv["max_output_chars"]
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    raise SystemExit(
                        f"Config error: mcp.servers[{i}].max_output_chars "
                        "must be a positive integer"
                    )
                s.max_output_chars = val
            if "allowed_origins" in srv:
                val = srv["allowed_origins"]
                if not isinstance(val, list):
                    raise SystemExit(
                        f"Config error: mcp.servers[{i}].allowed_origins must be an array"
                    )
                s.allowed_origins = [str(item) for item in val]
            config.mcp.servers.append(s)


# 解析非负浮点数环境变量，无效时以 SystemExit 报错退出
def _parse_non_negative_float(env_key: str, raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise SystemExit(f"Config error: {env_key} must be a number, got: {raw!r}") from exc
    if val < 0:
        raise SystemExit(f"Config error: {env_key} must be >= 0, got: {raw!r}")
    return val


# 解析正浮点数环境变量，无效时以 SystemExit 报错退出
def _parse_positive_float(env_key: str, raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise SystemExit(f"Config error: {env_key} must be a number, got: {raw!r}") from exc
    if val <= 0:
        raise SystemExit(f"Config error: {env_key} must be > 0, got: {raw!r}")
    return val


# 用 SK_* 环境变量覆盖 config 中对应字段（若变量已设置）
def _apply_env(config: ShoreKeeperConfig) -> None:
    host = os.environ.get("SK_HOST")
    if host is not None:
        config.host = host

    port_str = os.environ.get("SK_PORT")
    if port_str is not None:
        try:
            config.port = int(port_str)
        except ValueError:
            raise SystemExit(f"Config error: SK_PORT must be an integer, got: {port_str!r}")

    log_level = os.environ.get("SK_LOG_LEVEL")
    if log_level is not None:
        config.logging.level = log_level

    log_file = os.environ.get("SK_LOG_FILE")
    if log_file is not None:
        config.logging.file = log_file

    log_format = os.environ.get("SK_LOG_FORMAT")
    if log_format is not None:
        config.logging.format = log_format

    max_steps_str = os.environ.get("SK_MAX_STEPS")
    if max_steps_str is not None:
        try:
            val = int(max_steps_str)
            if val <= 0:
                raise SystemExit(
                    "Config error: SK_MAX_STEPS must be a positive integer,"
                    f" got: {max_steps_str!r}"
                )
            config.agent.max_steps = val
        except ValueError:
            raise SystemExit(
                f"Config error: SK_MAX_STEPS must be an integer, got: {max_steps_str!r}"
            )

    llm_provider = os.environ.get("SK_LLM_PROVIDER")
    if llm_provider is not None:
        if llm_provider not in _ALLOWED_PROVIDERS:
            raise SystemExit(
                "Config error: SK_LLM_PROVIDER must be 'auto', 'anthropic', or "
                f"'openai_compatible', got: {llm_provider!r}"
            )
        config.llm.provider = llm_provider

    default_model = os.environ.get("SK_LLM_DEFAULT_MODEL")
    if default_model is not None:
        config.llm.default_model = default_model

    llm_api_key = os.environ.get("SK_LLM_API_KEY")
    if llm_api_key is not None:
        config.llm.api_key = llm_api_key

    llm_base_url = os.environ.get("SK_LLM_BASE_URL")
    if llm_base_url is not None:
        config.llm.base_url = llm_base_url

    llm_timeout = os.environ.get("SK_LLM_TIMEOUT_S")
    if llm_timeout is not None:
        config.llm.timeout_s = _parse_positive_float("SK_LLM_TIMEOUT_S", llm_timeout)

    trace_enabled = os.environ.get("SK_TRACE_ENABLED")
    if trace_enabled is not None:
        config.trace.enabled = trace_enabled.lower() not in ("0", "false", "no")

    trace_file = os.environ.get("SK_TRACE_FILE")
    if trace_file is not None:
        config.trace.file = trace_file

    trace_payload = os.environ.get("SK_TRACE_INCLUDE_LLM_PAYLOAD")
    if trace_payload is not None:
        config.trace.include_llm_payload = trace_payload.lower() not in ("0", "false", "no")

    perm_timeout = os.environ.get("SK_PERMISSION_TIMEOUT_S")
    if perm_timeout is not None:
        config.permission.timeout_s = _parse_non_negative_float(
            "SK_PERMISSION_TIMEOUT_S", perm_timeout
        )

    max_cost = os.environ.get("SK_MAX_COST_USD")
    if max_cost is not None:
        config.budget.max_cost_usd = _parse_non_negative_float("SK_MAX_COST_USD", max_cost)

    session_max_cost = os.environ.get("SK_SESSION_MAX_COST_USD")
    if session_max_cost is not None:
        config.budget.session_max_cost_usd = _parse_non_negative_float(
            "SK_SESSION_MAX_COST_USD", session_max_cost
        )

    max_tokens = os.environ.get("SK_MAX_TOTAL_TOKENS")
    if max_tokens is not None:
        try:
            tokens_val = int(max_tokens)
        except ValueError as exc:
            raise SystemExit(
                f"Config error: SK_MAX_TOTAL_TOKENS must be an integer, got: {max_tokens!r}"
            ) from exc
        if tokens_val < 0:
            raise SystemExit(
                f"Config error: SK_MAX_TOTAL_TOKENS must be >= 0, got: {max_tokens!r}"
            )
        config.budget.max_total_tokens = tokens_val

    run_timeout = os.environ.get("SK_RUN_TIMEOUT_S")
    if run_timeout is not None:
        config.budget.run_timeout_s = _parse_non_negative_float("SK_RUN_TIMEOUT_S", run_timeout)

    warn_ratio = os.environ.get("SK_BUDGET_WARN_RATIO")
    if warn_ratio is not None:
        warn_val = _parse_non_negative_float("SK_BUDGET_WARN_RATIO", warn_ratio)
        if warn_val > 1.0:
            raise SystemExit(
                f"Config error: SK_BUDGET_WARN_RATIO must be between 0 and 1, got: {warn_ratio!r}"
            )
        config.budget.warn_ratio = warn_val

    compact_threshold = os.environ.get("SK_COMPACT_THRESHOLD")
    if compact_threshold is not None:
        try:
            compact_threshold_val = float(compact_threshold)
            if not (0.0 <= compact_threshold_val <= 1.0):
                raise SystemExit(
                    "Config error: SK_COMPACT_THRESHOLD must be between 0 and 1, "
                    f"got: {compact_threshold!r}"
                )
            config.compaction.auto_threshold = compact_threshold_val
        except ValueError:
            raise SystemExit(
                "Config error: SK_COMPACT_THRESHOLD must be a number, "
                f"got: {compact_threshold!r}"
            )

    compact_tool_limit = os.environ.get("SK_COMPACT_TOOL_LIMIT")
    if compact_tool_limit is not None:
        try:
            compact_tool_limit_val = int(compact_tool_limit)
            if compact_tool_limit_val <= 0:
                raise SystemExit(
                    "Config error: SK_COMPACT_TOOL_LIMIT must be a positive integer, "
                    f"got: {compact_tool_limit!r}"
                )
            config.compaction.tool_result_limit = compact_tool_limit_val
        except ValueError:
            raise SystemExit(
                "Config error: SK_COMPACT_TOOL_LIMIT must be an integer, "
                f"got: {compact_tool_limit!r}"
            )

    compact_tool_keep = os.environ.get("SK_COMPACT_TOOL_KEEP")
    if compact_tool_keep is not None:
        try:
            compact_tool_keep_val = int(compact_tool_keep)
            if compact_tool_keep_val <= 0:
                raise SystemExit(
                    "Config error: SK_COMPACT_TOOL_KEEP must be a positive integer, "
                    f"got: {compact_tool_keep!r}"
                )
            config.compaction.tool_result_keep = compact_tool_keep_val
        except ValueError:
            raise SystemExit(
                "Config error: SK_COMPACT_TOOL_KEEP must be an integer, "
                f"got: {compact_tool_keep!r}"
            )

    for env_key, attr in (
        ("SK_EMBEDDING_API_URL", "embedding_api_url"),
        ("SK_EMBEDDING_API_KEY", "embedding_api_key"),
        ("SK_EMBEDDING_MODEL_NAME", "embedding_model"),
        ("SK_RERANK_API_URL", "rerank_api_url"),
        ("SK_RERANK_API_KEY", "rerank_api_key"),
        ("SK_RERANK_MODEL", "rerank_model"),
    ):
        env_val = os.environ.get(env_key)
        if env_val is not None:
            setattr(config.retrieval, attr, env_val)

    retrieval_timeout = os.environ.get("SK_RETRIEVAL_TIMEOUT_S")
    if retrieval_timeout is not None:
        config.retrieval.timeout_s = _parse_positive_float(
            "SK_RETRIEVAL_TIMEOUT_S", retrieval_timeout
        )
