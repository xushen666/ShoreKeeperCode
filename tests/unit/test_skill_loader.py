from __future__ import annotations

from pathlib import Path

import pytest

from shorekeeper.core.skills.loader import Skill, SkillLoader


# 功能：内建 review skill 应能被 SkillLoader 查找到
# 设计：直接调用 resolve("review")，不依赖文件系统之外的任何状态
def test_builtin_skill_found() -> None:
    loader = SkillLoader()
    skill = loader.resolve("review")
    assert skill is not None
    assert skill.name == "review"
    assert "审查" in skill.description or "review" in skill.description.lower()
    assert skill.system_prompt_template != ""


# 功能：内建 init / summarize / orchestrate skill 均可找到
# 设计：列举所有内建 skill 名，断言均能解析
@pytest.mark.parametrize("name", ["init", "review", "summarize", "orchestrate"])
def test_all_builtin_skills_found(name: str) -> None:
    loader = SkillLoader()
    skill = loader.resolve(name)
    assert skill is not None, f"builtin skill '{name}' not found"


# 功能：不存在的 skill 名应返回 None
# 设计：查找一个不存在的名称，断言 resolve 返回 None 而非抛异常
def test_unknown_skill_returns_none() -> None:
    loader = SkillLoader()
    result = loader.resolve("nonexistent_skill_xyz")
    assert result is None


# 功能：render_prompt 应将 $ARGUMENTS 替换为传入的参数字符串
# 设计：构造含 $ARGUMENTS 的 skill，验证 render_prompt 结果不含 "$ARGUMENTS" 且含参数值
def test_arguments_substituted() -> None:
    loader = SkillLoader()
    skill = Skill(
        name="test",
        description="test skill",
        system_prompt_template="Review this: $ARGUMENTS\nPlease be thorough.",
        allowed_tools=[],
    )
    rendered = loader.render_prompt(skill, "src/foo.py")
    assert "$ARGUMENTS" not in rendered
    assert "src/foo.py" in rendered


# 功能：frontmatter 中的 allowed_tools 列表应被正确解析
# 设计：构造含 allowed_tools 的 Markdown 文件，通过 _parse_skill_file 解析并验证结果
def test_frontmatter_parsed(tmp_path: Path) -> None:
    from shorekeeper.core.skills.loader import _parse_skill_file

    content = """\
---
name: custom
description: 自定义 skill 测试
allowed_tools:
  - read_file
  - bash
---
你是一个测试助手，目标：$ARGUMENTS
"""
    p = tmp_path / "custom.md"
    p.write_text(content, encoding="utf-8")
    skill = _parse_skill_file(p)
    assert skill.name == "custom"
    assert skill.description == "自定义 skill 测试"
    assert "read_file" in skill.allowed_tools
    assert "bash" in skill.allowed_tools
    assert "$ARGUMENTS" in skill.system_prompt_template


# 功能：无 frontmatter 的 Markdown 文件仍可加载并保留默认权限
# 设计：写入纯正文 Markdown，断言 allowed_tools 为 None
def test_no_frontmatter(tmp_path: Path) -> None:
    from shorekeeper.core.skills.loader import _parse_skill_file

    content = "你是助手，请帮助用户完成任务：$ARGUMENTS\n"
    p = tmp_path / "plain.md"
    p.write_text(content, encoding="utf-8")
    skill = _parse_skill_file(p)
    assert skill.name == "plain"
    assert skill.allowed_tools is None
    assert "你是助手" in skill.system_prompt_template


# 功能：项目本地 skill 应覆盖内建同名 skill
# 设计：在 .shorekeeper/skills/ 中写入同名文件，用 monkeypatch 修改 cwd，断言加载到的是本地版本
def test_project_overrides_global(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_skills = tmp_path / ".shorekeeper" / "skills"
    local_skills.mkdir(parents=True)
    (local_skills / "review.md").write_text(
        "---\nname: review\ndescription: local override\n---\nlocal system prompt $ARGUMENTS\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    loader = SkillLoader()
    skill = loader.resolve("review")
    assert skill is not None
    assert skill.description == "local override"
    assert "local system prompt" in skill.system_prompt_template


# 功能：目录式 Skill 保留 YAML 多行描述且只读取 allowed_tools 中的工具
# 设计：在带 UTF-8 BOM 的文件中写入内联空列表和另一个 YAML 列表，验证不同字段各自保留其含义
def test_directory_skill_yaml_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    skill_dir = tmp_path / ".shorekeeper" / "skills" / "local"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: local\ndescription: >-\n  first line\n  second line\n"
        "allowed_tools: []\nlabels:\n  - write_file\n---\nlocal prompt\n",
        encoding="utf-8-sig",
    )

    skill = SkillLoader().resolve("local")
    assert skill is not None
    assert skill.description == "first line second line"
    assert skill.allowed_tools == []
    assert skill.system_prompt_template == "local prompt"


# 功能：Skill 拒绝类型无效的名单并报告配置位置
# 设计：覆盖 YAML 空值、标量、映射、非字符串元素和空名称，使用同名内建 Skill 验证本地错误可见
@pytest.mark.parametrize("value", ["null", "write_file", "{}", "[read_file, false]", "['']"])
def test_skill_rejects_invalid_allowed_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    skill_dir = tmp_path / ".shorekeeper" / "skills"
    skill_dir.mkdir(parents=True)
    (skill_dir / "review.md").write_text(
        f"---\nallowed_tools: {value}\n---\nreview\n", encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"review\.md.*allowed_tools"):
        SkillLoader().resolve("review")


# 功能：Skill 前置配置未闭合时报告错误
# 设计：使用名单为空但缺少结束分隔符的 Markdown，验证解析会终止
def test_skill_rejects_unterminated_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    skill_dir = tmp_path / ".shorekeeper" / "skills"
    skill_dir.mkdir(parents=True)
    (skill_dir / "local.md").write_text("---\nallowed_tools: []\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"local\.md.*frontmatter"):
        SkillLoader().resolve("local")


# 功能：补全展示其他 Skill 的同时保留权限配置有误的 Skill 名称和描述
# 设计：加载含无效名单的项目 Skill，验证补全可用且实际解析仍然拒绝该配置
def test_list_skill_summaries_does_not_resolve_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    skill_dir = tmp_path / ".shorekeeper" / "skills"
    skill_dir.mkdir(parents=True)
    (skill_dir / "local.md").write_text(
        "---\nname: local\ndescription: local prompt\nallowed_tools: write_file\n---\nlocal\n",
        encoding="utf-8",
    )
    loader = SkillLoader()

    descriptions = {skill.name: skill.description for skill in loader.list_all_skills()}
    assert descriptions["local"] == "local prompt"
    assert "summarize" in descriptions
    with pytest.raises(ValueError, match=r"local\.md.*allowed_tools"):
        loader.resolve("local")
