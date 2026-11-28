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
)
_DEFAULT_BASH_DENY_RE: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pat) for pat in DEFAULT_BASH_DENY_PATTERNS
)
_PATH_PARAM_KEYS: tuple[str, ...] = ("path", "db_path", "file_path")


# 检测 bash 命令是否操作 cwd 之外路径的正则规则列表（强制触发 ASK，不可被 allow_patterns 绕过）
OUTSIDE_CWD_HEURISTICS: list[str] = [
    r"(^|\s)/[^\s]",              # absolute path
    r"(^|\s)~",                   # tilde home
    r"(^|\s)\.\.(/|$|\s)",        # parent traversal
    r"\$\{?HOME\b",               # $HOME variable
    r"\$\{?PWD\b",                # $PWD variable
    r"(^|\s|;|&&|\|\|)cd(\s|$)",  # explicit cd
]

_OUTSIDE_CWD_RE: list[re.Pattern[str]] = [re.compile(p) for p in OUTSIDE_CWD_HEURISTICS]


# 判断 bash 命令是否命中 outside-cwd 启发式规则
def matches_outside_cwd(command: str) -> bool:
    return any(pat.search(command) for pat in _OUTSIDE_CWD_RE)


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

    # Tier 2: OUTSIDE_CWD_HEURISTICS — forced ASK, not bypassable
    if command and matches_outside_cwd(command):
        return PermissionDecision.ASK

    # Tier 3: allow_patterns (bash only)
    if command:
        allow_list = list(policy.allow_patterns) + list(extra_allow_patterns)
        for pat in allow_list:
            if re.search(pat, command):
                return PermissionDecision.ALLOW

    # Tier 4: tool default
    return policy.default
