from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import StoreError, content_hash

MemoryCategory = Literal["fact", "decision", "preference", "experience", "goal", "rule"]
MemoryKind = Literal["episodic", "semantic", "procedural"]
SuggestionOperation = Literal["create", "update", "disable", "merge", "theme"]
MemoryStatus = Literal["active", "disabled"]
MAX_MEMORY_BYTES = 4096

_EPHEMERAL_HINTS = (
    "临时调试",
    "本次临时",
    "刚刚打印",
    "temporary debug",
    "tmp var",
    "one-off",
)


# 规范化正文并限制保存及检索的字节数。
def checked_text(text: str) -> str:
    text = text.strip()
    if not text or len(text.encode("utf-8")) > MAX_MEMORY_BYTES:
        raise StoreError("记忆正文需要在 1 字节至 4 KiB 之间")
    return text


class WriteGateInput(BaseModel):
    text: str
    memory_type: MemoryKind = "semantic"
    category: MemoryCategory = "fact"
    durable: bool = True
    reusable: bool = True
    confirmed: bool = False
    is_conflict: bool = False


class WriteGateDecision(BaseModel):
    allowed: bool
    requires_review: bool
    reasons: list[str] = Field(default_factory=list)


# 校验长期记忆四项写入门禁：长期稳定、以后有用、已经确认、不含敏感信息。
def check_write_gate(item: WriteGateInput) -> WriteGateDecision:
    reasons: list[str] = []
    text = item.text.strip()
    if not text or len(text.encode("utf-8")) > MAX_MEMORY_BYTES:
        reasons.append("记忆正文长度必须在 1 字节至 4 KiB 之间")
    if has_credential(text):
        reasons.append("内容包含凭证或敏感信息，禁止写入长期记忆")
    lowered = text.casefold()
    if not item.durable or any(hint in lowered for hint in _EPHEMERAL_HINTS):
        reasons.append("内容属于临时状态，不符合长期稳定要求")
    if not item.reusable:
        reasons.append("内容在后续会话中缺乏复用价值")
    if not item.confirmed:
        reasons.append("内容尚未经过用户确认或已验证事实支撑")
    if reasons:
        return WriteGateDecision(allowed=False, requires_review=True, reasons=reasons)
    requires_review = (
        item.is_conflict or item.memory_type == "procedural" or item.category == "rule"
    )
    return WriteGateDecision(allowed=True, requires_review=requires_review, reasons=[])


class MemorySource(BaseModel):
    session_id: str | None = None
    run_id: str | None = None
    text: str = ""
    content_hash: str = ""
    locator: str = "用户录入"

    @model_validator(mode="after")
    # 核对来源快照的大小和指纹。
    def _validate_snapshot(self) -> Self:
        if len(self.text.encode("utf-8")) > MAX_MEMORY_BYTES:
            raise ValueError("记忆来源超过 4 KiB")
        digest = content_hash(self.text)
        if self.content_hash and self.content_hash != digest:
            raise ValueError("记忆来源指纹不符")
        self.content_hash = digest
        return self


class MemoryRecord(BaseModel):
    memory_id: str
    scope: str
    text: str
    category: MemoryCategory
    status: MemoryStatus = "active"
    revision: int
    updated_at: str
    important: bool = False
    sources: list[MemorySource] = Field(default_factory=list)
    edited: bool = False
    valid_until: str | None = None


class EpisodeRecord(BaseModel):
    episode_id: str
    scope: str
    summary: str
    problem: str = ""
    outcome: Literal["success", "failed", "partial"] = "success"
    lesson: str = ""
    session_id: str | None = None
    run_id: str | None = None
    status: Literal["active", "disabled"] = "active"
    importance: float = 0.6
    access_count: int = 0
    last_accessed_at: str
    created_at: str
    updated_at: str


class ProceduralRule(BaseModel):
    rule_id: str
    scope: str
    title: str
    trigger_condition: str
    instruction: str
    status: Literal["active", "disabled"] = "active"
    priority: float = 0.7
    revision: int = 1
    updated_at: str
    source_episodes: list[str] = Field(default_factory=list)


class MemoryTarget(BaseModel):
    memory_id: str
    revision: int = Field(ge=1)


class MemoryChange(BaseModel):
    change_id: str
    scope: str
    operation: str
    origin: str
    created_at: str
    targets: list[MemoryTarget]
    undoable: bool
    content: str = ""
    sources: list[MemorySource] = Field(default_factory=list)


class NoteRef(BaseModel, frozen=True):
    memory_id: str
    revision: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class MemoryRepresentation(BaseModel):
    representation_id: str
    scope: str
    title: str
    content: str
    source_notes: list[NoteRef] = Field(min_length=1, max_length=20)
    related_ids: list[str] = Field(default_factory=list)
    status: Literal["active", "stale", "disabled"] = "active"
    revision: int
    updated_at: str


class SuggestionDraft(BaseModel):
    operation: SuggestionOperation
    text: str = ""
    category: MemoryCategory = "fact"
    reason: str = Field(min_length=1, max_length=1000)
    sources: list[MemorySource] = Field(default_factory=list, max_length=20)
    targets: list[MemoryTarget] = Field(default_factory=list, max_length=20)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    source_notes: list[NoteRef] = Field(default_factory=list, max_length=20)
    representation_target: MemoryTarget | None = None
    automation_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    # 校验建议操作的目标和正文，同时允许读取旧版待审主题。
    def _validate_operation(self) -> Self:
        count = len(self.targets)
        if len({target.memory_id for target in self.targets}) != count:
            raise ValueError("建议目标重复")
        if self.operation == "create" and count:
            raise ValueError("新增建议不能包含目标修订")
        if self.operation in {"update", "disable"} and count != 1:
            raise ValueError("更新和停用建议需要一个目标修订")
        if self.operation == "merge" and count < 2:
            raise ValueError("合并建议至少需要两个目标修订")
        if self.operation != "theme" and (
            self.source_notes or self.title or self.representation_target
        ):
            raise ValueError("仅主题建议可设置主题来源及修订")
        if len({ref.memory_id for ref in self.source_notes}) != len(self.source_notes):
            raise ValueError("主题来源重复")
        if self.operation == "disable":
            if self.text.strip():
                raise ValueError("停用建议不使用新正文")
        else:
            self.text = checked_text(self.text)
        return self


class SuggestionRecord(SuggestionDraft):
    suggestion_id: str
    scope: str
    current: list[MemoryRecord] = Field(default_factory=list)
    stale: bool = False
