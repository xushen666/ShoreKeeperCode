from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from anthropic import AsyncAnthropic
from pydantic import BaseModel

from shorekeeper.core.agents.loader import AgentProfileLoader
from shorekeeper.core.bus.events import RunStartedEvent, StepStartedEvent
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.provider import AnthropicProvider
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.skills.loader import SkillLoader
from shorekeeper.core.subagent.tool import SpawnAgentTool
from shorekeeper.core.task.manager import TaskManager
from shorekeeper.core.tools.builtin import BashTool, ListDirTool, ReadFileTool, WriteFileTool


# 功能：同时运行的文件工具分别使用自己的项目目录。
# 设计：两个目录放置同名文件，通过真实注册表读写并检查进程目录。
async def test_registry_uses_its_workspace_for_files(tmp_path: Path) -> None:
    daemon_directory = Path.cwd()
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    for root in (alpha, beta):
        root.mkdir()
        (root / "shared.txt").write_text(root.name, encoding="utf-8")

    runner = AgentRunner(ShoreKeeperConfig())
    alpha_tools = runner._build_registry(TaskManager(tmp_path / "tasks-a"), workspace_root=alpha)
    beta_tools = runner._build_registry(TaskManager(tmp_path / "tasks-b"), workspace_root=beta)
    alpha_read = alpha_tools.get("read_file")
    beta_read = beta_tools.get("read_file")
    alpha_write = alpha_tools.get("write_file")
    beta_list = beta_tools.get("list_dir")
    assert alpha_read is not None and beta_read is not None
    assert alpha_write is not None and beta_list is not None
    first, second = await asyncio.gather(
        alpha_read.invoke({"path": "shared.txt"}),
        beta_read.invoke({"path": "shared.txt"}),
    )
    assert (first.content, second.content) == ("alpha", "beta")
    await alpha_write.invoke({"path": "created.txt", "content": "workspace alpha"})
    assert (alpha / "created.txt").read_text(encoding="utf-8") == "workspace alpha"
    assert "shared.txt" in (await beta_list.invoke({})).content
    assert "created.txt" not in (await beta_list.invoke({})).content
    assert Path.cwd() == daemon_directory


# 功能：工作区内的文件工具拒绝绝对路径和访问父目录的相对路径。
# 设计：目录外保留真实文件，调用三个工具并检查文件内容没有变化。
async def test_file_tools_reject_paths_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("原始内容", encoding="utf-8")

    for bad_path in (str(outside), "../private.txt"):
        with pytest.raises(PermissionError):
            await ReadFileTool(workspace_root=workspace).invoke({"path": bad_path})
        with pytest.raises(PermissionError):
            await WriteFileTool(workspace_root=workspace).invoke({"path": bad_path, "content": "更新"})
    for bad_path in (str(tmp_path), ".."):
        with pytest.raises(PermissionError):
            await ListDirTool(workspace_root=workspace).invoke({"path": bad_path})
    assert outside.read_text(encoding="utf-8") == "原始内容"


# 功能：Shell 在选中的项目目录启动。
# 设计：执行真实系统命令取得子进程目录，核对 daemon 所在目录不受影响。
async def test_shell_starts_in_workspace(tmp_path: Path) -> None:
    daemon_directory = Path.cwd()
    command = "cd" if os.name == "nt" else "pwd"
    result = await BashTool(workspace_root=tmp_path).invoke({"command": command})
    assert not result.is_error
    assert Path(result.content.strip()) == tmp_path
    assert Path.cwd() == daemon_directory


# 功能：Skill 与角色加载器读取选定项目的配置。
# 设计：在两个项目写入同名配置，并验证名称补全和提示正文分别来自对应目录。
def test_project_loaders_select_workspace_local_configuration(tmp_path: Path) -> None:
    for name in ("alpha", "beta"):
        workspace = tmp_path / name
        skills = workspace / ".shorekeeper" / "skills"
        skills.mkdir(parents=True)
        (skills / "workspace-check.md").write_text(name, encoding="utf-8")
        profiles = workspace / ".shorekeeper" / "agents"
        profiles.mkdir()
        (profiles / "workspace-check.toml").write_text(
            f'[agent]\nsystem_prompt = "{name}"\n', encoding="utf-8",
        )
        skill_loader = SkillLoader(workspace_root=workspace)
        skill = skill_loader.resolve("workspace-check")
        assert skill is not None
        assert skill.system_prompt_template == name
        assert "workspace-check" in skill_loader.list_all()
        profile = AgentProfileLoader(workspace_root=workspace).load("workspace-check")
        assert profile is not None
        assert profile.system_prompt == name


# 功能：子 Agent 的文件工具继承父运行的工作区。
# 设计：使用真实 SDK 客户端和注册表构造子 Agent，直接执行其文件工具。
async def test_child_registry_inherits_parent_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "child.txt").write_text("project child", encoding="utf-8")
    runner = AgentRunner(ShoreKeeperConfig())
    bus = EventBus()
    async with AsyncAnthropic() as client:
        parent = runner._build_registry(
            TaskManager(tmp_path / "tasks"),
            workspace_root=workspace,
            run_id="parent",
            provider=AnthropicProvider(ShoreKeeperConfig().llm.default_model, client=client),
            bus=bus,
        )
        spawn = parent.get("spawn_agent")
        assert isinstance(spawn, SpawnAgentTool)
        child = spawn._build_child_registry(EventBus(), "child", None)
        read = child.get("read_file")
        assert read is not None
        assert (await read.invoke({"path": "child.txt"})).content == "project child"


# 功能：并行运行的事件文件只记录各自的运行事件。
# 设计：使用共享事件总线并在真实模型请求前挂起两轮，然后取消并检查磁盘事件。
async def test_run_event_files_are_isolated(tmp_path: Path) -> None:
    bus = EventBus()
    first_ready = asyncio.Event()
    both_ready = asyncio.Event()
    started: set[str] = set()

    # 在每轮调用模型前挂起，等两轮都已经启动再取消。
    async def pause_at_model_call(event: BaseModel) -> None:
        if isinstance(event, RunStartedEvent):
            started.add(event.run_id)
        if isinstance(event, StepStartedEvent):
            if event.run_id == "run-alpha":
                first_ready.set()
            else:
                both_ready.set()
            await asyncio.Future()

    bus.subscribe(pause_at_model_call)
    async with AsyncAnthropic() as client:
        config = ShoreKeeperConfig()
        runner = AgentRunner(
            config, bus=bus, runs_dir=tmp_path,
            provider=AnthropicProvider(config.llm.default_model, client=client),
        )
        first = asyncio.create_task(runner.run("alpha", run_id="run-alpha"))
        second = None
        try:
            await asyncio.wait_for(first_ready.wait(), timeout=5)
            second = asyncio.create_task(runner.run("beta", run_id="run-beta"))
            await asyncio.wait_for(both_ready.wait(), timeout=5)
        finally:
            tasks = [first] if second is None else [first, second]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert started == {"run-alpha", "run-beta"}
    for run_id in started:
        log_file = tmp_path / run_id / "events.jsonl"
        events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert {event["run_id"] for event in events} == {run_id}
        assert {event["type"] for event in events} >= {"run.started", "run.finished"}
