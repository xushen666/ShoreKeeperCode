from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel


class WorkspaceError(ValueError):
    pass


class WorkspaceInfo(BaseModel):
    workspace_id: str
    name: str
    root: str


# 核对路径是已经存在的本地绝对目录
def _resolve_root(root: str) -> Path:
    try:
        path = Path(root).expanduser()
    except RuntimeError as exc:
        raise WorkspaceError("无法展开工作区路径") from exc
    if not path.is_absolute():
        raise WorkspaceError("请输入工作区的绝对路径")
    if os.name == "nt" and path.drive.startswith("\\\\"):
        raise WorkspaceError("请选择本地磁盘上的工作区目录")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceError("工作区目录不存在或无法访问") from exc
    if not resolved.is_dir():
        raise WorkspaceError("工作区路径必须是目录")
    if os.name == "nt" and resolved.drive.startswith("\\\\"):
        raise WorkspaceError("请选择本地磁盘上的工作区目录")
    return resolved


class WorkspaceStore:
    # 在用户目录保存稳定项目 ID 和规范目录
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS workspaces (
                    workspace_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    root TEXT NOT NULL,
                    root_key TEXT NOT NULL UNIQUE
                )
            """)

    # 登记目录，重复选择同一目录时返回已有项目
    def register(self, name: str, root: str) -> WorkspaceInfo:
        name = name.strip()
        if not name:
            raise WorkspaceError("项目名称不能为空")
        canonical = str(_resolve_root(root))
        key = os.path.normcase(canonical)
        with closing(sqlite3.connect(self._db_path)) as db, db:
            db.execute(
                """INSERT INTO workspaces (workspace_id, name, root, root_key) VALUES (?, ?, ?, ?)
                   ON CONFLICT(root_key) DO NOTHING""",
                (f"workspace-{uuid4().hex}", name, canonical, key),
            )
            row = db.execute(
                "SELECT workspace_id, name, root FROM workspaces WHERE root_key = ?", (key,),
            ).fetchone()
        assert row is not None
        return WorkspaceInfo(workspace_id=row[0], name=row[1], root=row[2])

    # 读取所有已登记的项目，保留目录暂时不可用的记录
    def list(self) -> list[WorkspaceInfo]:
        with closing(sqlite3.connect(self._db_path)) as db:
            rows = db.execute(
                "SELECT workspace_id, name, root FROM workspaces ORDER BY name, root",
            ).fetchall()
        return [WorkspaceInfo(workspace_id=row[0], name=row[1], root=row[2]) for row in rows]

    # 由持久 ID 取得项目目录，并在使用前校验目录仍指向原位置
    def root_for(self, workspace_id: str) -> Path:
        with closing(sqlite3.connect(self._db_path)) as db:
            row = db.execute(
                "SELECT root FROM workspaces WHERE workspace_id = ?", (workspace_id,),
            ).fetchone()
        if row is None:
            raise WorkspaceError("工作区不存在")
        root = _resolve_root(row[0])
        if os.path.normcase(str(root)) != os.path.normcase(row[0]):
            raise WorkspaceError("工作区目录已指向其他位置")
        return root
