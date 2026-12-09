import json
from pathlib import Path

import pytest

from shorekeeper.core.trace.record import TraceRecord
from shorekeeper.core.trace.writer import TraceWriter


def _record(direction: str = "CORE", kind: str = "event") -> TraceRecord:
    return TraceRecord(
        ts="2026-01-01T00:00:00.000Z",
        direction=direction,  # type: ignore[arg-type]
        layer="event",
        kind=kind,
        data={"type": "run.started", "run_id": "r1"},
    )


@pytest.mark.asyncio
# 功能：验证停止 TraceWriter 后能读取已提交的记录。
# 设计：使用临时目录，等队列写入完成后按 UTF-8 解析记录。
async def test_emit_writes_record_to_file(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    writer.emit(_record())
    await writer.stop()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["direction"] == "CORE"
    assert parsed["kind"] == "event"


@pytest.mark.asyncio
# 功能：验证多条记录按提交顺序写入文件。
# 设计：提交三条方向各异的记录，按 UTF-8 读取并核对带箭头的字段。
async def test_emit_multiple_records_in_order(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    writer.emit(_record("CLIENT→CORE", "command"))
    writer.emit(_record("CORE", "event"))
    writer.emit(_record("LLM→CORE", "api_response"))
    await writer.stop()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["direction"] == "CLIENT→CORE"
    assert json.loads(lines[1])["direction"] == "CORE"
    assert json.loads(lines[2])["direction"] == "LLM→CORE"


@pytest.mark.asyncio
# 功能：验证 emit 可以同步提交多条记录。
# 设计：连续提交十条记录，停止后核对 UTF-8 文件的行数。
async def test_emit_is_nonblocking(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    # emit 是同步调用，不应阻塞事件循环
    for _ in range(10):
        writer.emit(_record())
    await writer.stop()

    assert len(path.read_text(encoding="utf-8").splitlines()) == 10


@pytest.mark.asyncio
# 功能：验证 TraceWriter 自动创建不存在的父目录。
# 设计：使用未创建的嵌套目录，停止后核对文件与记录。
async def test_start_creates_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "c" / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()
    writer.emit(_record())
    await writer.stop()

    assert path.exists()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.asyncio
# 功能：验证重开 TraceWriter 时能追加记录。
# 设计：对同一文件创建两次写入实例，核对最后保留两行。
async def test_append_mode_on_restart(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"

    writer = TraceWriter(path)
    await writer.start()
    writer.emit(_record())
    await writer.stop()

    writer2 = TraceWriter(path)
    await writer2.start()
    writer2.emit(_record())
    await writer2.stop()

    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
