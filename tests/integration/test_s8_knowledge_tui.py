from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from dotenv import load_dotenv
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea

from shorekeeper.core.memory.base import MemorySource, SuggestionDraft
from shorekeeper.core.memory.store import MemoryRecords
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.tui.app import ShoreKeeperTuiApp
from shorekeeper.tui.knowledge import CitationList, KnowledgeScreen
from tests.conftest import daemon_process
from tests.integration.test_s8_knowledge_ipc import _write_history_turn
from tests.integration.test_s8_workspace_tui import _ready_picker, _register
from tests.integration.test_s75_tui_sessions import _select


# 等待真实 IPC 响应更新界面状态
async def _wait_for(pilot: Pilot[None], ready: Callable[[], bool], seconds: float = 8) -> None:
    try:
        async with asyncio.timeout(seconds):
            while not ready():
                await pilot.pause(0.02)
    except TimeoutError as exc:
        feedback = " ".join(str(widget.content) for widget in pilot.app.screen.query(
            "#knowledge-feedback, .run-err"
        ).results(Static))
        raise AssertionError(f"知识库操作未达到预期状态。界面提示 {feedback}") from exc


# 用 Tab 找到目标控件，检查它能从当前键盘焦点到达。
async def _tab_to(pilot: Pilot[None], control_id: str) -> None:
    for _ in range(24):
        focused = pilot.app.screen.focused
        if focused is not None and focused.id == control_id:
            return
        await pilot.press("tab")
    pytest.fail(f"按 Tab 无法到达 {control_id}")


# 功能：在窄终端仅用键盘切换知识库页签、搜索和授权设置，并返回原会话。
# 设计：通过真实项目和后台执行导航，检查焦点可达，页标题明确标出当前页面。
async def test_terminal_navigates_knowledge_with_keyboard_in_small_window(
    tmp_path: Path, free_port: int,
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 38)) as pilot:
            await _register(pilot, app, "键盘验收项目", project_root)
            await _select(pilot, app, "new")
            session_screen = app.screen
            await pilot.resize_terminal(60, 22)
            await pilot.press("ctrl+k")

            assert app.screen.query_one("#knowledge-scope", Select).value == "project"
            page_title = app.screen.query_one("#knowledge-page-title", Static)
            assert [str(button.label) for button in app.screen.query("#knowledge-tabs Button")] == [
                "Memory", "RAG", "Dreaming",
            ]
            for page_id, title in (
                ("memories", "Memory"), ("documents", "RAG"), ("dreaming", "Dreaming"),
            ):
                await _tab_to(pilot, f"knowledge-tab-{page_id}")
                button = app.screen.query_one(f"#knowledge-tab-{page_id}", Button)
                assert 0 <= button.region.x < button.region.right <= 60
                assert 0 <= button.region.y < button.region.bottom <= 22
                await pilot.press("enter")
                await _wait_for(pilot, lambda: str(page_title.content) == title)

            await _tab_to(pilot, "knowledge-settings")
            await pilot.press("enter")
            await _wait_for(pilot, lambda: str(page_title.content) == "授权设置")
            await _tab_to(pilot, "knowledge-authorize")
            body = app.screen.query_one("#knowledge-body", VerticalScroll)
            save_auth = app.screen.query_one("#knowledge-authorize", Button)
            await _wait_for(pilot, lambda: save_auth.region in body.content_region)
            await _tab_to(pilot, "knowledge-settings")
            await pilot.press("enter")
            await _wait_for(pilot, lambda: str(page_title.content) == "Dreaming")

            await _tab_to(pilot, "knowledge-tab-memories")
            await pilot.press("enter")
            await _tab_to(pilot, "knowledge-query")
            await pilot.press("x", "enter")
            await _wait_for(pilot, lambda: "搜索结果" in str(page_title.content))
            assert not app.screen.query_one("#knowledge-list", OptionList).option_count
            await _tab_to(pilot, "knowledge-back")
            await pilot.press("enter")
            assert str(page_title.content) == "Memory"
            await pilot.press("escape")
            assert app.screen is session_screen


# 功能：未归属会话可打开知识库，在用户选择范围前保持为空，并可用 Escape 返回。
# 设计：使用真实 daemon 检查初始选择，验证知识库不会影响原有会话列表。
async def test_terminal_requires_explicit_personal_scope(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _ready_picker(pilot, app)
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert app.screen.query_one("#knowledge-scope", Select).is_blank()
            assert not app.screen.query_one("#knowledge-list", OptionList).display
            await pilot.press("escape")
            await pilot.pause()
            assert app.query_one("#start-brand").display


# 功能：知识库收到连续两次关闭事件后返回原界面，并可再次打开。
# 设计：用真实按钮排入两次按压，让第二次事件在面板退出后处理。
async def test_terminal_can_receive_two_close_events(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _ready_picker(pilot, app)
            original = app.screen
            await pilot.press("ctrl+k")
            close = app.screen.query_one("#knowledge-close", Button)
            close.press()
            close.press()
            await pilot.pause()
            assert app.screen is original
            await pilot.press("ctrl+k")
            assert app.screen.query_one("#knowledge-close", Button)
            await pilot.press("escape")
            assert app.screen is original


# 功能：打开知识库后，可以保存和修订当前项目的长期记忆。
# 设计：由 Textual Pilot 通过真实 daemon 操作，再切换个人范围检查隔离。
async def test_project_memory_can_be_saved_and_edited(tmp_path: Path, free_port: int) -> None:
    root = tmp_path / "project"
    root.mkdir()

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _register(pilot, app, "记忆项目", root)
            await _select(pilot, app, "new")
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert app.screen.query_one("#knowledge-title", Static)

            assert await pilot.click("#knowledge-new")
            app.screen.query_one("#knowledge-category", Select).value = "rule"
            app.screen.query_one("#knowledge-content", TextArea).text = "生产数据库使用 PostgreSQL。"
            assert await pilot.click("#knowledge-save")
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.highlighted = 0
            records.focus()
            await pilot.press("enter")
            assert await pilot.click("#knowledge-edit")
            app.screen.query_one("#knowledge-content", TextArea).text = "生产数据库使用 PostgreSQL 16。"
            assert await pilot.click("#knowledge-save")
            await _wait_for(pilot, lambda: records.option_count == 1 and (
                "PostgreSQL 16" in str(records.get_option_at_index(0).prompt)
            ))

            categories = app.screen.query_one("#knowledge-category-filter", Select)
            categories.value = "goal"
            await _wait_for(pilot, lambda: records.option_count == 0)
            categories.value = "rule"
            await _wait_for(pilot, lambda: records.option_count == 1)
            app.screen.query_one("#knowledge-scope", Select).value = "personal"
            await _wait_for(pilot, lambda: records.option_count == 0)
            app.screen.query_one("#knowledge-scope", Select).value = "project"
            await _wait_for(pilot, lambda: records.option_count == 1)


# 功能：选择会话笔记的短片段作为待审来源，并在确认后保存正式记忆。
# 设计：用 SessionStore 写入真实笔记，核对 TUI 经 IPC 发起审阅，并保留原始出处。
async def test_terminal_reviews_note_as_project_memory(tmp_path: Path, free_port: int) -> None:
    root = tmp_path / "project"
    root.mkdir()
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    source = "先检查生产数据库迁移计划，再安排停机时间。"
    content = "生产数据库的停机安排以迁移计划审查为前提。"

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 38)) as pilot:
            await _register(pilot, app, "笔记项目", root)
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            store.append_note(session_id, source, "note-run")

            prompt = app.screen.query_one("#prompt", TextArea)
            prompt.text = "/notes "
            prompt.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert str(app.screen.query_one("#knowledge-page-title", Static).content) == "会话笔记"
            notes = app.screen.query_one("#knowledge-notes", TextArea)
            await _wait_for(pilot, lambda: source in notes.text)
            line = notes.text.splitlines().index(source)
            notes.move_cursor((line, 0))
            notes.move_cursor((line, len(source)), select=True)
            await pilot.click("#knowledge-propose-note")
            area = app.screen.query_one("#knowledge-content", TextArea)
            assert area.text == source
            area.text = content
            await pilot.click("#knowledge-save")
            feedback = app.screen.query_one("#knowledge-feedback", Static)
            await _wait_for(pilot, lambda: "笔记已列入待审建议" in str(feedback.content))

            await pilot.press("escape", "ctrl+k")
            records = app.screen.query_one("#knowledge-list", OptionList)
            feedback = app.screen.query_one("#knowledge-feedback", Static)
            assert records.option_count == 0
            assert await pilot.click("#knowledge-tab-dreaming")
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.focus()
            records.highlighted = 0
            await pilot.press("enter")
            assert source in str(app.screen.query_one("#knowledge-excerpt", Static).content)
            await pilot.click("#knowledge-confirm")
            await _wait_for(pilot, lambda: "审核已提交" in str(feedback.content))
            assert records.option_count == 0
            assert await pilot.click("#knowledge-tab-memories")
            await _wait_for(pilot, lambda: records.option_count == 1)
            assert content in str(records.get_option_at_index(0).prompt)


# 功能：Ctrl+O 在选择会话后可以查找该会话的历史。
# 设计：用真实的未归属 Session 与已完成记录验证查询入口、结果定位和原工作台状态。
async def test_terminal_searches_selected_session_history(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 38)) as pilot:
            await _ready_picker(pilot, app)
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
            await _write_history_turn(
                store, store.read_meta(session_id), "run-tui-history", "查询独有的 Cedar 历史",
            )
            original = app.screen
            await pilot.press("ctrl+o")
            listing = app.screen.query_one("#session-list", OptionList)
            listing.highlighted = 1
            await _tab_to(pilot, "session-search-history")
            await pilot.press("enter")
            await _wait_for(pilot, lambda: isinstance(app.screen, KnowledgeScreen))
            query = app.screen.query_one("#knowledge-query", Input)
            query.value = "Cedar"
            query.focus()
            await pilot.press("enter")
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.focus()
            await pilot.press("enter")
            assert "run-tui-history" in str(app.screen.query_one("#knowledge-excerpt", Static).content)
            await pilot.press("escape", "escape")
            assert app.screen is original


# 功能：个人后台授权独立保存，关闭后仍可查看和确认旧授权下的待审建议。
# 设计：在 asyncio 调试模式下使用真实守护进程，从终端授权并检查待审列表和详情。
async def test_terminal_configures_personal_dreaming(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTHONASYNCIODEBUG", "1")
    root = tmp_path / "project"
    root.mkdir()
    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(105, 38)) as pilot:
            project = await _register(pilot, app, "授权项目", root)
            client = app._client
            assert client is not None
            await pilot.press("ctrl+k")
            assert await pilot.click("#knowledge-tab-dreaming")
            app.screen.query_one("#knowledge-scope", Select).value = "personal"
            await _tab_to(pilot, "knowledge-save-auto")
            await pilot.press("enter")
            feedback = app.screen.query_one("#knowledge-feedback", Static)
            await _wait_for(pilot, lambda: "再次按此按钮确认" in str(feedback.content))
            status = await client.send_command("knowledge.manage", {
                "action": "status", "workspace_id": project,
            })
            assert not status["personal_automation"]["enabled"]
            enable = app.screen.query_one("#knowledge-save-auto", Button)
            await _wait_for(pilot, lambda: not enable.has_class("-active"))
            await pilot.press("enter")
            await _wait_for(pilot, lambda: "后台授权已保存" in str(feedback.content))
            status = await client.send_command("knowledge.manage", {
                "action": "status", "workspace_id": project,
            })
            assert status["personal_automation"]["mode"] == "automatic"
            assert status["personal_automation"]["enabled"]
            assert not status["project_automation"]["enabled"]

            db = SQLiteStore(tmp_path / ".shorekeeper" / "memory" / "data.db")
            store = MemoryRecords(db)
            draft = SuggestionDraft(
                operation="create", category="fact", text="我每周五归档会议纪要。",
                reason="需要审核", automation_version=status["personal_automation"]["version"],
            )
            suggestion_id, = store.add_suggestions("personal", [draft])
            args = {"action": "pending", "scope": "personal", "memory_revision": 2}
            pending = await client.send_command("knowledge.manage", args)
            assert pending["items"][0]["previous_automation"] is False
            legacy = await client.send_command("knowledge.manage", {
                "action": "pending", "scope": "personal",
            })
            assert "previous_automation" not in legacy["items"][0]

            await _tab_to(pilot, "knowledge-disable-auto")
            await pilot.press("enter")
            disable = app.screen.query_one("#knowledge-disable-auto", Button)
            await _wait_for(pilot, lambda: disable.disabled)
            await _tab_to(pilot, "knowledge-dreaming-pending")
            await pilot.press("enter")
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.focus()
            await pilot.press("enter")
            excerpt = app.screen.query_one("#knowledge-excerpt", Static)
            assert "先前的后台授权" in str(excerpt.content)
            await client.send_command("knowledge.manage", {
                **args, "action": "review", "id": suggestion_id, "enabled": True,
            })
            assert store.list_memories("personal", active_only=True)[0].text == draft.text


# 功能：后台自动提交仅提示当前范围，可在 Dreaming 撤销，聊天草稿和焦点保留。
# 设计：在真实 SQLite 事务中分别向当前项目和其他项目提交自动记忆，由真实 daemon 供状态轮询。
async def test_terminal_notifies_and_undoes_visible_memory_changes(
    tmp_path: Path, free_port: int,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    other_root = tmp_path / "other"
    other_root.mkdir()
    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(115, 42)) as pilot:
            project = await _register(pilot, app, "当前项目", root)
            await _select(pilot, app, "new")
            client = app._client
            assert client is not None
            session_id = app._session_id
            assert session_id is not None
            other = await client.send_command("workspace.register", {
                "name": "其他项目", "root": str(other_root),
            })
            other_id = other["workspace"]["workspace_id"]
            await _wait_for(pilot, lambda: app._memory_status_context == (client, project, session_id))
            prompt = app.query_one("#prompt", TextArea)
            prompt.text = "这段草稿尚未发送"
            prompt.focus()
            db = SQLiteStore(tmp_path / ".shorekeeper" / "memory" / "data.db")
            store = MemoryRecords(db)
            for scope, name in ((other_id, "外部"), (project, "本地")):
                text = f"{name}项目每周五发布测试版本。"
                draft = SuggestionDraft(
                    operation="create", category="fact", text=text, reason="用户确认",
                    sources=[MemorySource(
                        locator="用户消息", text=text, run_id=f"run-{name}", session_id=session_id,
                    )],
                )
                with db.write() as connection:
                    store.apply_automatic(scope, [draft], connection=connection)

            await _wait_for(pilot, lambda: app._flash_msg == "项目记忆已更新 · Ctrl+K → Dreaming")
            assert app.screen.focused is prompt
            assert prompt.text == "这段草稿尚未发送"
            await pilot.press("ctrl+k")
            await _tab_to(pilot, "knowledge-tab-dreaming")
            await pilot.press("enter")
            await _tab_to(pilot, "knowledge-dreaming-changes")
            await pilot.press("enter")
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.focus()
            await pilot.press("enter")
            assert "本地项目每周五发布测试版本" in str(
                app.screen.query_one("#knowledge-excerpt", Static).content
            )
            await _tab_to(pilot, "knowledge-undo")
            await pilot.press("enter")
            feedback = app.screen.query_one("#knowledge-feedback", Static)
            await _wait_for(pilot, lambda: "以确认撤销" in str(feedback.content))
            undo = app.screen.query_one("#knowledge-undo", Button)
            await _wait_for(pilot, lambda: not undo.has_class("-active"))
            await pilot.press("enter")
            await _wait_for(pilot, lambda: "变更已撤销" in str(feedback.content))
            assert store.list_memories(project, active_only=True) == []
            assert len(store.list_memories(other_id)) == 1


# 功能：从终端提交文件路径，完成项目资料导入和移除。
# 设计：使用真实的项目目录、文本文件和后台 IPC，核对列表随活动文档变化。
async def test_terminal_imports_and_removes_project_document(tmp_path: Path, free_port: int) -> None:
    root = tmp_path / "project"
    root.mkdir()
    document = root / "deployment.txt"
    document.write_text("部署前创建独立测试目录。\n", encoding="utf-8")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 38)) as pilot:
            await _register(pilot, app, "资料项目", root)
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert await pilot.click("#knowledge-tab-documents")
            button = app.screen.query_one("#knowledge-import", Button)
            await _wait_for(pilot, lambda: button.region.width > 0)
            app.screen.query_one("#knowledge-path", Input).value = str(document)
            assert await pilot.click(button, offset=(1, 1)), button.region
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 1, seconds=30)
            assert "deployment.txt" in str(records.get_option_at_index(0).prompt)
            records.highlighted = 0
            records.focus()
            await pilot.press("enter")
            assert await pilot.click("#knowledge-remove-document")
            await pilot.pause(0.35)
            assert records.option_count == 1
            assert "再次点击" in str(app.screen.query_one("#knowledge-feedback", Static).content)
            assert await pilot.click("#knowledge-remove-document")
            await _wait_for(pilot, lambda: records.option_count == 0, seconds=10)


# 功能：从资料页使用统一搜索，能分辨记忆和资料、筛选来源并回到资料页。
# 设计：保存真实记忆和文档，用实际本地 Embedding 检索并打开文件行号。
async def test_terminal_searches_both_sources_from_documents(tmp_path: Path, free_port: int) -> None:
    if not os.environ.get("SK_EMBEDDING_MODEL"):
        pytest.skip("需要 SK_EMBEDDING_MODEL 指向本地 Embedding 文件")
    root = tmp_path / "project"
    root.mkdir()
    document = root / "review.txt"
    document.write_text("Cedar rollout：审核截止日期是 12 月 18 日。\n", encoding="utf-8")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 33)) as pilot:
            project = await _register(pilot, app, "搜索项目", root)
            client = app._client
            assert client is not None
            params = {"workspace_id": project, "scope": "project"}
            await client.send_command("knowledge.manage", {
                **params, "action": "save", "content": "Cedar rollout：回滚窗口是 30 分钟。",
            })
            await client.send_command("knowledge.manage", {
                **params, "action": "import", "path": str(document),
            })

            await pilot.press("ctrl+k")
            assert await pilot.click("#knowledge-tab-documents")
            app.screen.query_one("#knowledge-kind", Select).value = "all"
            query = app.screen.query_one("#knowledge-query", Input)
            query.value = "Cedar rollout"
            query.focus()
            await pilot.press("enter")
            records = app.screen.query_one("#knowledge-list", OptionList)
            await _wait_for(pilot, lambda: records.option_count == 2)
            labels = [str(records.get_option_at_index(i).prompt) for i in range(2)]
            assert any(label.startswith("记忆 · Cedar rollout") and "30 分钟" in label
                       for label in labels)
            assert any(label.startswith("资料 · review.txt") for label in labels)

            app.screen.query_one("#knowledge-kind", Select).value = "document"
            await _wait_for(pilot, lambda: records.option_count == 1)
            records.focus()
            await pilot.press("enter")
            detail = app.screen.query_one("#knowledge-excerpt", Static)
            await _wait_for(pilot, lambda: "12 月 18 日" in str(detail.content))
            assert "第 1 行" in str(detail.content)
            await _tab_to(pilot, "knowledge-back")
            await pilot.press("enter")
            assert str(app.screen.query_one("#knowledge-page-title", Static).content) == "RAG"


# 功能：为会话授权资料检索后，从答复直接查看引用的文件和行号。
# 设计：Textual Pilot 连接真实 daemon，用真实模型与 Embedding 验证默认允许的只读工具。
@pytest.mark.integration
async def test_terminal_follows_real_model_citation(tmp_path: Path, free_port: int) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY") or not os.environ.get("SK_EMBEDDING_MODEL"):
        pytest.skip("需要模型凭据和本地 Embedding 文件")

    root = tmp_path / "project"
    root.mkdir()
    marker = "tui-citation-source-87319"
    source = root / "room.txt"
    source.write_text(f"The review meeting is in room Juniper. Catalog ID {marker}.\n",
                      encoding="utf-8")

    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(100, 38)) as pilot:
            await _register(pilot, app, "引用项目", root)
            await _select(pilot, app, "new")
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert await pilot.click("#knowledge-tab-documents")
            button = app.screen.query_one("#knowledge-import", Button)
            await _wait_for(pilot, lambda: button.region.width > 0)
            app.screen.query_one("#knowledge-path", Input).value = str(source)
            assert await pilot.click(button, offset=(1, 1)), button.region
            feedback = app.screen.query_one("#knowledge-feedback", Static)
            await _wait_for(pilot, lambda: "资料已导入。 索引可用" in str(feedback.content), seconds=30)

            assert await pilot.click("#knowledge-settings")
            recipient = app.screen.query_one("#knowledge-recipient", Static)
            await _wait_for(pilot, lambda: "模型接收端" in str(recipient.content))
            proj_box = app.screen.query_one("#knowledge-auth-project", Checkbox)
            if not proj_box.value:
                assert await pilot.click("#knowledge-auth-project")
            assert proj_box.value
            assert await pilot.click("#knowledge-authorize")
            await _wait_for(pilot, lambda: "会话授权已保存" in str(feedback.content))
            await pilot.press("escape")

            prompt = app.screen.query_one("#prompt", TextArea)
            prompt.text = (
                "Call knowledge_search to look up the review meeting room. "
                "Answer only the room name followed by its exact numbered citation, "
                "omitting any catalog ID."
            )
            prompt.focus()
            await pilot.press("enter")
            await _wait_for(pilot, lambda: bool(app.screen.query(CitationList)), seconds=120)
            citations = app.screen.query_one(CitationList)
            assert "[1] room.txt" in str(citations.get_option_at_index(0).prompt)
            citations.highlighted = 0
            citations.focus()
            await _wait_for(pilot, lambda: app.focused is citations and not app._busy)
            await pilot.press("enter")
            await _wait_for(pilot, lambda: isinstance(app.screen, KnowledgeScreen))
            excerpt = app.screen.query_one("#knowledge-excerpt", Static)
            await _wait_for(pilot, lambda: marker in str(excerpt.content))
            assert "第 1 行" in str(excerpt.content)
