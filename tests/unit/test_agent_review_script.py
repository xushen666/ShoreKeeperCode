from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "review_agent_patch.py"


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


# 功能：超过读取上限的差异明确失败。
# 设计：提供超限一字节的普通文件和合成凭证，确认读取前拒绝，且输出不包含凭证。
def test_review_rejects_oversized_patch(tmp_path: Path) -> None:
    (tmp_path / "review.diff").write_bytes(b"x" * (512 * 1024 + 1))
    placeholder = "review-test-placeholder"
    completed = _review(tmp_path, OPENAI_API_KEY=placeholder)
    assert completed.returncode == 1
    assert "差异文件超过 512 KiB" in completed.stderr
    assert placeholder not in completed.stdout + completed.stderr
