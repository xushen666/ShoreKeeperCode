from dataclasses import dataclass
from pathlib import Path

from shorekeeper.core.storage.sqlite_store import SQLiteStore


@dataclass(frozen=True)
class SessionAccess:
    scopes: tuple[str, ...] = ()
    important: bool = False
    revision: int = 0


class AccessStore:
    # 初始化当前会话可向指定模型发送的资料范围
    def __init__(self, database: Path | SQLiteStore) -> None:
        self._db = SQLiteStore(database) if isinstance(database, Path) else database
        with self._db.write() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_access (
                    session_id TEXT PRIMARY KEY, workspace_id TEXT, recipient TEXT NOT NULL,
                    project INTEGER NOT NULL, personal INTEGER NOT NULL,
                    important INTEGER NOT NULL, revision INTEGER NOT NULL
                )
            """)

    # 判断当前会话是否已保存过显式授权记录（防止切换模型或绑定项目后静默重置用户撤权）
    def has_record(
        self,
        session_id: str,
        workspace_id: str | None = None,
        recipient: str | None = None,
    ) -> bool:
        with self._db.connection() as db:
            row = db.execute(
                "SELECT 1 FROM session_access WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return row is not None

    # 初始化首次访问的会话授权，保留同时保存的显式选择。
    def initialize_default(
        self, session_id: str, workspace_id: str | None, recipient: str,
    ) -> SessionAccess:
        with self._db.write() as db:
            db.execute(
                "INSERT INTO session_access VALUES (?, ?, ?, ?, ?, 1, 1) "
                "ON CONFLICT(session_id) DO NOTHING",
                (
                    session_id, workspace_id, recipient,
                    workspace_id is not None, workspace_id is None,
                ),
            )
        return self.read(session_id, workspace_id, recipient)

    # 将未归属会话的既有授权平滑迁移至新绑定的工作区，保留用户原有的范围与预加载选择
    def migrate_workspace(self, session_id: str, workspace_id: str, recipient: str) -> None:
        with self._db.write() as db:
            row = db.execute(
                """SELECT workspace_id, recipient, project, personal, important
                   FROM session_access WHERE session_id = ?""",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            old_ws, old_rec, old_proj, old_pers, old_imp = row
            if old_ws is not None or old_rec != recipient:
                return
            new_proj = bool(old_proj) or bool(old_pers)
            db.execute(
                """UPDATE session_access
                   SET workspace_id = ?, project = ?, revision = revision + 1
                   WHERE session_id = ?""",
                (workspace_id, int(new_proj), session_id),
            )

    # 读取与当前工作区和接收端吻合的授权
    def read(self, session_id: str, workspace_id: str | None, recipient: str) -> SessionAccess:
        with self._db.connection() as db:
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
        with self._db.write() as db:
            db.execute(
                """INSERT INTO session_access VALUES (?, ?, ?, ?, ?, ?, 1)
                   ON CONFLICT(session_id) DO UPDATE SET
                       workspace_id = excluded.workspace_id, recipient = excluded.recipient,
                       project = excluded.project, personal = excluded.personal,
                       important = excluded.important, revision = session_access.revision + 1""",
                (session_id, workspace_id, recipient, project, personal, important),
            )
        return self.read(session_id, workspace_id, recipient)
