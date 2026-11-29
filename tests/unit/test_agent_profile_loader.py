from __future__ import annotations

from pathlib import Path

import pytest

from shorekeeper.core.agents.loader import AgentProfileLoader


# 功能：内建 planner 角色配置应能被 AgentProfileLoader 加载
# 设计：直接调用 load("planner")，验证关键字段非空
def test_builtin_planner_found() -> None:
    loader = AgentProfileLoader()
    profile = loader.load("planner")
    assert profile is not None
    assert profile.name == "planner"
    assert profile.system_prompt != ""
    assert profile.allowed_tools is not None
    assert "read_file" in profile.allowed_tools


# 功能：内建六种角色均可加载
# 设计：参数化测试所有内建角色名并检查核心权限字段
@pytest.mark.parametrize(
    "role",
    ["planner", "executor", "reviewer", "explorer", "researcher", "critic"],
)
def test_all_builtin_roles_found(role: str) -> None:
    loader = AgentProfileLoader()
    profile = loader.load(role)
    assert profile is not None, f"builtin role '{role}' not found"
    assert profile.allowed_tools  # 每个内建角色都有 allowed_tools
    assert profile.disallowed_tools and "spawn_agent" in profile.disallowed_tools
    assert profile.max_steps is not None and profile.max_steps >= 1


# 功能：未知角色名应返回 None
# 设计：查找不存在的角色，断言返回 None 而非抛异常
def test_unknown_role_returns_none() -> None:
    loader = AgentProfileLoader()
    result = loader.load("nonexistent_role_xyz")
    assert result is None


# 功能：TOML 角色配置文件应被正确解析
# 设计：写入临时 TOML 文件，通过 _parse 解析并验证所有字段
def test_toml_parsed(tmp_path: Path) -> None:
    content = """\
[agent]
description = "测试角色"
system_prompt = "你是测试助手。"
allowed_tools = ["read_file", "bash"]
model = "claude-sonnet-4-6"
"""
    p = tmp_path / "tester.toml"
    p.write_text(content, encoding="utf-8")
    loader = AgentProfileLoader()
    profile = loader._parse(p, "tester")
    assert profile.name == "tester"
    assert profile.description == "测试角色"
    assert profile.system_prompt == "你是测试助手。"
    assert profile.allowed_tools == ["read_file", "bash"]
    assert profile.model == "claude-sonnet-4-6"


# 功能：项目本地角色配置应覆盖内建同名配置
# 设计：在 .shorekeeper/agents/ 中写入同名 TOML，monkeypatch cwd，断言加载到本地版本
def test_project_overrides_builtin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_agents = tmp_path / ".shorekeeper" / "agents"
    local_agents.mkdir(parents=True)
    (local_agents / "planner.toml").write_text(
        '[agent]\ndescription = "local planner"\nsystem_prompt = "local prompt"\n'
        'allowed_tools = ["list_dir"]\nmodel = ""\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    loader = AgentProfileLoader()
    profile = loader.load("planner")
    assert profile is not None
    assert profile.description == "local planner"
    assert profile.allowed_tools == ["list_dir"]


# 功能：Agent Profile 保留省略名单和显式空名单两种配置
# 设计：从真实的项目 TOML 加载两种配置，直接核对 allowed_tools
@pytest.mark.parametrize(("entry", "expected"), [("", None), ("allowed_tools = []\n", [])])
def test_profile_preserves_optional_allowed_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, expected: list[str] | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    profile_dir = tmp_path / ".shorekeeper" / "agents"
    profile_dir.mkdir(parents=True)
    (profile_dir / "local.toml").write_text(f"[agent]\n{entry}", encoding="utf-8")

    profile = AgentProfileLoader().load("local")
    assert profile is not None
    assert profile.allowed_tools == expected


# 功能：Agent Profile 拒绝类型无效的名单并报告配置位置
# 设计：覆盖 TOML 标量、映射、非字符串元素和空名称，使用同名内建角色验证本地错误可见
@pytest.mark.parametrize("value", ['"write_file"', "{}", '["read_file", false]', '[""]'])
def test_profile_rejects_invalid_allowed_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    profile_dir = tmp_path / ".shorekeeper" / "agents"
    profile_dir.mkdir(parents=True)
    (profile_dir / "planner.toml").write_text(
        f"[agent]\nallowed_tools = {value}\n", encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"planner\.toml.*allowed_tools"):
        AgentProfileLoader().load("planner")


# 功能：list_all 应按项目本地优先合并去重并返回全部角色扩展字段
# 设计：在临时项目目录新增自定义角色并覆盖内建 explorer，验证列表包含所有角色且使用本地描述
def test_list_all_merges_and_parses_extended_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    local_dir = tmp_path / ".shorekeeper" / "agents"
    local_dir.mkdir(parents=True)
    (local_dir / "explorer.toml").write_text(
        '[agent]\ndescription = "custom explorer"\nsystem_prompt = "scan"\n'
        'allowed_tools = ["read_file"]\ndisallowed_tools = ["write_file"]\n'
        'model = "claude-haiku-4-5-20251001"\nmax_steps = 4\n'
        'include_knowledge = false\noutput_schema = "research"\n',
        encoding="utf-8",
    )
    (local_dir / "paper_reader.toml").write_text(
        '[agent]\ndescription = "论文精读"\nsystem_prompt = "总结论文"\n'
        'include_knowledge = true\nmax_steps = 5\n',
        encoding="utf-8",
    )

    profiles = {p.name: p for p in AgentProfileLoader().list_all()}
    assert {"planner", "executor", "reviewer", "explorer", "paper_reader"} <= set(profiles)
    assert "researcher" not in profiles
    assert "critic" not in profiles
    all_profiles = {
        p.name: p for p in AgentProfileLoader().list_all(include_disabled_builtin=True)
    }
    assert {
        "planner", "executor", "reviewer", "explorer", "researcher", "critic", "paper_reader",
    } <= set(all_profiles)
    assert profiles["explorer"].description == "custom explorer"
    assert profiles["explorer"].disallowed_tools == ["write_file"]
    assert profiles["explorer"].max_steps == 4
    assert profiles["explorer"].output_schema == "research"
    assert profiles["paper_reader"].include_knowledge is True


# 功能：非法的 max_steps 与 disallowed_tools 配置应被拒绝并指出文件路径
# 设计：分别传入布尔值/0 和非列表值，验证抛出 ToolConfigError
@pytest.mark.parametrize(
    ("field_line", "pattern"),
    [
        ("max_steps = 0\n", r"max_steps"),
        ("max_steps = true\n", r"max_steps"),
        ('disallowed_tools = "bash"\n', r"disallowed_tools"),
    ],
)
def test_profile_rejects_invalid_extended_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field_line: str, pattern: str
) -> None:
    monkeypatch.chdir(tmp_path)
    local_dir = tmp_path / ".shorekeeper" / "agents"
    local_dir.mkdir(parents=True)
    (local_dir / "bad.toml").write_text(f"[agent]\n{field_line}", encoding="utf-8")

    with pytest.raises(ValueError, match=pattern):
        AgentProfileLoader().load("bad")
