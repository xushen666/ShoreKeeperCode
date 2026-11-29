from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

from shorekeeper.core.tool_config import ToolConfigError, read_allowed_tools
from shorekeeper.core.workspace_paths import resolve_workspace_path

log = logging.getLogger(__name__)


@dataclass
class SkillSummary:
    name: str
    description: str


@dataclass
class Skill(SkillSummary):
    system_prompt_template: str
    allowed_tools: list[str] | None = None


_FRONTMATTER_START = re.compile(r"\A---[ \t]*(?:\n|\Z)")
_FRONTMATTER_END = re.compile(r"^---[ \t]*(?:\n|\Z)", re.MULTILINE)


# 从 Skill Markdown 读取 YAML 配置、名称、描述和正文
def _read_skill_file(path: Path) -> tuple[SkillSummary, dict[str, object], str]:
    text = path.read_text(encoding="utf-8-sig")
    start = _FRONTMATTER_START.match(text)
    if start is None:
        return SkillSummary(path.stem, ""), {}, text.strip()
    end = _FRONTMATTER_END.search(text, start.end())
    if end is None:
        raise ToolConfigError(f"{path}: unterminated Skill frontmatter")
    try:
        data = yaml.safe_load(text[start.end():end.start()])
    except yaml.YAMLError as exc:
        raise ToolConfigError(f"{path}: invalid Skill YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ToolConfigError(f"{path}: Skill frontmatter must be a mapping")
    name = data.get("name", path.stem)
    description = data.get("description", "")
    if not isinstance(name, str) or not isinstance(description, str):
        raise ToolConfigError(f"{path}: Skill name and description must be strings")
    return SkillSummary(name, description.rstrip("\n")), data, text[end.end():].strip()


# 校验工具名单并构建可执行的 Skill
def _parse_skill_file(path: Path) -> Skill:
    summary, data, body = _read_skill_file(path)
    return Skill(
        name=summary.name,
        description=summary.description,
        system_prompt_template=body,
        allowed_tools=read_allowed_tools(data, path),
    )


# 按三级优先级（项目本地 > 用户全局 > 内建）查找并解析 skill
class SkillLoader:
    _BUILTIN_DIR = Path(__file__).parent / "builtin"
    _LOCAL_DIR = Path(".shorekeeper/skills")

    # 设置本次会话使用的项目目录
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 按优先级查找 skill 文件；未找到返回 None
    def resolve(self, name: str) -> Skill | None:
        path = self._find_path(name)
        return _parse_skill_file(path) if path is not None else None

    # 返回优先级最高的 Skill 文件位置
    def _find_path(self, name: str) -> Path | None:
        for path in self._search_paths(name):
            if path.exists():
                return path
        return None

    # 返回候选路径列表，同时支持扁平文件（name.md）和目录式（name/SKILL.md）两种格式
    def _search_paths(self, name: str) -> Iterator[Path]:
        local_files = (self._LOCAL_DIR / f"{name}.md", self._LOCAL_DIR / name / "SKILL.md")
        for path in local_files:
            if self._workspace_root is not None:
                path = resolve_workspace_path(path, self._workspace_root)
            yield path
        for directory in (Path("~/.shorekeeper/skills").expanduser(), self._BUILTIN_DIR):
            yield directory / f"{name}.md"
            yield directory / name / "SKILL.md"

    # 列出所有可用 skill 名称（内建 + 用户全局 + 项目本地，去重后以项目本地覆盖为准）
    def list_all(self) -> list[str]:
        seen: dict[str, None] = {}
        for d in [
            self._BUILTIN_DIR,
            Path("~/.shorekeeper/skills").expanduser(),
            resolve_workspace_path(self._LOCAL_DIR, self._workspace_root),
        ]:
            if d.exists():
                for f in sorted(d.glob("*.md")):
                    seen[f.stem] = None
                for f in sorted(d.glob("*/SKILL.md")):
                    seen[f.parent.name] = None
        return list(seen)

    # 列出补全候选的名称和描述，沿用执行时的查找顺序并跳过损坏文件
    def list_all_skills(self) -> list[SkillSummary]:
        seen: dict[str, SkillSummary] = {}
        for name in self.list_all():
            path = self._find_path(name)
            if path is not None:
                try:
                    summary, _, _ = _read_skill_file(path)
                except ToolConfigError as exc:
                    log.warning("Skipping invalid skill %s: %s", path, exc)
                    continue
                canonical = name
                if summary.name != name:
                    log.warning(
                        "Skill %s frontmatter name '%s' differs from path name '%s'",
                        path, summary.name, name,
                    )
                seen[canonical] = SkillSummary(canonical, summary.description)
        return list(seen.values())

    # 将 $ARGUMENTS 替换为用户传入的参数字符串
    def render_prompt(self, skill: Skill, arguments: str) -> str:
        return skill.system_prompt_template.replace("$ARGUMENTS", arguments)
