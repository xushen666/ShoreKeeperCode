from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass
from pathlib import Path

from shorekeeper.core.tool_config import (
    ToolConfigError,
    read_allowed_tools,
    read_disallowed_tools,
)
from shorekeeper.core.workspace_paths import resolve_workspace_path

log = logging.getLogger(__name__)


DEFAULT_BUILTIN_ROLES: frozenset[str] = frozenset({"planner", "executor", "reviewer"})


@dataclass
class AgentProfile:
    name: str
    description: str
    system_prompt: str
    allowed_tools: list[str] | None = None
    model: str = ""
    disallowed_tools: list[str] | None = None
    max_steps: int | None = None
    include_knowledge: bool = False
    output_schema: str = ""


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

    # 判断角色是否为默认停用的内建扩展角色（用户局部或全局覆盖时仍视为启用）
    def is_disabled_builtin(self, name: str) -> bool:
        if name in DEFAULT_BUILTIN_ROLES:
            return False
        for idx, path in enumerate(self._search_paths(name)):
            if path.exists():
                return idx == 2
        return False

    # 列出所有可用角色配置（按项目本地 > 用户全局 > 内建优先级去重，默认仅含启用角色）
    def list_all(self, *, include_disabled_builtin: bool = False) -> list[AgentProfile]:
        local_dir = Path(".shorekeeper/agents")
        if self._workspace_root is not None:
            local_dir = resolve_workspace_path(local_dir, self._workspace_root)
        dirs = [
            self._BUILTIN_DIR,
            Path("~/.shorekeeper/agents").expanduser(),
            local_dir,
        ]
        names: dict[str, None] = {}
        for directory in dirs:
            if directory.exists():
                for file_path in sorted(directory.glob("*.toml")):
                    names[file_path.stem] = None
        profiles: list[AgentProfile] = []
        for name in names:
            if not include_disabled_builtin and self.is_disabled_builtin(name):
                continue
            try:
                profile = self.load(name)
            except ToolConfigError as exc:
                log.warning("Skipping invalid agent profile %s: %s", name, exc)
                continue
            if profile is not None:
                profiles.append(profile)
        return profiles

    # 返回 [项目本地, 用户全局, 内建] 路径；load() 返回第一个存在的，项目本地优先级最高
    def _search_paths(self, name: str) -> list[Path]:
        builtin = self._BUILTIN_DIR / f"{name}.toml"
        global_ = Path("~/.shorekeeper/agents").expanduser() / f"{name}.toml"
        local = Path(".shorekeeper/agents") / f"{name}.toml"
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
        disallowed_tools = read_disallowed_tools(agent, path)
        max_steps = agent.get("max_steps")
        if max_steps is not None and (
            isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1
        ):
            raise ToolConfigError(f"{path}: max_steps must be an integer >= 1")
        include_knowledge = agent.get("include_knowledge", False)
        if not isinstance(include_knowledge, bool):
            raise ToolConfigError(f"{path}: include_knowledge must be a boolean")
        output_schema = agent.get("output_schema", "")
        if not isinstance(output_schema, str):
            raise ToolConfigError(f"{path}: output_schema must be a string")
        return AgentProfile(
            name=name,
            description=agent.get("description", ""),
            system_prompt=agent.get("system_prompt", "").strip(),
            allowed_tools=allowed_tools,
            model=agent.get("model", ""),
            disallowed_tools=disallowed_tools,
            max_steps=max_steps,
            include_knowledge=include_knowledge,
            output_schema=output_schema.strip(),
        )
