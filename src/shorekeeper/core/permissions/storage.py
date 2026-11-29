from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

_DEFAULT_POLICY_PATH = Path("~/.shorekeeper/policy.toml")
_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


# 加载 policy.toml 中 [always] 节，返回 {tool_name: "allow"/"deny"}；文件不存在或损坏时返回空字典
def load_policy_file(path: Path | None = None) -> dict[str, str]:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    if not p.exists():
        return {}
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    always = data.get("always")
    if not isinstance(always, dict):
        return {}
    return {
        str(k): v
        for k, v in always.items()
        if isinstance(k, str) and v in ("allow", "deny")
    }


# 将 {tool_name: "allow"/"deny"} 写入 policy.toml，覆盖 [always] 节
def save_policy_file(always: dict[str, str], path: Path | None = None) -> None:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# ~/.shorekeeper/policy.toml",
        "# 由 sk-core 自动管理，手动编辑生效但格式须正确",
        "",
        "[always]",
    ]
    for tool, decision in sorted(always.items()):
        key = tool if _BARE_TOML_KEY_RE.match(tool) else json.dumps(tool)
        lines.append(f"{key} = {json.dumps(decision)}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
