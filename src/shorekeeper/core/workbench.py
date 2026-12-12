from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from difflib import unified_diff
from pathlib import Path
from tempfile import NamedTemporaryFile

from shorekeeper.core.workspace_paths import ensure_not_sensitive_path, resolve_workspace_path

MAX_BYTES = 1024 * 1024


# 只读取可安全预览的普通文本，区分空文件和不存在的文件。
def snapshot(path: Path) -> bytes | None:
    ensure_not_sensitive_path(path)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("仅支持不超过 1 MiB 的普通文本文件")
    raw = path.read_bytes()
    if b"\0" in raw:
        raise ValueError("禁止覆盖二进制文件")
    raw.decode("utf-8")
    return raw


@dataclass
class Edit:
    root: Path
    name: str
    before: bytes | None
    after: bytes

    # 在审批前保存当前版本，拒绝链接重定向和项目外路径。
    @classmethod
    def prepare(cls, root: Path, name: str, content: str) -> Edit:
        after = content.encode("utf-8")
        if b"\0" in after:
            raise ValueError("禁止写入二进制内容")
        if len(after) > MAX_BYTES:
            raise ValueError("写入内容超过 1 MiB")
        target = resolve_workspace_path(Path(name), root)
        if target != root / name or target.is_symlink():
            raise PermissionError("写入目标不能经过符号链接")
        return cls(root, str(target.relative_to(root)), snapshot(target), after)

    # 生成保留末行换行差异的统一补丁。
    def diff(self) -> str:
        old = (self.before or b"").decode().splitlines(keepends=True)
        new = self.after.decode().splitlines(keepends=True)
        source = "/dev/null" if self.before is None else f"a/{self.name}"
        lines = unified_diff(old, new, fromfile=source, tofile=f"b/{self.name}")
        return "".join(
            line if line.endswith("\n") else line + "\n\\ 末行无换行\n"
            for line in lines
        ) or ("新增空文件" if self.before is None else "内容未改变")

    # 提交与撤销都需要重新核对目录、目标和文件版本。
    def check(self, expected: bytes | None) -> Path:
        path = resolve_workspace_path(Path(self.name), self.root)
        if path != self.root / self.name or path.is_symlink() or snapshot(path) != expected:
            raise ValueError(f"{self.name} 已被修改，请重新读取")
        return path

    # 同目录临时文件替换，保留目标原权限和原始字节。
    def apply(self, *, undo: bool = False) -> None:
        expected, data = (self.after, self.before) if undo else (self.before, self.after)
        path = self.check(expected)
        if data is None:
            path.unlink()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                if expected is not None:
                    temp.chmod(path.stat().st_mode)
                self.check(expected)
                if expected is None:
                    os.link(temp, path)
                else:
                    os.replace(temp, path)
            finally:
                stream.close()
                temp.unlink(missing_ok=True)


@dataclass
class Turn:
    session_id: str
    run_id: str
    mode: str
    edits: dict[Path, Edit] = field(default_factory=dict)
    instructions: list[str] = field(default_factory=list)
    accepting: bool = False

    # 同轮多次编辑保留最初版本，拒绝吞掉用户中途作出的改动。
    def commit(self, edit: Edit) -> None:
        key = edit.root / edit.name
        previous = self.edits.get(key)
        if previous and previous.after != edit.before:
            raise ValueError("文件已被其他操作修改，请另起一轮")
        edit.apply()
        if previous:
            previous.after = edit.after
        else:
            self.edits[key] = edit

    # 仅撤销指定快照内的文件，批量操作开始前检查全部目标。
    def undo(self, name: str | None) -> None:
        targets = [e for e in self.edits.values() if name is None or e.name == name]
        if not targets:
            raise ValueError("没有可撤销的文件")
        for edit in targets:
            edit.check(edit.after)
        for edit in targets:
            edit.apply(undo=True)
            del self.edits[edit.root / edit.name]


current_turn: ContextVar[Turn | None] = ContextVar("current_turn", default=None)
