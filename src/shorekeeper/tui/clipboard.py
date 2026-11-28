from __future__ import annotations

import shutil
import subprocess
import sys

_CANDIDATES: tuple[tuple[str, list[str]], ...] = (
    ("pbcopy", ["pbcopy"]),
    ("wl-copy", ["wl-copy"]),
    ("xclip", ["xclip", "-selection", "clipboard"]),
    ("xsel", ["xsel", "--clipboard", "--input"]),
    ("clip.exe", ["clip.exe"]),
    ("clip", ["clip"]),
)


# 尝试通过系统剪贴板命令写入文本，返回命中的工具名或 None
def copy_text(text: str) -> str | None:
    candidates = _CANDIDATES
    if sys.platform == "win32":
        candidates = (("clip", ["clip"]),)
    for name, cmd in candidates:
        if shutil.which(name) is None:
            continue
        encoding = "utf-16le" if name in {"clip.exe", "clip"} else "utf-8"
        subprocess.run(cmd, input=text.encode(encoding), check=True)
        return name
    return None
