from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Any

from shorekeeper.core.config import ShoreKeeperConfig

_TEXT_FMT = 'level=%(levelname)s ts=%(asctime)s source=%(name)s msg="%(message)s"'


class _JsonFormatter(logging.Formatter):
    # 将日志记录序列化为单行合法 JSON 字符串
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "ts": self.formatTime(record, self.datefmt),
            "source": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


# 根据配置初始化 root logger：设置级别、格式，并挂载 stderr 和可选的滚动文件 handler
def setup_logging(config: ShoreKeeperConfig) -> None:
    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    formatter: logging.Formatter = (
        _JsonFormatter(datefmt="%Y-%m-%dT%H:%M:%S")
        if config.logging.format == "json"
        else logging.Formatter(_TEXT_FMT, datefmt="%Y-%m-%dT%H:%M:%S")
    )

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    logging.getLogger("anthropic._base_client").setLevel(logging.WARNING)
    logging.getLogger("openai._base_client").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    root.addHandler(stderr_handler)

    if config.logging.file:
        log_path = Path(config.logging.file).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
