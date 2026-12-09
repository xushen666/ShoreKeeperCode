from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scripts.review_agent_patch import _BATCH_BYTES, _review_batches

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "review_agent_patch.py"


# 运行 Git 并返回未经换行或文本转换的输出。
def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        [
            "git", "-c", "user.name=Review Test", "-c", "user.email=review@example.invalid",
            "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false",
            "-c", f"core.hooksPath={repo / 'no-hooks'}", *args,
        ],
        cwd=repo,
        capture_output=True,
        timeout=30,
        check=True,
    ).stdout


# 用独立目录及环境变量运行真实审查入口。
def _review(tmp_path: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("SK_")}
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        env.pop(key, None)
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), **settings)
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(_SCRIPT), "review.diff"],
        cwd=tmp_path,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )


# 功能：无模型凭证时明确跳过自动审查。
# 设计：独立目录无差异文件和模型配置，确认跳过发生在读取差异和模型调用之前。
def test_review_skips_without_credentials(tmp_path: Path) -> None:
    completed = _review(tmp_path)
    assert completed.returncode == 0
    assert "没有设置模型凭证，跳过自动审查" in completed.stdout


# 功能：显式选择的模型协议要求对应凭证。
# 设计：只提供 OpenAI 协议的合成密钥，确认 Anthropic 审查在调用前停止且输出不包含该值。
def test_review_requires_credentials_for_selected_provider(tmp_path: Path) -> None:
    placeholder = "review-test-placeholder"
    completed = _review(
        tmp_path,
        OPENAI_API_KEY=placeholder,
        SK_LLM_PROVIDER="anthropic",
    )
    assert completed.returncode == 1
    assert "缺少 anthropic 对应的模型凭证" in completed.stderr
    assert placeholder not in completed.stdout + completed.stderr


# 功能：较大的 Git 差异按完整文件分组，重组后字节完全一致。
# 设计：生成真实大差异，覆盖需要转义的路径、重命名、二进制、权限变更、删除和超出常规大小的文件。
def test_review_batches_preserve_git_diff(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "original name.txt").write_bytes(b"rename this file\n")
    (tmp_path / "deleted.txt").write_bytes(b"diff --git a/inside-file b/inside-file\n")
    (tmp_path / "binary.dat").write_bytes(b"\x00before\n")
    (tmp_path / "mode.sh").write_bytes(b"echo unchanged\n")
    (tmp_path / "带空格 name.txt").write_bytes(b"old\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Initial files")
    (tmp_path / "original name.txt").rename(tmp_path / "new name.txt")
    (tmp_path / "deleted.txt").unlink()
    (tmp_path / "binary.dat").write_bytes(b"\x00after\n")
    (tmp_path / "带空格 name.txt").write_bytes(b"new \xff\n")
    for index in range(4):
        (tmp_path / f"file-{index}.txt").write_bytes(b"x" * 240 * 500 + b"\n")
    (tmp_path / "large.txt").write_bytes((b"y" * 99 + b"\n") * 1500)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "update-index", "--chmod=+x", "mode.sh")
    content = _git(tmp_path, "diff", "--cached", "--binary", "--find-renames", "HEAD", "--")

    batches = _review_batches(content)
    assert len(content) > 512 * 1024
    assert len(batches) > 1
    assert b"".join(batches) == content
    assert all(batch.startswith(b"diff --git ") for batch in batches)
    assert all(batch.count(b"\ndiff --git ") == 0 for batch in batches if len(batch) > _BATCH_BYTES)
    assert b"@@ -1 +1 @@" in content
    assert b"rename from original name.txt" in content
    assert b"GIT binary patch" in content
    assert b"new mode 100755" in content
    assert b"deleted file mode" in content


# 功能：单文件差异超过读取上限时，中止整次审查。
# 设计：生成真实超限差异并提供合成凭证，确认在模型调用前退出且输出不包含凭证。
def test_review_rejects_oversized_file(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "large.txt").write_bytes((b"x" * 79 + b"\n") * 6700)
    _git(tmp_path, "add", ".")
    (tmp_path / "review.diff").write_bytes(_git(tmp_path, "diff", "--cached", "--"))
    placeholder = "review-test-placeholder"
    completed = _review(tmp_path, OPENAI_API_KEY=placeholder)
    assert completed.returncode == 1
    assert "单个文件的差异超过 512 KiB" in completed.stderr
    assert "large.txt" in completed.stderr
    assert placeholder not in completed.stdout + completed.stderr
