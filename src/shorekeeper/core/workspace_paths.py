from __future__ import annotations

from pathlib import Path

_SAFE_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist", ".schema")
_SENSITIVE_FILENAMES = frozenset({
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "kubeconfig",
    "authorized_keys",
})
_SENSITIVE_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"})
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg"})


# 判断目标路径是否指向私钥、凭证或真实环境变量等敏感文件
def is_sensitive_path(path: Path) -> bool:
    name = path.name.lower()
    if not name:
        return False
    if name == ".env":
        return True
    if name.startswith(".env."):
        return not name.endswith(_SAFE_ENV_SUFFIXES)
    if name in _SENSITIVE_FILENAMES:
        return True
    if path.suffix.lower() in _SENSITIVE_EXTENSIONS:
        return True
    parent_parts = [part.lower() for part in path.parts[:-1]]
    return any(part in _SENSITIVE_DIRS for part in parent_parts)


# 拒绝读写敏感密钥或环境变量文件，并抛出 PermissionError
def ensure_not_sensitive_path(path: Path) -> None:
    if is_sensitive_path(path):
        raise PermissionError(f"sensitive file access denied: {path}")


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
