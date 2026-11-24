from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from kama_claude.core.tool_config import ToolConfigError, read_allowed_tools
from kama_claude.core.workspace_paths import resolve_workspace_path


@dataclass
class AgentProfile:
    name: str
    description: str
    system_prompt: str
    allowed_tools: list[str] | None = None
    model: str = ""


# 按项目本地、用户全局、内建的顺序查找并解析角色配置
class AgentProfileLoader:
    _BUILTIN_DIR = Path(__file__).parent / "builtin"

    # 设置本次运行使用的项目目录
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 查找指定角色配置；未找到返回 None
    def load(self, name: str) -> AgentProfile | None:
        for path in self._search_paths(name):
            if path.exists():
                return self._parse(path, name)
        return None

    # 返回 [项目本地, 用户全局, 内建] 路径；load() 返回第一个存在的，项目本地优先级最高
    def _search_paths(self, name: str) -> list[Path]:
        builtin = self._BUILTIN_DIR / f"{name}.toml"
        global_ = Path("~/.kama/agents").expanduser() / f"{name}.toml"
        local = Path(".kama/agents") / f"{name}.toml"
        if self._workspace_root is not None:
            local = resolve_workspace_path(local, self._workspace_root)
        return [local, global_, builtin]

    # 解析 TOML 角色配置文件
    def _parse(self, path: Path, name: str) -> AgentProfile:
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            raise ToolConfigError(f"{path}: invalid Agent Profile TOML: {exc}") from exc
        agent = data.get("agent", {})
        if not isinstance(agent, dict):
            raise ToolConfigError(f"{path}: Agent Profile agent must be a TOML table")
        allowed_tools = read_allowed_tools(agent, path)
        return AgentProfile(
            name=name,
            description=agent.get("description", ""),
            system_prompt=agent.get("system_prompt", "").strip(),
            allowed_tools=allowed_tools,
            model=agent.get("model", ""),
        )
