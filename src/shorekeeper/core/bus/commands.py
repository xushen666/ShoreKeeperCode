from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field

from shorekeeper.core.bus.events import PermissionRequestedEvent
from shorekeeper.core.session.model import SessionMode, SessionStatus
from shorekeeper.core.workspace import WorkspaceInfo


class PingCommand(BaseModel):
    type: Literal["core.ping"] = "core.ping"
    client: str


class PongResult(BaseModel):
    model: str = ""
    model_configured: bool = False
    workbench_version: int = 0
    server_version: str
    uptime_ms: int
    received_at: str  # ISO 8601


class CoreShutdownCommand(BaseModel):
    type: Literal["core.shutdown"] = "core.shutdown"


class CoreShutdownResult(BaseModel):
    status: Literal["shutting_down"] = "shutting_down"


class AgentRunCommand(BaseModel):
    type: Literal["agent.run"] = "agent.run"
    goal: str
    approval_mode: Literal["default", "deny", "read_only"] = "default"


class AgentRunResult(BaseModel):
    run_id: str


class AgentCancelCommand(BaseModel):
    type: Literal["agent.cancel"] = "agent.cancel"
    run_id: str


class AgentCancelResult(BaseModel):
    run_id: str
    cancelled: bool = True


class EventSubscribeCommand(BaseModel):
    type: Literal["event.subscribe"] = "event.subscribe"
    topics: list[str]          # fnmatch 模式，如 ["step.*", "tool.*"]
    scope: str = "global"      # "global" | "run:<run_id>"
    replay_from_run: str | None = None  # 设置则先从 events.jsonl 回放历史再接实时流


class EventSubscribeResult(BaseModel):
    subscription_id: str
    replayed_count: int = 0


class WorkspaceRegisterCommand(BaseModel):
    type: Literal["workspace.register"] = "workspace.register"
    name: str = Field(min_length=1, max_length=120)
    root: str


class WorkspaceRegisterResult(BaseModel):
    workspace: WorkspaceInfo


class WorkspaceListCommand(BaseModel):
    type: Literal["workspace.list"] = "workspace.list"


class WorkspaceListResult(BaseModel):
    workspaces: list[WorkspaceInfo]


class SessionCreateCommand(BaseModel):
    type: Literal["session.create"] = "session.create"
    mode: SessionMode = "chat"
    title: str = ""
    workspace_id: str | None = None


class SessionCreateResult(BaseModel):
    session_id: str
    status: SessionStatus


class SessionListCommand(BaseModel):
    type: Literal["session.list"] = "session.list"
    workspace_id: str | None = None


class SessionListItem(BaseModel):
    session_id: str
    mode: SessionMode
    status: SessionStatus
    title: str
    updated_at: str
    run_ids: list[str]
    busy: bool
    workspace_id: str | None = None


class SessionListResult(BaseModel):
    sessions: list[SessionListItem]


class SessionBindWorkspaceCommand(BaseModel):
    type: Literal["session.bind_workspace"] = "session.bind_workspace"
    session_id: str
    workspace_id: str


class SessionBindWorkspaceResult(BaseModel):
    session_id: str
    workspace_id: str


class SessionSendMessageCommand(BaseModel):
    type: Literal["session.send_message"] = "session.send_message"
    approval_mode: Literal["default", "read_only", "edit"] = "default"
    session_id: str
    content: str


class SessionSendMessageResult(BaseModel):
    run_id: str


class SessionControlCommand(BaseModel):
    type: Literal["session.control"] = "session.control"
    action: Literal["steer", "changes", "undo"]
    session_id: str
    run_id: str = ""
    content: str = Field(default="", max_length=32000)
    path: str | None = None


class SessionControlResult(BaseModel):
    run_id: str
    changes: dict[str, str] = Field(default_factory=dict)


class SessionGetHistoryCommand(BaseModel):
    type: Literal["session.get_history"] = "session.get_history"
    session_id: str


class SessionGetHistoryResult(BaseModel):
    messages: list[dict[str, Any]]
    session: SessionListItem | None = None
    pending_permissions: list[PermissionRequestedEvent] = Field(default_factory=list)


class SessionGetNotesCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["session.get_notes"] = "session.get_notes"
    session_id: str


class SessionSearchHistoryCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["session.search_history"] = "session.search_history"
    session_id: str
    query: str = Field(min_length=1, max_length=1200)
    history_session_ids: list[str] = Field(default_factory=list, max_length=8)
    offset: int = Field(default=0, ge=0, le=100)
    limit: int = Field(default=10, ge=1, le=20)


class SessionCloseCommand(BaseModel):
    type: Literal["session.close"] = "session.close"
    session_id: str


class SessionCloseResult(BaseModel):
    status: SessionStatus


class SessionReopenCommand(BaseModel):
    type: Literal["session.reopen"] = "session.reopen"
    session_id: str


class SessionReopenResult(BaseModel):
    session_id: str
    status: SessionStatus


class PermissionRespondCommand(BaseModel):
    type: Literal["permission.respond"] = "permission.respond"
    tool_use_id: str
    # "allow_once" | "always_allow" | "deny_once" | "always_deny"
    decision: str


class PermissionRespondResult(BaseModel):
    ok: bool = True
    status: Literal["applied", "expired"] = "applied"


class SessionCancelCommand(BaseModel):
    type: Literal["session.cancel"] = "session.cancel"
    session_id: str


class SessionCancelResult(BaseModel):
    session_id: str
    cancelled: bool = True


class SessionCompactCommand(BaseModel):
    type: Literal["session.compact"] = "session.compact"
    session_id: str
    focus: str = ""


class SessionCompactResult(BaseModel):
    summary_tokens: int
    saved_tokens: int


class KnowledgeReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    content: str | None = Field(default=None, max_length=4800)


class KnowledgeManageCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["knowledge.manage"] = "knowledge.manage"
    action: Literal[
        "status", "authorize", "automation", "memories", "save", "delete", "documents",
        "import", "remove_document", "search", "source", "rebuild", "pending", "review",
        "themes", "notes", "propose_note", "representations", "disable_representation",
        "delete_representation", "propose_theme", "history", "configure_automation",
        "changes", "undo_change",
    ]
    workspace_id: str | None = None
    scope: Literal["project", "personal"] = "project"
    session_id: str | None = None
    id: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    content: str | None = Field(default=None, max_length=4800)
    category: Literal["preference", "fact", "decision", "experience", "goal", "rule"] | None = None
    memory_revision: Literal[2] | None = None
    record_status: Literal["active", "disabled"] | None = None
    mode: Literal["review", "automatic"] | None = None
    path: str | None = Field(default=None, max_length=4096)
    query: str | None = Field(default=None, max_length=1200)
    kind: Literal["memory", "representation", "document"] | None = None
    enabled: bool | None = None
    project: bool = False
    personal: bool = False
    recipient: str | None = None
    important: bool = False
    items: list[KnowledgeReviewItem] = Field(default_factory=list, max_length=64)
    ref: dict[str, Any] | None = None
    history_session_ids: list[str] = Field(default_factory=list, max_length=8)
    offset: int = Field(default=0, ge=0, le=100)
    limit: int = Field(default=10, ge=1, le=20)


class KnowledgeManageResult(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)
    recipient: str = ""
    project: bool = False
    personal: bool = False
    important: bool = False
    automation: dict[str, Any] | None = None
    memory_revision: Literal[2] | None = None
    personal_automation: dict[str, Any] | None = None
    project_automation: dict[str, Any] | None = None
    retrieval_services: list[str] = Field(default_factory=list)
    index_status: str | None = None


class McpListCommand(BaseModel):
    type: Literal["mcp.list"] = "mcp.list"


class McpServerSummary(BaseModel):
    name: str
    connected: bool
    tool_count: int = 0
    error: str = ""


class McpListResult(BaseModel):
    servers: list[McpServerSummary] = Field(default_factory=list)


# 根据 type 字段决定命令类型的判别联合
Command = Annotated[
    PingCommand
    | CoreShutdownCommand
    | AgentRunCommand
    | AgentCancelCommand
    | EventSubscribeCommand
    | WorkspaceRegisterCommand
    | WorkspaceListCommand
    | SessionCreateCommand
    | SessionListCommand
    | SessionBindWorkspaceCommand
    | SessionSendMessageCommand
    | SessionControlCommand
    | SessionCancelCommand
    | SessionGetHistoryCommand
    | SessionGetNotesCommand
    | SessionSearchHistoryCommand
    | SessionCloseCommand
    | SessionReopenCommand
    | PermissionRespondCommand
    | SessionCompactCommand
    | KnowledgeManageCommand
    | McpListCommand,
    Discriminator("type"),
]
