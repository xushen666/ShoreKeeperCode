from __future__ import annotations

from pathlib import Path


# 将相对路径解析到已登记的项目目录，并拒绝指向目录之外的路径
def resolve_workspace_path(path: Path, workspace_root: Path | None) -> Path:
    if ".." in path.parts:
        raise PermissionError(f"path traversal not allowed: {path}")
    if workspace_root is None:
        return path
    if path.anchor:
        raise PermissionError(f"workspace requires a relative path: {path}")

    root = workspace_root.resolve(strict=True)
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise PermissionError(f"path is outside the workspace: {path}")
    return target
