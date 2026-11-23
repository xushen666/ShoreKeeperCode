from __future__ import annotations

from pathlib import Path

import pytest

from kama_claude.core.agents.loader import AgentProfileLoader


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


# 功能：内建三种角色均可加载
# 设计：参数化测试所有内建角色名
@pytest.mark.parametrize("role", ["planner", "executor", "reviewer"])
def test_all_builtin_roles_found(role: str) -> None:
    loader = AgentProfileLoader()
    profile = loader.load(role)
    assert profile is not None, f"builtin role '{role}' not found"
    assert profile.allowed_tools  # 每个内建角色都有 allowed_tools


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
# 设计：在 .kama/agents/ 中写入同名 TOML，monkeypatch cwd，断言加载到本地版本
def test_project_overrides_builtin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_agents = tmp_path / ".kama" / "agents"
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
    profile_dir = tmp_path / ".kama" / "agents"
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
    profile_dir = tmp_path / ".kama" / "agents"
    profile_dir.mkdir(parents=True)
    (profile_dir / "planner.toml").write_text(
        f"[agent]\nallowed_tools = {value}\n", encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"planner\.toml.*allowed_tools"):
        AgentProfileLoader().load("planner")
