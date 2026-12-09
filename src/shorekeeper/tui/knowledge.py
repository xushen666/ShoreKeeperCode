from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from shorekeeper.core.bus.commands import KnowledgeManageResult
from shorekeeper.core.transport.socket_client import IpcError, SocketClient
from shorekeeper.core.workspace import WorkspaceInfo

_PAGES = {"memories": "Memory", "documents": "RAG", "dreaming": "Dreaming"}
_PAGE_TITLES = {
    **_PAGES, "search": "搜索结果", "status": "授权设置", "notes": "会话笔记",
    "history": "会话历史",
}
_EMPTY = {
    "memories": "还没有记忆。用「新增记忆」保存以后还会用到的信息。",
    "documents": "还没有资料。输入 Markdown、TXT 或 PDF 的文件路径后导入。",
    "dreaming": "没有待审核建议。",
    "history": "输入关键词，查找本会话已完成的轮次。",
    "search": "没有匹配的记忆或资料。可更换关键词或范围。",
}
_CATEGORIES = (
    ("事实", "fact"), ("偏好", "preference"), ("目标", "goal"), ("决定", "decision"),
    ("经验", "experience"), ("规则", "rule"),
)
_CATEGORY_LABELS = {value: label for label, value in _CATEGORIES}
_OPERATION_LABELS = {
    "add": "新增", "create": "新增", "update": "更正", "revise": "更正",
    "merge": "合并", "disable": "停用", "deactivate": "停用", "retire": "停用",
    "theme": "归档主题", "conflict": "冲突待核实", "undo": "撤销",
}
_STATUS_LABELS = {
    "active": "有效", "stale": "来源已变化", "disabled": "已停用",
    "raw": "原文", "snapshot": "已保存快照", "unavailable": "原文不可用",
}
_CHANGE_ORIGINS = {"automatic": "自动写入", "manual": "手工操作", "review": "人工审核"}
_PAGE_SIZE = 10


# 将来源快照排成可读段落，保留定位和原文
def _source_text(source: dict[str, Any]) -> str:
    identifiers = [source.get("locator") or "来源"]
    if session := source.get("session_id"):
        identifiers.append(f"会话 {session}")
    if run := source.get("run_id"):
        identifiers.append(f"运行 {run}")
    if status := _STATUS_LABELS.get(source.get("status", "")):
        identifiers.append(status)
    return "\n".join((" · ".join(identifiers), source.get("text") or "")).strip()


# 按查看所需的顺序显示来源、修改前后的正文及状态
def _details(row: dict[str, Any]) -> Text:
    ref = row.get("ref") or {}
    memory_hit = ref.get("source_kind") == "memory"
    category = row.get("category") or (row.get("title") if memory_hit else "") or ""
    operation = row.get("operation") or ""
    sources = row.get("sources") or []
    targets = {target["memory_id"]: target["revision"] for target in row.get("targets", [])}
    current = [
        f"当前版本 {record['revision']} · 建议依据版本 {targets.get(record['id'], '—')}\n"
        f"{record['content']}" for record in row.get("current", [])
    ]
    revision = row.get("revision") or ref.get("revision")
    metadata = [f"版本 {revision}"] if revision else []
    if category:
        metadata.append(_CATEGORY_LABELS.get(category, category))
    if row.get("important"):
        metadata.append("重要偏好")
    if status := _STATUS_LABELS.get(row.get("status", "")):
        metadata.append(status)
    source_notes = row.get("source_notes") or []
    related = [
        f"{note['memory_id']} · 版本 {note['revision']}"
        + (f"\n{note['text']}" if note.get("text") else "")
        for note in source_notes
    ]
    review_status = "缺少可核验的笔记来源，请重新生成主题建议。" if (
        operation == "theme" and not source_notes
    ) else ""
    fields = (
        ("名称", row.get("name") if memory_hit else row.get("title") or row.get("name")),
        ("位置", row.get("locator")),
        ("运行", row.get("run_id")),
        ("路径", row.get("path")),
        ("建议操作", _OPERATION_LABELS.get(operation, operation)),
        ("审核状态", review_status),
        ("授权来源", "先前的后台授权" if row.get("previous_automation") else ""),
        ("当前记忆", "\n\n".join(current)),
        ("建议内容" if operation else "正文", row.get("content")),
        ("理由", row.get("reason")),
        ("来源", "\n\n".join(_source_text(source) for source in sources)),
        ("变更时间", row.get("created_at")),
        ("变更方式", _CHANGE_ORIGINS.get(row.get("origin", ""), row.get("origin"))),
        ("影响记忆", "\n".join(
            f"{item['memory_id']} · 版本 {item['revision']}" for item in row.get("targets", [])
        ) if row.get("change_id") else ""),
        ("撤销", ("可撤销" if row.get("undoable") else "不可撤销") if row.get("change_id") else ""),
        ("底层记忆", "\n\n".join(related)),
        ("记录信息", " · ".join(metadata)),
    )
    detail = Text()
    for label, value in fields:
        if value:
            if detail:
                detail.append("\n\n")
            detail.append(label + "\n", style="bold")
            detail.append(str(value))
    return detail


class CitationList(OptionList):
    DEFAULT_CSS = "CitationList { height: auto; max-height: 7; margin: 0 2 1 2; }"

    # 保留当前答复的引用，并只在聊天中显示编号和位置
    def __init__(self, citations: list[dict[str, Any]]) -> None:
        super().__init__(*(
            Option(Text(f"[{item['number']}] {item['title']} · 查看来源")) for item in citations
        ))
        self.citations = citations


class KnowledgeScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close", "关闭")]
    DEFAULT_CSS = """
    KnowledgeScreen { align: center middle; }
    #knowledge-dialog {
        width: 96%; height: 96%; max-width: 108; max-height: 34;
        background: #0B1018; border: round #6CC4DC; padding: 0 1;
    }
    #knowledge-heading, #knowledge-page-header { height: 2; align-vertical: middle; }
    #knowledge-title, #knowledge-page-title {
        height: 1; width: 1fr; text-style: bold; color: #E6F1FA;
    }
    #knowledge-tabs { height: 2; border-bottom: solid #1E2E42; }
    #knowledge-heading Button, #knowledge-tabs Button, #knowledge-page-header Button {
        height: 1; min-height: 1; width: auto; min-width: 7; border: none;
        padding: 0 1; margin-left: 1; background: #121A26; color: #A9C4DC;
    }
    #knowledge-tabs Button { width: 1fr; margin-left: 0; }
    #knowledge-tabs Button.-selected-page { background: #1C324B; color: #F0F8FF; text-style: bold; }
    #knowledge-dialog Button:focus {
        text-style: bold underline; background: #234263; color: #F0F8FF;
    }
    #knowledge-nav, .knowledge-controls { height: auto; }
    #knowledge-nav { margin-top: 1; }
    #knowledge-scope { width: 15; margin-right: 1; }
    #knowledge-filters Select { width: 1fr; margin-right: 1; }
    #knowledge-nav Button { min-width: 7; }
    #knowledge-body { height: 1fr; padding-right: 1; border-left: solid #1E2E42; }
    #knowledge-body:focus { border-left: solid #8CE8FF; }
    #knowledge-list { height: auto; max-height: 7; margin: 1 0 0 0; }
    #knowledge-detail { height: auto; margin: 1 0; padding: 0 1; border-left: solid #6CC4DC; }
    #knowledge-excerpt, #knowledge-recipient, #knowledge-automation, #knowledge-empty {
        height: auto;
    }
    #knowledge-empty { margin: 1 0; color: #A9C4DC; padding: 0 1; background: #121A26; }
    #knowledge-feedback { height: auto; max-height: 3; padding: 0 1; background: #121A26; }
    #knowledge-footer { height: 1; color: #6F87A6; }
    .knowledge-controls Button {
        width: auto; min-width: 7; height: 2; min-height: 2;
        margin-right: 1; border: none !important; padding: 0 1;
    }
    .knowledge-controls Input { width: 1fr; margin-right: 1; }
    #knowledge-editor { height: auto; margin-top: 1; }
    #knowledge-status, #knowledge-dreaming, .knowledge-settings { height: auto; }
    .knowledge-settings { margin-bottom: 1; }
    .knowledge-label { height: auto; text-style: bold; }
    #knowledge-editor-options { margin-bottom: 1; }
    #knowledge-content { height: 5; }
    #knowledge-notes { height: 8; margin: 1 0; }
    #knowledge-category { width: 20; }
    #knowledge-kind { width: 18; }
    #knowledge-recipient, #knowledge-automation { margin-bottom: 1; }
    """

    # 绑定打开界面时的 IPC、项目、会话与可选的答复引用
    def __init__(
        self,
        client: SocketClient,
        workspace: WorkspaceInfo | None,
        session_id: str | None,
        *,
        citation: dict[str, Any] | None = None,
        initial_view: Literal["memories", "dreaming", "notes", "history"] = "memories",
    ) -> None:
        super().__init__()
        self._client = client
        self._workspace = workspace
        self._session_id = session_id
        self._citation = citation
        self._session_view = initial_view in {"notes", "history"}
        self._scope = "project" if workspace is not None else ""
        if self._session_view and workspace is None:
            self._scope = "personal"
        if citation and citation.get("scope") == "personal":
            self._scope = "personal"
        self._view: str = "search" if citation else initial_view
        self._main_view = "dreaming" if initial_view == "dreaming" else "memories"
        self._rows: list[dict[str, Any]] = []
        self._selected: dict[str, Any] | None = None
        self._batch: set[str] = set()
        self._drafts: dict[str, str] = {}
        self._editing: dict[str, Any] | None = None
        self._note_source: str | None = None
        self._recipient: str | None = None
        self._offset = 0
        self._changes = False
        self._automation_mode: str | None = None
        self._revision_ready = False
        self._category: str | None = None
        self._record_status = "active"
        self._confirm_action: tuple[str, str] | None = None

    # 显示作用域、管理列表、编辑器及分别保存的模型授权
    def compose(self) -> ComposeResult:
        scopes = [("个人范围", "personal")]
        title = "Session" if self._session_view else "记忆与知识库"
        if self._workspace is not None:
            scopes.insert(0, ("项目范围", "project"))
            title += f" · {self._workspace.name}"
        with Vertical(id="knowledge-dialog"):
            with Horizontal(id="knowledge-heading"):
                yield Static(title, id="knowledge-title", markup=False)
                yield Button("授权设置", id="knowledge-settings")
                yield Button("关闭", id="knowledge-close")
            with Horizontal(id="knowledge-tabs"):
                for view, label in _PAGES.items():
                    yield Button(label, id=f"knowledge-tab-{view}")
            with Horizontal(classes="knowledge-controls", id="knowledge-nav"):
                if self._scope:
                    yield Select(scopes, prompt="选择范围", value=self._scope, id="knowledge-scope")
                else:
                    yield Select(scopes, prompt="选择范围", id="knowledge-scope")
                yield Input(placeholder="搜索", id="knowledge-query")
                yield Button("搜索", id="knowledge-find")
            with Horizontal(classes="knowledge-controls", id="knowledge-memories"):
                yield Button("新增记忆", id="knowledge-new", variant="primary")
                yield Button("编辑", id="knowledge-edit", disabled=True)
                yield Button("删除", id="knowledge-delete", disabled=True)
                yield Button("重建索引", id="knowledge-rebuild")
            with VerticalScroll(id="knowledge-body"):
                with Horizontal(id="knowledge-page-header"):
                    yield Static(id="knowledge-page-title", markup=False)
                    yield Button("返回列表", id="knowledge-back")
                    yield Button("刷新", id="knowledge-refresh")
                with Horizontal(classes="knowledge-controls", id="knowledge-filters"):
                    yield Select(
                        [("全部类别", "all"), *_CATEGORIES], allow_blank=False,
                        value="all", id="knowledge-category-filter",
                    )
                    yield Select(
                        [("活动", "active"), ("已停用", "disabled")], allow_blank=False,
                        value="active", id="knowledge-record-status",
                    )
                with Horizontal(classes="knowledge-controls", id="knowledge-documents"):
                    yield Input(placeholder="文件路径 · Markdown、TXT 或 PDF", id="knowledge-path")
                    yield Button("导入", id="knowledge-import", variant="primary")
                    yield Button("移除", id="knowledge-remove-document", disabled=True)
                    yield Button("重建索引", id="knowledge-rag-rebuild")
                with Horizontal(classes="knowledge-controls", id="knowledge-search"):
                    yield Select(
                        [("记忆与资料", "all"), ("记忆", "memory"), ("资料", "document")],
                        value="memory", allow_blank=False, id="knowledge-kind",
                    )
                with Vertical(id="knowledge-dreaming"):
                    yield Static(id="knowledge-automation", markup=False)
                    with Horizontal(classes="knowledge-controls"):
                        yield Button("待审核", id="knowledge-dreaming-pending")
                        yield Button("已应用变更", id="knowledge-dreaming-changes")
                    with Horizontal(classes="knowledge-controls"):
                        yield Button("启用自动记忆", id="knowledge-save-auto")
                        yield Button("关闭自动记忆", id="knowledge-disable-auto")
                with Horizontal(classes="knowledge-controls", id="knowledge-pending"):
                    yield Button("编辑", id="knowledge-edit-candidate", disabled=True)
                    yield Button("加入批次", id="knowledge-mark", disabled=True)
                    yield Button("确认", id="knowledge-confirm", variant="success", disabled=True)
                    yield Button("拒绝", id="knowledge-reject", disabled=True)
                with Horizontal(classes="knowledge-controls", id="knowledge-changes"):
                    yield Button("撤销选中变更", id="knowledge-undo", disabled=True)
                with Vertical(id="knowledge-notes-panel", classes="knowledge-settings"):
                    yield Static("用 Shift 和方向键选中文字，再生成待审记忆。", markup=False)
                    yield TextArea(id="knowledge-notes", read_only=True, soft_wrap=True)
                    yield Button("生成待审记忆", id="knowledge-propose-note", variant="primary")
                    yield Button("在 Dreaming 查看", id="knowledge-note-dreaming")
                with Vertical(id="knowledge-status"):
                    yield Static(id="knowledge-recipient", markup=False)
                    with Vertical(id="knowledge-session-auth", classes="knowledge-settings"):
                        yield Static("当前会话可发送给模型的内容", classes="knowledge-label")
                        yield Checkbox("项目记忆和资料", id="knowledge-auth-project")
                        yield Checkbox("个人记忆和资料", id="knowledge-auth-personal")
                        yield Checkbox("预加载重要偏好", id="knowledge-auth-important")
                        yield Button("保存会话授权", id="knowledge-authorize", variant="primary")
                yield Static(id="knowledge-empty", markup=False)
                yield OptionList(id="knowledge-list")
                with Horizontal(classes="knowledge-controls", id="knowledge-paging"):
                    yield Button("上一页", id="knowledge-page-prev", disabled=True)
                    yield Button("下一页", id="knowledge-page-next", disabled=True)
                with Vertical(id="knowledge-detail"):
                    yield Static(id="knowledge-excerpt", markup=False)
                with Vertical(id="knowledge-editor"):
                    yield Static("记忆正文", classes="knowledge-label")
                    yield TextArea(id="knowledge-content", soft_wrap=True)
                    with Horizontal(classes="knowledge-controls", id="knowledge-editor-options"):
                        yield Select(_CATEGORIES, allow_blank=False, id="knowledge-category")
                        yield Checkbox("标为重要偏好", id="knowledge-important")
            with Horizontal(classes="knowledge-controls", id="knowledge-editor-actions"):
                yield Button("保存", id="knowledge-save", variant="primary")
                yield Button("类别与偏好", id="knowledge-edit-options")
                yield Button("取消编辑", id="knowledge-cancel-edit")
            yield Static(id="knowledge-feedback", markup=False)
            yield Static("Tab 焦点 · 方向键滚动 · Enter 确认 · Esc 关闭", id="knowledge-footer")

    # 载入默认列表，或直接打开从答复选择的出处
    async def on_mount(self) -> None:
        self._set_rows([])
        if self._citation is None:
            status = await self._request("status")
            self._revision_ready = status is not None and status.memory_revision == 2
        await self._load()
        if self._citation is not None:
            self.query_one("#knowledge-back", Button).focus()
        elif self._view == "notes":
            self.query_one("#knowledge-notes", TextArea).focus()
        elif self._scope:
            self.query_one("#knowledge-tab-memories", Button).focus()
        else:
            self.query_one("#knowledge-scope", Select).focus()

    # 先退出编辑或详情，再关闭管理界面。
    def action_close(self) -> None:
        if not self.is_active:
            return
        if self.query_one("#knowledge-editor").display:
            focus = "knowledge-edit" if self._editing is not None else "knowledge-new"
            if self._view == "notes":
                focus = "knowledge-propose-note"
            elif self._view == "dreaming":
                focus = "knowledge-edit-candidate"
            self._close_editor()
            self.query_one(f"#{focus}", Button).focus()
            self._feedback("")
        elif self._selected is not None:
            self._selected = None
            self._selection_changed()
            self.query_one("#knowledge-list", OptionList).focus()
        else:
            self.dismiss(None)

    # 提交只在终端界面使用的管理请求，显示明确的后台错误
    async def _request(self, action: str, **params: Any) -> KnowledgeManageResult | None:
        method = "knowledge.manage"
        if action in {"session.get_notes", "session.search_history"}:
            method = action
            request = {"session_id": self._session_id, **params}
        else:
            request = {
                "action": action,
                "scope": self._scope or "personal",
                "workspace_id": self._workspace.workspace_id if self._workspace else None,
                "session_id": self._session_id,
                **params,
            }
        try:
            response = await self._client.send_command(method, request)
            return KnowledgeManageResult.model_validate(response)
        except (IpcError, OSError) as exc:
            if self.is_mounted:
                self._feedback(str(exc))
            return None

    # 用纯文本显示操作状态
    def _feedback(self, message: str) -> None:
        feedback = self.query_one("#knowledge-feedback", Static)
        feedback.update(message)
        feedback.display = bool(message)

    # 根据当前页面呈现导航、可操作控件和空状态
    def _render_page(self) -> None:
        editing = self.query_one("#knowledge-editor").display
        self.query_one("#knowledge-editor-actions").display = editing
        standalone = self._view == "notes"
        browse = self._view in _PAGES or self._view in {"search", "history"}
        ready = self._revision_ready and bool(self._scope) and not editing
        title = "引用来源" if self._citation is not None else _PAGE_TITLES[self._view]
        if self._view == "search" and self._citation is None:
            title = f"{_PAGES[self._main_view]} · {title}"
        self.query_one("#knowledge-page-title", Static).update(title)
        self.query_one("#knowledge-page-header").disabled = editing
        self.query_one("#knowledge-back", Button).display = self._view == "search"
        settings = self.query_one("#knowledge-settings", Button)
        settings.display = not self._session_view and self._session_id is not None
        settings.disabled = editing or not self._revision_ready
        settings.label = "返回知识库" if self._view == "status" else "授权设置"
        tabs = self.query_one("#knowledge-tabs")
        tabs.display = not self._session_view and self._citation is None and not editing
        tabs.disabled = editing
        for view in _PAGES:
            tab = self.query_one(f"#knowledge-tab-{view}", Button)
            tab.set_class(view == self._main_view, "-selected-page")
        nav = self.query_one("#knowledge-nav")
        nav.display = browse and self._citation is None and not editing
        nav.disabled = editing
        history = self._view == "history"
        self.query_one("#knowledge-scope").display = not self._session_view
        query = self.query_one("#knowledge-query", Input)
        query.placeholder = "搜索当前会话历史" if history else "搜索记忆和资料"
        query.display = self._view != "dreaming" and (
            self._main_view != "memories" or self._record_status == "active" or history
        )
        query.disabled = not ready
        find = self.query_one("#knowledge-find", Button)
        find.display = query.display
        find.disabled = query.disabled
        memory_page = (
            self._view == "memories" or self._view == "search" and self._main_view == "memories"
        ) and self._citation is None
        self.query_one("#knowledge-filters").display = ready and memory_page
        self.query_one("#knowledge-memories").display = ready and memory_page
        for view in ("documents", "status"):
            self.query_one(f"#knowledge-{view}").display = self._view == view and (
                view == "status" or ready
            )
        self.query_one("#knowledge-search").display = (
            ready and query.display and self._citation is None
            and self._view in {"memories", "documents", "search"}
        )
        dreaming = self._view == "dreaming" and not editing and self._revision_ready
        self.query_one("#knowledge-dreaming").display = dreaming
        self.query_one("#knowledge-pending").display = dreaming and ready and not self._changes
        self.query_one("#knowledge-changes").display = dreaming and ready and self._changes
        self.query_one("#knowledge-paging").display = ready and (
            self._view in {"memories", "history"} or dreaming and self._changes
        ) and (self._offset > 0 or len(self._rows) >= _PAGE_SIZE)
        self.query_one("#knowledge-page-prev", Button).disabled = self._offset == 0
        self.query_one("#knowledge-page-next", Button).disabled = (
            len(self._rows) < _PAGE_SIZE or self._offset >= 100
        )
        self.query_one("#knowledge-notes-panel").display = standalone and not editing
        self.query_one("#knowledge-note-dreaming", Button).disabled = not self._revision_ready
        self.query_one("#knowledge-list").display = browse and bool(self._rows) and not editing
        empty = self.query_one("#knowledge-empty", Static)
        empty.display = (
            browse and self._revision_ready and not self._rows and not editing
            and self._citation is None
        )
        if empty.display:
            prompt = (
                _EMPTY[self._view] if self._scope
                else "先从范围菜单选择「个人范围」，再管理个人记忆与资料。"
            )
            if dreaming and self._scope and self._changes:
                prompt = "此范围还没有已应用变更。"
            elif self._view == "memories" and self._scope and self._record_status == "disabled":
                prompt = "没有符合筛选条件的停用记忆。"
            empty.update(prompt)

    # 切换工具栏，清除旧范围中的列表、选择和候选草稿
    async def _load(self, message: str = "") -> None:
        self._batch.clear()
        self._drafts.clear()
        self._set_rows([])
        self._feedback(message)
        if self._citation is not None:
            await self._show_source(self._citation["ref"])
        elif self._view == "notes":
            await self._load_notes(message)
        elif not self._revision_ready:
            self._feedback("请升级后台以使用新版记忆管理。")
        elif self._view == "status":
            await self._load_settings()
        elif self._view == "dreaming":
            await self._load_dreaming()
        elif self._scope and self._view in {"memories", "documents"}:
            self.query_one("#knowledge-empty", Static).display = False
            params = {}
            if self._view == "memories":
                params = {
                    "memory_revision": 2, "category": self._category,
                    "record_status": self._record_status, "offset": self._offset,
                    "limit": _PAGE_SIZE,
                }
            result = await self._request(self._view, **params)
            if result is not None:
                self._set_rows(result.items)
                if not message and result.index_status:
                    message = result.index_status
                self._feedback(message)

    # 加载当前会话笔记，保留原文以便选中短来源
    async def _load_notes(self, message: str) -> None:
        method = "session.get_notes" if self._revision_ready else "notes"
        result = await self._request(method)
        if result is not None:
            notes = "\n\n".join(item["content"] for item in result.items)
            self.query_one("#knowledge-notes", TextArea).text = notes
            self.query_one("#knowledge-propose-note", Button).disabled = (
                not self._revision_ready or not notes.strip()
            )
            if not notes.strip() and not message:
                self._feedback("本会话暂无笔记。")

    # 显示模型实际接收端及会话、项目的独立授权状态
    async def _load_settings(self) -> None:
        result = await self._request("status")
        if result is None:
            return
        self._recipient = result.recipient
        self.query_one("#knowledge-recipient", Static).update(
            f"模型接收端\n{self._recipient or '当前没有可用的模型接收端'}"
        )
        self.query_one("#knowledge-session-auth").display = self._session_id is not None
        self.query_one("#knowledge-auth-project", Checkbox).disabled = self._workspace is None
        for field in ("project", "personal", "important"):
            checkbox = self.query_one(f"#knowledge-auth-{field}", Checkbox)
            checkbox.value = bool(getattr(result, field))
        self._sync_important_auth_checkbox()
        self.query_one("#knowledge-authorize", Button).disabled = not self._recipient

    # 展示两个后台授权的实际状态，并加载选定范围的待审或已应用变更。
    async def _load_dreaming(self) -> None:
        result = await self._request("status")
        if result is None:
            return
        self._recipient = result.recipient
        scopes = {"personal": result.personal_automation, "project": result.project_automation}
        current = scopes.get(self._scope) or {}
        self._automation_mode = current.get("mode") if current.get("enabled") else None
        enable = self.query_one("#knowledge-save-auto", Button)
        enable.disabled = (
            not self._scope or not self._recipient or self._automation_mode == "automatic"
        )
        enable.label = "升级为自动写入" if self._automation_mode == "review" else "启用自动记忆"
        self.query_one("#knowledge-disable-auto", Button).disabled = not self._automation_mode
        self.query_one("#knowledge-dreaming-pending", Button).disabled = not self._scope
        self.query_one("#knowledge-dreaming-changes", Button).disabled = not self._scope
        lines = []
        for scope, label in (("personal", "个人"), ("project", "项目")):
            state = scopes[scope]
            if state is None:
                continue
            mode = "已关闭"
            if state.get("enabled"):
                mode = "自动写入" if state.get("mode") == "automatic" else "逐条审核"
            if state.get("running"):
                mode += " · 正在处理"
            lines.append(
                f"{label} · {mode} · 队列 {state.get('queued', 0)} · "
                f"待审 {state.get('pending_review_count', 0)}"
            )
        if error := current.get("error"):
            lines.append(str(error))
        if isinstance(next_at := current.get("next_dream_at"), (int, float)):
            lines.append(f"下次整理 {datetime.fromtimestamp(next_at).astimezone():%m-%d %H:%M}")
        lines.append(f"模型接收端 {self._recipient or '未配置'}")
        if result.retrieval_services:
            lines.append("前台检索或重建索引可发送记忆到 " + "、".join(result.retrieval_services))
        self.query_one("#knowledge-automation", Static).update("\n".join(lines))
        if self._scope:
            if self._changes:
                rows = await self._request("changes", offset=self._offset, limit=_PAGE_SIZE)
            else:
                rows = await self._request("pending", memory_revision=2)
            if rows is not None:
                self._set_rows(rows.items)

    # 当项目与个人记忆授权均未开启时，自动取消并禁用重要偏好预加载
    def _sync_important_auth_checkbox(self) -> None:
        has_scope = (
            self.query_one("#knowledge-auth-project", Checkbox).value
            or self.query_one("#knowledge-auth-personal", Checkbox).value
        )
        important_cb = self.query_one("#knowledge-auth-important", Checkbox)
        important_cb.disabled = not has_scope
        if not has_scope:
            important_cb.value = False

    # 切换授权范围复选框时联动重要偏好开关
    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id in {"knowledge-auth-project", "knowledge-auth-personal"}:
            self._sync_important_auth_checkbox()

    # 按当前视图显示记录摘要和已选中的候选
    def _set_rows(self, rows: list[dict[str, Any]]) -> None:
        self._confirm_action = None
        self._rows = rows
        self._draw_rows()
        self._selected = None
        self._close_editor()
        self._selection_changed()

    # 用纯文本绘制选项，保留键盘位置
    def _draw_rows(self) -> None:
        listing = self.query_one("#knowledge-list", OptionList)
        highlighted = listing.highlighted
        listing.clear_options()
        options: list[Option] = []
        for row in self._rows:
            if self._view == "dreaming" and self._changes:
                operation = row.get("operation", "")
                label = _OPERATION_LABELS.get(operation, operation)
                content = f"{label} · {row.get('content') or row.get('created_at', '')}"
            elif self._view == "dreaming":
                operation = row["operation"]
                label = _OPERATION_LABELS.get(operation, operation)
                content = f"{label} · {row['content'] or row['reason']}"
            elif self._view == "search":
                kind = (row.get("ref") or {}).get("source_kind", "")
                if kind == "memory":
                    content = f"记忆 · {row['content']}"
                elif kind == "representation":
                    content = f"主题 · {row['title']}"
                else:
                    content = f"资料 · {row.get('title', '')}"
            elif self._view == "history":
                content = row["content"]
            else:
                content = row.get("title") or row.get("name") or row.get("content") or row["id"]
            label = " ".join(str(content).split())[:130]
            if row.get("id") in self._batch:
                label = f"已加入 · {label}"
            if row.get("locator"):
                label = f"{label} · {row['locator']}"
            options.append(Option(Text(label)))
        listing.add_options(options)
        if self._rows:
            listing.highlighted = highlighted if highlighted is not None else 0

    # 更新当前记录详情和适用操作
    def _selection_changed(self) -> None:
        self._confirm_action = None
        row = self._selected
        detail = row
        if row and row["id"] in self._drafts:
            detail = {**row, "content": self._drafts[row["id"]]}
        self.query_one("#knowledge-detail").display = row is not None
        self.query_one("#knowledge-excerpt", Static).update(_details(detail) if detail else "")
        for action in ("edit", "delete", "remove-document", "mark"):
            self.query_one(f"#knowledge-{action}", Button).disabled = row is None
        archived = bool(row and row.get("kind") == "representation")
        other_search_kind = bool(
            row and self._view == "search" and row.get("ref", {}).get("source_kind") != "memory"
        )
        self.query_one("#knowledge-edit", Button).disabled = (
            row is None or archived or other_search_kind
        )
        self.query_one("#knowledge-delete", Button).disabled = row is None or other_search_kind
        self.query_one("#knowledge-undo", Button).disabled = not (row and row.get("undoable"))
        edit_candidate = self.query_one("#knowledge-edit-candidate", Button)
        legacy_theme = bool(row and row.get("operation") == "theme")
        edit_candidate.disabled = legacy_theme or not (row and row.get("content"))
        count = len(self._batch)
        for action, label in (("confirm", "确认"), ("reject", "拒绝")):
            button = self.query_one(f"#knowledge-{action}", Button)
            button.disabled = not (row or count)
            button.label = f"{label} {count} 项" if count else label
        legacy_in_batch = any(
            item["id"] in self._batch and item.get("operation") == "theme"
            for item in self._rows
        )
        if legacy_in_batch or (legacy_theme and not count):
            self.query_one("#knowledge-confirm", Button).disabled = True
        mark = self.query_one("#knowledge-mark", Button)
        mark.label = "移出批次" if row and row["id"] in self._batch else "加入批次"

    # 应用范围或来源筛选，个人范围由用户明确选择
    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "knowledge-scope":
            scope = str(event.value) if isinstance(event.value, str) else ""
            if scope == self._scope:
                return
            self._scope = scope
            self._offset = 0
            if self._citation is not None:
                await self._show_page(self._main_view)
            elif self._view == "search" and scope:
                await self._search()
            else:
                await self._load()
        elif (
            event.select.id == "knowledge-kind" and self._view == "search"
            and self._citation is None
        ):
            await self._search()
        elif event.select.id == "knowledge-category":
            self._update_important_option(event.value)
        elif event.select.id in {"knowledge-category-filter", "knowledge-record-status"}:
            if not isinstance(event.value, str):
                return
            category = event.value if event.value != "all" else None
            if event.select.id == "knowledge-category-filter":
                if self._category == category:
                    return
                self._category = category
            else:
                if self._record_status == event.value:
                    return
                self._record_status = event.value
            self._offset = 0
            if self._view == "search" and self._record_status == "disabled":
                await self._show_page("memories")
            elif self._view == "search":
                await self._search()
            else:
                await self._load()

    # 返回主页签并保留已选择的范围和查询文字
    async def _show_page(self, view: str) -> None:
        self._confirm_action = None
        self._citation = None
        self._view = view
        self._offset = 0
        if view in _PAGES:
            self._main_view = view
        if view in {"memories", "documents"}:
            self.query_one("#knowledge-kind", Select).value = (
                "memory" if view == "memories" else "document"
            )
        await self._load()

    # 仅偏好可以标记为预加载的重要内容
    def _update_important_option(self, category: object) -> None:
        option = self.query_one("#knowledge-important", Checkbox)
        option.disabled = category != "preference"
        if option.disabled:
            option.value = False

    # 打开选中记录详情，搜索结果按稳定引用回读
    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._close_editor()
        self._selected = self._rows[event.option_index]
        if self._view == "search":
            self._selection_changed()
            await self._show_source(self._selected["ref"])
        else:
            self._selection_changed()

    # 回读活动版本的正文及出处
    async def _show_source(self, ref: dict[str, Any]) -> None:
        self.query_one("#knowledge-detail").display = True
        excerpt = self.query_one("#knowledge-excerpt", Static)
        excerpt.update("")
        result = await self._request("source", ref=ref)
        if result is not None:
            items = result.items
            excerpt.update(_details(items[0]) if items else "来源已失效。")

    # 在当前范围执行本地搜索
    async def _search(self, message: str = "") -> None:
        if not self._scope or not self._revision_ready:
            return
        query = self.query_one("#knowledge-query", Input).value.strip()
        if not query:
            self._feedback("请输入搜索内容。")
            return
        if self._view == "history":
            await self._search_history(query, 0)
            return
        kind = self.query_one("#knowledge-kind", Select).value
        self._view = "search"
        self._citation = None
        self._set_rows([])
        self.query_one("#knowledge-empty", Static).display = False
        self._feedback("正在搜索…")
        result = await self._request(
            "search", query=query, kind=None if kind == "all" else kind,
            memory_revision=2,
            category=self._category if self._main_view == "memories" else None,
            record_status=self._record_status if self._main_view == "memories" else "active",
        )
        if result is not None:
            self._set_rows(result.items)
            self._feedback(
                message or (f"{len(self._rows)} 个结果 · Enter 查看来源" if self._rows else "")
            )

    # 查询指定页的会话历史，并在请求失败时清除旧结果。
    async def _search_history(self, query: str, offset: int) -> None:
        self._offset = offset
        self._set_rows([])
        self._feedback("正在查询会话历史…")
        result = await self._request(
            "session.search_history", query=query, offset=offset, limit=_PAGE_SIZE,
        )
        if result is not None:
            self._set_rows(result.items)
            self._feedback(
                "选中条目后按 Enter 查看历史片段" if result.items else "没有匹配的历史片段。"
            )

    # 从输入框按 Enter 提交导入或搜索
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "knowledge-path":
            await self._import_document()
        elif event.input.id == "knowledge-query":
            await self._search()

    # 导入用户明确选择的路径
    async def _import_document(self) -> None:
        path_input = self.query_one("#knowledge-path", Input)
        path = path_input.value.strip()
        if not path:
            self._feedback("请输入要导入的文件路径。")
            return
        if await self._mutate("import", "资料已导入。", path=path):
            path_input.value = ""

    # 保留修改所依据的原修订，候选正文可以在确认前编辑
    def _open_editor(self, row: dict[str, Any] | None) -> None:
        self._editing = row
        self.query_one("#knowledge-editor").display = True
        self.query_one("#knowledge-detail").display = False
        self.query_one("#knowledge-editor-options").display = False
        options = self.query_one("#knowledge-edit-options", Button)
        options.display = self._view != "dreaming"
        options.label = "记忆类别" if self._view == "notes" else "类别与偏好"
        self.query_one("#knowledge-important").display = self._view in {"memories", "search"}
        fields = row or {}
        category = fields.get("category") or "fact"
        self.query_one("#knowledge-category", Select).value = category
        self.query_one("#knowledge-important", Checkbox).value = bool(fields.get("important"))
        self._update_important_option(category)
        self._render_page()
        body = self.query_one("#knowledge-content", TextArea)
        body.text = self._drafts.get(fields.get("id", ""), fields.get("content") or "")
        body.focus()
        self._feedback("请保存或取消编辑后切换页面。")

    # 根据选中的笔记原文填写候选，允许编辑拟保存的正文
    def _propose_note(self) -> None:
        source = self.query_one("#knowledge-notes", TextArea).selected_text.strip()
        if not source:
            self._feedback("请在会话笔记中选中要作为来源的文字。")
            return
        self._note_source = source
        self._open_editor({"content": source})

    # 结束编辑并隐藏表单
    def _close_editor(self) -> None:
        self._editing = None
        self._note_source = None
        self.query_one("#knowledge-editor").display = False
        self.query_one("#knowledge-detail").display = self._selected is not None
        self._render_page()

    # 保存手工记忆或将候选编辑暂存到本次审阅
    async def _save_editor(self) -> None:
        content = self.query_one("#knowledge-content", TextArea).text.strip()
        if not content:
            self._feedback("请输入正文。")
            return
        if self._view == "dreaming" and self._editing is not None:
            self._drafts[self._editing["id"]] = content
            self.query_one("#knowledge-excerpt", Static).update(
                _details({**self._editing, "content": content})
            )
            self._close_editor()
            self._feedback("修改已暂存，确认建议时提交。")
            return
        category = self.query_one("#knowledge-category", Select).value
        if self._view == "notes" and self._note_source:
            await self._mutate(
                "propose_note", "笔记已列入待审建议，可在 Dreaming 中查看。", content=content,
                query=self._note_source, category=category, memory_revision=2,
            )
            return
        fields = self._editing or {}
        await self._mutate(
            "save", "记忆已保存。", content=content,
            id=fields.get("id"), expected_revision=fields.get("revision"),
            category=category, memory_revision=2,
            important=self.query_one("#knowledge-important", Checkbox).value,
        )

    # 提交当前批次或单条建议，保留未提交的编辑供重审
    async def _review(self, accept: bool) -> None:
        selection = self._selected
        ids = self._batch or ({selection["id"]} if selection else set())
        if accept and len(ids) > 1 and ids.intersection(self._drafts):
            self._feedback("请单独确认已编辑的建议，再确认其余批次。")
            return
        items = [{"id": item_id, **(
            {"content": self._drafts[item_id]} if accept and item_id in self._drafts else {}
        )} for item_id in sorted(ids)]
        if items:
            await self._mutate(
                "review", "审核已提交。", items=items, enabled=accept, memory_revision=2,
            )

    # 写入成功后刷新活动列表和索引状态
    async def _mutate(self, action: str, message: str, **params: Any) -> bool:
        self._feedback("正在处理…")
        result = await self._request(action, **params)
        if result is None:
            return False
        if result.index_status:
            message = f"{message} {result.index_status}"
        if self._view == "search":
            await self._search(message)
        else:
            await self._load(message)
        return True

    # 启用前确认当前范围、发送内容和接收端，关闭授权时立即生效。
    async def _configure_automation(self, enabled: bool) -> None:
        if not self._scope:
            return
        label = "个人" if self._scope == "personal" else "项目"
        key = ("automation", self._scope)
        if enabled and self._confirm_action != key:
            self._confirm_action = key
            self._feedback(
                f"将{label}范围已完成轮次的片段发送至上方接收端，"
                "合格条目可自动写入。再次按此按钮确认。"
            )
            return
        self._confirm_action = None
        await self._mutate(
            "configure_automation", "后台授权已保存。", recipient=self._recipient,
            enabled=enabled, mode="automatic",
        )

    # 根据明确的用户操作，提交管理命令或切换当前候选的批次选择
    async def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        row = self._selected
        if action == "knowledge-close":
            self.action_close()
        elif action == "knowledge-settings":
            await self._show_page(self._main_view if self._view == "status" else "status")
        elif action == "knowledge-back":
            await self._show_page(self._main_view)
            self.query_one(f"#knowledge-tab-{self._main_view}", Button).focus()
        elif action and action.startswith("knowledge-tab-"):
            view = action.removeprefix("knowledge-tab-")
            if view != self._view:
                await self._show_page(view)
        elif action == "knowledge-refresh":
            if self._view in {"search", "history"} and self._citation is None:
                await self._search()
            else:
                await self._load()
        elif action == "knowledge-new":
            self._open_editor(None)
        elif action in {"knowledge-edit", "knowledge-edit-candidate"} and row is not None:
            self._open_editor(row)
        elif action == "knowledge-cancel-edit":
            self.action_close()
        elif action == "knowledge-edit-options":
            options = self.query_one("#knowledge-editor-options")
            options.display = not options.display
            if options.display:
                self.query_one("#knowledge-category", Select).focus()
        elif action == "knowledge-save":
            await self._save_editor()
        elif action == "knowledge-delete" and row is not None:
            key = (action, str(row.get("id", "")))
            if self._confirm_action != key:
                self._confirm_action = key
                self._feedback("再次点击「删除」以确认永久删除当前记忆。")
                return
            self._confirm_action = None
            method = "delete_representation" if row.get("kind") == "representation" else "delete"
            await self._mutate(method, "记忆已删除。", id=row["id"],
                               expected_revision=row.get("revision"), memory_revision=2)
        elif action == "knowledge-remove-document" and row is not None:
            key = (action, str(row.get("id", "")))
            if self._confirm_action != key:
                self._confirm_action = key
                self._feedback("再次点击「移除」以确认删除当前资料索引。")
                return
            self._confirm_action = None
            await self._mutate("remove_document", "资料已移除。", id=row["id"],
                               expected_revision=row.get("revision"))
        elif action == "knowledge-undo" and row is not None:
            key = (action, str(row["id"]))
            if self._confirm_action != key:
                self._confirm_action = key
                self._feedback("再次按「撤销选中变更」以确认撤销。")
                return
            await self._mutate("undo_change", "变更已撤销。", id=row["id"])
        elif action in {"knowledge-page-prev", "knowledge-page-next"}:
            direction = 1 if action == "knowledge-page-next" else -1
            offset = self._offset + direction * _PAGE_SIZE
            if self._view == "history":
                query = self.query_one("#knowledge-query", Input).value.strip()
                await self._search_history(query, offset)
            else:
                self._offset = offset
                await self._load()
        elif action in {"knowledge-rebuild", "knowledge-rag-rebuild"}:
            await self._mutate("rebuild", "索引已重建。")
        elif action == "knowledge-import":
            await self._import_document()
        elif action == "knowledge-propose-note":
            self._propose_note()
        elif action == "knowledge-note-dreaming":
            self._session_view = False
            self.query_one("#knowledge-title", Static).update("记忆与知识库")
            await self._show_page("dreaming")
            self.query_one("#knowledge-tab-dreaming", Button).focus()
        elif action in {"knowledge-dreaming-pending", "knowledge-dreaming-changes"}:
            self._changes = action == "knowledge-dreaming-changes"
            self._offset = 0
            await self._load()
        elif action == "knowledge-find":
            await self._search()
        elif action == "knowledge-mark" and row is not None:
            self._batch.symmetric_difference_update({row["id"]})
            self._draw_rows()
            self._selection_changed()
        elif action in {"knowledge-confirm", "knowledge-reject"}:
            await self._review(action == "knowledge-confirm")
        elif action == "knowledge-authorize":
            fields = {field: self.query_one(f"#knowledge-auth-{field}", Checkbox).value
                      for field in ("project", "personal", "important")}
            await self._mutate("authorize", "会话授权已保存。", recipient=self._recipient, **fields)
        elif action in {"knowledge-save-auto", "knowledge-disable-auto"}:
            await self._configure_automation(action == "knowledge-save-auto")
