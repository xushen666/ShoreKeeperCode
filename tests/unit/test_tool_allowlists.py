from __future__ import annotations

import json
from pathlib import Path

import pytest
from anthropic import AsyncAnthropic
from pydantic import BaseModel

from shorekeeper.core.agents.loader import AgentProfileLoader
from shorekeeper.core.bus.events import PermissionRequestedEvent
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.provider import AnthropicProvider
from shorekeeper.core.llm.types import ToolCallBlock
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.skills.loader import SkillLoader
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.tool import SpawnAgentTool
from shorekeeper.core.task.manager import TaskManager
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry


# 创建使用真实运行依赖的子 Agent 工具
def _spawn_tool(provider: AnthropicProvider, bus: EventBus, runs_dir: Path) -> SpawnAgentTool:
    return SpawnAgentTool(
        provider=provider,
        parent_bus=bus,
        parent_run_id="parent",
        permission_manager=PermissionManager(),
        max_steps=1,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=runs_dir,
        session_id="sess-test",
    )


# 从真实 Skill 与 Agent Profile 配置构建主运行和子运行的工具注册表
def _load_registries(
    workspace: Path, provider: AnthropicProvider, configured_tools: list[str] | None,
) -> tuple[ToolRegistry, ToolRegistry]:
    skills_dir = workspace / ".shorekeeper" / "skills"
    skills_dir.mkdir(parents=True)
    agents_dir = workspace / ".shorekeeper" / "agents"
    agents_dir.mkdir(parents=True)
    skill_entry = "" if configured_tools is None else f"allowed_tools: {json.dumps(configured_tools)}\n"
    agent_entry = "" if configured_tools is None else f"allowed_tools = {json.dumps(configured_tools)}\n"
    (skills_dir / "local.md").write_text(
        f"---\nname: local\n{skill_entry}---\n生成结果。\n", encoding="utf-8",
    )
    (agents_dir / "local.toml").write_text(f"[agent]\n{agent_entry}", encoding="utf-8")

    skill = SkillLoader().resolve("local")
    assert skill is not None
    profile = AgentProfileLoader().load("local")
    assert profile is not None
    bus = EventBus()
    main = AgentRunner(ShoreKeeperConfig())._build_registry(
        TaskManager(workspace / "root-tasks"),
        run_id="parent",
        provider=provider,
        bus=bus,
        tool_whitelist=skill.allowed_tools,
    )
    child = _spawn_tool(provider, bus, workspace / "runs")._build_child_registry(
        bus, "child", profile,
    )
    return main, child


# 功能：主运行和子运行用配置名单过滤模型定义和实际工具调用
# 设计：分别加载省略、空列表与具名列表，再请求写入临时文件验证名单外的调用没有副作用
@pytest.mark.parametrize("configured_tools", [None, [], ["read_file", "not_registered"]])
async def test_tool_allowlists_control_schemas_and_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_tools: list[str] | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("原始内容", encoding="utf-8")
    async with AsyncAnthropic() as client:
        registries = _load_registries(
            tmp_path, AnthropicProvider(ShoreKeeperConfig().llm.default_model, client=client),
            configured_tools,
        )

    for registry in registries:
        names = {schema["name"] for schema in registry.tool_schemas()}
        if configured_tools is None:
            assert names == {
                "read_file", "grep_search", "glob_files", "db_schema", "db_query", "code_exec",
                "write_file", "list_dir", "bash", "task_create", "task_update",
                "task_list", "task_get", "spawn_agent", "agent_result",
            }
        else:
            assert names == set(configured_tools) - {"not_registered"}
            result = await invoke_tool(
                registry,
                ToolCallBlock(
                    id="write", name="write_file", input={"path": target.name, "content": "修改"},
                ),
                EventBus(),
                "run-test",
                permission_manager=PermissionManager(timeout_s=1),
            )
            assert result.is_error
            assert "unknown tool: write_file" in result.content
            assert target.read_text(encoding="utf-8") == "原始内容"


# 功能：名单内的写入仍等待用户审批
# 设计：用真实审批管理器处理两次写入，核对发出审批时原始文件仍在，并验证拒绝与允许的结果
async def test_listed_write_file_requires_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    async with AsyncAnthropic() as client:
        registries = _load_registries(
            tmp_path, AnthropicProvider(ShoreKeeperConfig().llm.default_model, client=client), ["write_file"],
        )

    target = tmp_path / "target.txt"
    for registry in registries:
        target.write_text("原始内容", encoding="utf-8")
        bus = EventBus()
        permissions = PermissionManager(timeout_s=1)
        pending: list[str] = []

        # 核对写入尚未发生并按预定决策处理真实审批事件
        async def respond(event: BaseModel) -> None:
            if isinstance(event, PermissionRequestedEvent):
                assert target.read_text(encoding="utf-8") == "原始内容"
                pending.append(event.tool_use_id)
                permissions.respond(event.tool_use_id, event.tool_use_id)

        bus.subscribe(respond)
        for decision in ("deny_once", "allow_once"):
            result = await invoke_tool(
                registry,
                ToolCallBlock(
                    id=decision, name="write_file", input={"path": target.name, "content": "修改"},
                ),
                bus,
                "run-test",
                permission_manager=permissions,
            )
            assert result.is_error == (decision == "deny_once")
            expected = "原始内容" if decision == "deny_once" else "修改"
            assert target.read_text(encoding="utf-8") == expected
        assert pending == ["deny_once", "allow_once"]


# 功能：子 Agent 在启动运行前拒绝类型无效的 Agent Profile
# 设计：调用实际 spawn_agent 入口，核对结果包含配置位置且未创建子运行目录
async def test_spawn_agent_rejects_invalid_profile_before_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    profile_dir = tmp_path / ".shorekeeper" / "agents"
    profile_dir.mkdir(parents=True)
    (profile_dir / "local.toml").write_text(
        '[agent]\nallowed_tools = [{name = "write_file"}]\n', encoding="utf-8",
    )
    runs_dir = tmp_path / "runs"
    async with AsyncAnthropic() as client:
        tool = _spawn_tool(
            AnthropicProvider(ShoreKeeperConfig().llm.default_model, client=client), EventBus(), runs_dir,
        )
        result = await tool.invoke({
            "description": "测试配置", "prompt": "写入文件", "subagent_type": "local",
        })

    assert result.is_error
    assert result.error_type == "schema_error"
    assert "local.toml" in result.content
    assert "allowed_tools" in result.content
    assert not runs_dir.exists()
