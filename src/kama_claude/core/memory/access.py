from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, connect


@dataclass(frozen=True)
class SessionAccess:
    scopes: tuple[str, ...] = ()
    important: bool = False
    revision: int = 0


class AccessStore:
    # 初始化当前会话可向指定模型发送的资料范围
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_access (
                    session_id TEXT PRIMARY KEY, workspace_id TEXT, recipient TEXT NOT NULL,
                    project INTEGER NOT NULL, personal INTEGER NOT NULL,
                    important INTEGER NOT NULL, revision INTEGER NOT NULL
                )
            """)

    # 为每次读取和更新打开独立 SQLite 连接
    def _connect(self) -> Connection:
        return connect(self._path)

    # 读取与当前工作区和接收端吻合的授权
    def read(self, session_id: str, workspace_id: str | None, recipient: str) -> SessionAccess:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT project, personal, important, revision FROM session_access
                   WHERE session_id = ? AND workspace_id IS ? AND recipient = ?""",
                (session_id, workspace_id, recipient),
            ).fetchone()
        if row is None:
            return SessionAccess()
        project, personal, important, revision = row
        scopes = tuple(
            key for key, allowed in ((workspace_id, project), ("personal", personal))
            if key is not None and allowed
        )
        return SessionAccess(scopes, bool(important), int(revision))

    # 保存明确选择的范围并使既有运行的授权版本失效
    def configure(
        self, session_id: str, workspace_id: str | None, recipient: str,
        project: bool, personal: bool, important: bool,
    ) -> SessionAccess:
        if project and workspace_id is None:
            raise ValueError("会话需要归入项目才能授权项目资料")
        if important and not (project or personal):
            raise ValueError("预加载需要授权至少一个资料范围")
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO session_access VALUES (?, ?, ?, ?, ?, ?, 1)
                   ON CONFLICT(session_id) DO UPDATE SET
                       workspace_id = excluded.workspace_id, recipient = excluded.recipient,
                       project = excluded.project, personal = excluded.personal,
                       important = excluded.important, revision = session_access.revision + 1""",
                (session_id, workspace_id, recipient, project, personal, important),
            )
        return self.read(session_id, workspace_id, recipient)
