from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

SessionStatus = Literal["active", "waiting_for_input", "closed"]
SessionMode = Literal["one_shot", "chat"]


@dataclass
class Session:
    id: str
    mode: SessionMode
    status: SessionStatus
    title: str
    created_at: str
    updated_at: str
    run_ids: list[str] = field(default_factory=list)
    workspace_id: str | None = None
    project_history_start: int | None = None
    spent_cost_usd: float = 0.0

    # 将 Session 转为可写入 meta.json 的普通 dict
    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "mode": self.mode,
            "status": self.status,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "run_ids": list(self.run_ids),
            "workspace_id": self.workspace_id,
        }
        if self.project_history_start is not None:
            data["project_history_start"] = self.project_history_start
        if self.spent_cost_usd > 0:
            data["spent_cost_usd"] = round(self.spent_cost_usd, 8)
        return data

    # 从 meta.json 的 dict 还原 Session 对象
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        workspace_id = data.get("workspace_id")
        if workspace_id is not None and (not isinstance(workspace_id, str) or not workspace_id):
            raise ValueError("会话的工作区 ID 无效")
        run_ids = [str(value) for value in data.get("run_ids", [])]
        history_start = data.get("project_history_start")
        if history_start is not None and (
            workspace_id is None or type(history_start) is not int
            or not 0 <= history_start <= len(run_ids)
        ):
            raise ValueError("会话的项目历史起点无效")
        raw_cost = data.get("spent_cost_usd", 0.0)
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)) or raw_cost < 0:
            raise ValueError("会话累计成本无效")
        return cls(
            id=str(data["id"]),
            mode=data["mode"],
            status=data["status"],
            title=str(data.get("title", "")),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
            run_ids=run_ids,
            workspace_id=workspace_id,
            project_history_start=history_start,
            spent_cost_usd=float(raw_cost),
        )
