from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from shorekeeper.core.workspace_paths import is_sensitive_path


class PermissionDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


# 内置高危 destructive bash 命令正则（强制 DENY，不可被配置或缓存覆盖）
DEFAULT_BASH_DENY_PATTERNS: tuple[str, ...] = (
    r"(?:^|[;&|\n]\s*)rm\s+-[a-zA-Z]*[rR][a-zA-Z]*f?\s+"
    r"(?:/+(?:\s|\*|$)|~(?:/|\s|$)|\$HOME\b|\.\.(?:\s|$))",
    r"(?:^|[;&|\n]\s*)sudo\b",
    r"(?:^|[;&|\n]\s*)mkfs(?:\.[a-z0-9]+)?\b",
    r"(?:^|[;&|\n]\s*)dd\s+.*\bif=",
    r">\s*/dev/(?:sd[a-z]|nvme[0-9]|hd[a-z])",
    r"(?:curl|wget)\b[^|\n]*\|\s*(?:ba|z)?sh\b",
    r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:",
    r"(?:^|[;&|\n]\s*)chmod\s+-R\s+777\s+/",
    r"(?i)(?:^|[;&|\n]\s*)(?:rmdir|rd)\s+[^;&|\n]*/s(?:\s|$)",
    r"(?i)(?:^|[;&|\n]\s*)del\s+(?=[^;&|\n]*/s)(?=[^;&|\n]*/[fq])",
    r"(?i)(?:^|[;&|\n]\s*)format\s+[a-z]:",
    r"(?i)(?:^|[;&|\n]\s*)diskpart\b",
    r"(?i)(?:^|[;&|\n]\s*)reg\s+delete\b",
    r"(?i)\bremove-item\b[^;&|\n]*-recurse",
)
_DEFAULT_BASH_DENY_RE: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pat) for pat in DEFAULT_BASH_DENY_PATTERNS
)
_PATH_PARAM_KEYS: tuple[str, ...] = ("path", "db_path", "file_path")
_PATH_BOUNDARY_TOOLS: frozenset[str] = frozenset({
    "read_file", "list_dir", "grep_search", "glob_files", "write_file", "db_schema",
})


# 检测 bash 命令是否操作 cwd 之外路径的正则规则列表（强制触发 ASK，不可被 allow_patterns 绕过）
OUTSIDE_CWD_HEURISTICS: list[str] = [
    r"(^|\s)/[^\s]",              # absolute path
    r"(^|\s)~",                   # tilde home
    r"(^|\s)\.\.(/|$|\s)",        # parent traversal
    r"\$\{?HOME\b",               # $HOME variable
    r"\$\{?PWD\b",                # $PWD variable
    r"(^|\s|;|&&|\|\|)cd(\s|$)",  # explicit cd
    r"(?:^|\s)(?:[A-Za-z]:[\\/]|\\\\[^\\])",
    r"(?i)%(?:USERPROFILE|APPDATA|LOCALAPPDATA|SYSTEMROOT|WINDIR|HOMEPATH|TEMP|TMP)%",
]

_OUTSIDE_CWD_RE: list[re.Pattern[str]] = [re.compile(p) for p in OUTSIDE_CWD_HEURISTICS]
_WIN_OR_TILDE_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\[^\\]|~(?:[/\\]|$))")


# 判断 bash 命令是否命中 outside-cwd 启发式规则
def matches_outside_cwd(command: str) -> bool:
    return any(pat.search(command) for pat in _OUTSIDE_CWD_RE)


# 判断路径工具参数是否试图访问当前工作目录之外（绝对路径、家目录或上层遍历）
def matches_outside_cwd_params(tool_name: str, params: dict[str, Any]) -> bool:
    if tool_name == "bash":
        command = str(params.get("command", ""))
        return bool(command and matches_outside_cwd(command))
    if tool_name not in _PATH_BOUNDARY_TOOLS:
        return False
    for key in _PATH_PARAM_KEYS:
        raw_val = params.get(key)
        if not isinstance(raw_val, str):
            continue
        stripped = raw_val.strip()
        if not stripped:
            continue
        if Path(stripped).is_absolute() or _WIN_OR_TILDE_PATH_RE.match(stripped):
            return True
        if ".." in Path(stripped.replace("\\", "/")).parts:
            return True
    return False


@dataclass
class ToolPolicy:
    default: PermissionDecision
    allow_patterns: list[str] = field(default_factory=list)
    deny_patterns: list[str] = field(default_factory=list)


DEFAULT_POLICIES: dict[str, ToolPolicy] = {
    "bash":                  ToolPolicy(default=PermissionDecision.ASK),
    "code_exec":             ToolPolicy(default=PermissionDecision.ASK),
    "write_file":            ToolPolicy(default=PermissionDecision.ASK),
    "memory_remember":       ToolPolicy(default=PermissionDecision.ASK),
    "read_file":             ToolPolicy(default=PermissionDecision.ALLOW),
    "list_dir":              ToolPolicy(default=PermissionDecision.ALLOW),
    "grep_search":           ToolPolicy(default=PermissionDecision.ALLOW),
    "glob_files":            ToolPolicy(default=PermissionDecision.ALLOW),
    "db_schema":             ToolPolicy(default=PermissionDecision.ALLOW),
    "db_query":              ToolPolicy(default=PermissionDecision.ALLOW),
    "note_save":             ToolPolicy(default=PermissionDecision.ALLOW),
    "session_state":         ToolPolicy(default=PermissionDecision.ALLOW),
    "task_create":           ToolPolicy(default=PermissionDecision.ALLOW),
    "task_update":           ToolPolicy(default=PermissionDecision.ALLOW),
    "task_list":             ToolPolicy(default=PermissionDecision.ALLOW),
    "task_get":              ToolPolicy(default=PermissionDecision.ALLOW),
    "spawn_agent":           ToolPolicy(default=PermissionDecision.ALLOW),
    "agent_result":          ToolPolicy(default=PermissionDecision.ALLOW),
    "memory_search":         ToolPolicy(default=PermissionDecision.ALLOW),
    "episode_search":        ToolPolicy(default=PermissionDecision.ALLOW),
    "knowledge_search":      ToolPolicy(default=PermissionDecision.ALLOW),
    "document_read_section": ToolPolicy(default=PermissionDecision.ALLOW),
}

# 未在 DEFAULT_POLICIES 中登记的工具的兜底策略
_UNKNOWN_TOOL_DEFAULT = PermissionDecision.ASK

# bash 参数中展示用的关键字段映射
_PREVIEW_KEY: dict[str, str] = {
    "bash":            "command",
    "code_exec":       "code",
    "read_file":       "path",
    "write_file":      "path",
    "list_dir":        "path",
    "grep_search":     "pattern",
    "glob_files":      "pattern",
    "db_schema":       "db_path",
    "db_query":        "sql",
    "note_save":       "content",
    "session_state":   "value",
    "task_create":     "subject",
    "task_update":     "task_id",
    "spawn_agent":     "description",
    "memory_remember": "text",
}
_PREVIEW_MAX = 60


# 为权限审批事件生成人类可读的参数摘要
def param_preview(tool_name: str, params: dict[str, Any]) -> str:
    key = _PREVIEW_KEY.get(tool_name)
    if key and key in params:
        val = str(params[key])
        if len(val) > _PREVIEW_MAX:
            val = val[:_PREVIEW_MAX] + "…"
        return f"{key}={val!r}"
    snippet = str(params)
    return snippet[:_PREVIEW_MAX] if len(snippet) > _PREVIEW_MAX else snippet


# 检测 bash 命令参数中是否直接引用敏感密钥或真实环境变量文件
def _bash_references_sensitive_path(command: str) -> bool:
    for raw_token in re.split(r"""[\s"'=<>|;&]+""", command):
        token = raw_token.strip(",:")
        if not token or token.startswith("-") or "://" in token:
            continue
        if is_sensitive_path(Path(token)):
            return True
    return False


# 判断工具调用是否命中敏感文件或高危命令硬性拒绝规则（不可绕过）
def is_hard_denied(
    tool_name: str,
    params: dict[str, Any],
    *,
    extra_deny_patterns: Sequence[str] = (),
) -> bool:
    for key in _PATH_PARAM_KEYS:
        raw_val = params.get(key)
        if isinstance(raw_val, str) and raw_val.strip():
            if is_sensitive_path(Path(raw_val)):
                return True

    if tool_name == "bash":
        command = str(params.get("command", ""))
        if not command:
            return False
        if _bash_references_sensitive_path(command):
            return True
        if any(pat.search(command) for pat in _DEFAULT_BASH_DENY_RE):
            return True
        for pat in extra_deny_patterns:
            if re.search(pat, command):
                return True
    return False


# 对工具 + 参数执行多层静态策略评估，返回 ALLOW/DENY/ASK
def evaluate(
    tool_name: str,
    params: dict[str, Any],
    policy: ToolPolicy | None = None,
    *,
    extra_allow_patterns: Sequence[str] = (),
    extra_deny_patterns: Sequence[str] = (),
) -> PermissionDecision:
    if policy is None:
        policy = DEFAULT_POLICIES.get(tool_name)

    deny_list = list(policy.deny_patterns if policy is not None else ()) + list(extra_deny_patterns)
    # Tier 1: sensitive paths & destructive bash deny_patterns (forced DENY, unbypassable)
    if is_hard_denied(tool_name, params, extra_deny_patterns=deny_list):
        return PermissionDecision.DENY

    if policy is None:
        return _UNKNOWN_TOOL_DEFAULT

    command = str(params.get("command", "")) if tool_name == "bash" else ""

    # Tier 2: OUTSIDE_CWD_HEURISTICS & path boundary — forced ASK, not bypassable
    if matches_outside_cwd_params(tool_name, params):
        return PermissionDecision.ASK

    # Tier 3: allow_patterns (bash only)
    if command:
        allow_list = list(policy.allow_patterns) + list(extra_allow_patterns)
        for pat in allow_list:
            if re.search(pat, command):
                return PermissionDecision.ALLOW

    # Tier 4: tool default
    return policy.default
