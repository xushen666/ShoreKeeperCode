from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

from shorekeeper.core.tools.base import ToolResult

DETERMINISTIC_ERRORS: frozenset[str] = frozenset({
    "schema_error",
    "permission_denied",
    "not_found",
    "invalid_sql",
    "deterministic_error",
    "loop_detected",
    "circuit_open",
})
_SEARCH_TOOL_NAMES = frozenset({
    "memory_search",
    "knowledge_search",
    "episode_search",
    "web_search",
    "grep_search",
})
_WORD_RE = re.compile(r"[\w\u4e00-\u9fff]+")


# 依据异常类型或错误类别判断是否属于无需重试的确定性错误。
def is_deterministic_error(error_type: str | None, exc: BaseException | None = None) -> bool:
    if isinstance(exc, (
        FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError, ValueError,
    )):
        return True
    return bool(error_type and error_type in DETERMINISTIC_ERRORS)


# 对常见确定性错误提供清晰且不含敏感原文的修复提示。
def diagnostic_hint(error_type: str, detail: str = "") -> str:
    hints = {
        "not_found": "目标文件或路径不存在，请先使用 list_dir 或 glob_files 核对路径。",
        "permission_denied": "操作未获批准或超出允许目录，请调整目标范围或征求用户确认。",
        "schema_error": "工具参数格式不符合要求，请核对必填字段与参数类型后重试。",
        "invalid_sql": "仅允许只读 SELECT/WITH/PRAGMA 查询，禁止修改数据的 SQL 语句。",
        "deterministic_error": "参数或目标状态无法通过原样重试解决，请先修改输入条件。",
        "loop_detected": "检测到重复无进展调用，请立即更换思路或基于现有信息作答。",
        "circuit_open": "该工具连续出现故障已暂时熔断，请切换其他工具或向用户说明情况。",
    }
    base = hints.get(error_type, "工具执行出错，请根据错误原因调整后续步骤。")
    return f"[{error_type}] {detail} ({base})" if detail else f"[{error_type}] {base}"


# 为不同原因的空结果构造明确的语义提示，防止模型编造数据。
def wrap_empty_result(
    tool_name: str,
    status: Literal["empty", "all_duplicates", "budget_exhausted"],
    detail: str = "",
) -> ToolResult:
    if status == "empty":
        msg = (
            f"[{tool_name}: empty] 未找到匹配的真实记录。请勿编造数据；"
            "可尝试换用同义词、切换检索工具，或在确认无资料时如实向用户说明。"
        )
    elif status == "all_duplicates":
        msg = (
            f"[{tool_name}: all_duplicates] 命中的条目在先前步骤中已获取（{detail}），"
            "无需重复检索，请直接引用已有编号作答或换用更具体的检索词。"
        )
    else:
        msg = (
            f"[{tool_name}: budget_exhausted] 本轮证据预算已达到上限（{detail}），"
            "请基于已获得的证据作答，并向用户说明覆盖范围限制。"
        )
    return ToolResult(content=msg, status=status)


@dataclass
class _BreakerState:
    failures: int = 0
    opened_until: float = 0.0


class ToolCircuitBreaker:
    # 为每个工具或外部服务维护独立的失败熔断状态机。
    def __init__(self, *, failure_threshold: int = 3, cooldown_s: float = 60.0) -> None:
        self._threshold = failure_threshold
        self._cooldown_s = cooldown_s
        self._states: dict[str, _BreakerState] = {}

    # 检查工具当前是否允许发起执行。
    def allow(self, key: str) -> bool:
        state = self._states.get(key)
        if state is None:
            return True
        if state.opened_until <= 0:
            return True
        if time.monotonic() >= state.opened_until:
            return True
        return False

    # 记录一次成功调用并重置失败计数。
    def record_success(self, key: str) -> None:
        self._states[key] = _BreakerState()

    # 记录一次瞬时故障，达到阈值后开启熔断冷却窗口。
    def record_failure(self, key: str) -> None:
        state = self._states.setdefault(key, _BreakerState())
        state.failures += 1
        if state.failures >= self._threshold:
            state.opened_until = time.monotonic() + self._cooldown_s


class CallLoopGuard:
    # 通过参数指纹和近似查询检测拦截连续重复与无进展死循环。
    def __init__(
        self,
        *,
        max_consecutive_duplicates: int = 2,
        max_no_progress_steps: int = 4,
    ) -> None:
        self._max_dups = max_consecutive_duplicates
        self._max_no_progress = max_no_progress_steps
        self._history: deque[tuple[str, bool, str]] = deque(
            maxlen=max_consecutive_duplicates + max_no_progress_steps,
        )
        self._recent_queries: dict[str, deque[tuple[tuple[str, str, str], set[str]]]] = {}
        self._no_progress_steps = 0

    # 计算工具名与规范化参数的稳定指纹。
    @staticmethod
    def fingerprint(tool_name: str, params: dict[str, Any]) -> str:
        normalized = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(f"{tool_name}:{normalized}".encode()).hexdigest()

    # 提取检索范围维度（path/limit/mode），避免跨目录或切模式搜索被误判为死循环。
    @staticmethod
    def _search_scope(params: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(params.get("path", "")),
            str(params.get("limit", "")),
            str(params.get("mode", "")),
        )

    # 校验本次调用是否命中重复失败、重复相同结果或近似重复搜索。
    def check(self, tool_name: str, params: dict[str, Any]) -> str | None:
        fp = self.fingerprint(tool_name, params)
        recent = list(self._history)[-self._max_dups:]
        if len(recent) >= self._max_dups and all(item[0] == fp for item in recent):
            if all(item[1] for item in recent):
                return f"相同参数的 {tool_name} 已连续失败 {self._max_dups} 次，请更换参数或方法。"
            if len({item[2] for item in recent}) == 1:
                return (
                    f"相同参数的 {tool_name} 已连续返回相同结果 {self._max_dups} 次，"
                    "请基于已有结果推进或改变策略。"
                )
        if tool_name in _SEARCH_TOOL_NAMES:
            query = str(params.get("query") or params.get("pattern") or "").strip().casefold()
            tokens = set(_WORD_RE.findall(query))
            scope = self._search_scope(params)
            if tokens:
                for prev_scope, prev in self._recent_queries.get(tool_name, ()):
                    if prev_scope != scope:
                        continue
                    if prev == tokens:
                        return f"{tool_name} 查询与近期查询重复，请更换关键词。"
                    union = prev | tokens
                    if union and len(prev & tokens) / len(union) >= 0.75 and len(tokens) >= 3:
                        return f"{tool_name} 查询与近期查询高度相似，请扩大或换用新关键词。"
        return None

    # 记录每次调用后的结果指纹并累计无进展步数。
    def record(self, tool_name: str, params: dict[str, Any], result: ToolResult) -> None:
        fp = self.fingerprint(tool_name, params)
        out_hash = hashlib.sha256(result.content.encode("utf-8")).hexdigest()
        entry = (fp, result.is_error, out_hash)
        repeated = entry in self._history
        self._history.append(entry)
        if tool_name in _SEARCH_TOOL_NAMES:
            query = str(params.get("query") or params.get("pattern") or "").strip().casefold()
            tokens = set(_WORD_RE.findall(query))
            if tokens:
                self._recent_queries.setdefault(tool_name, deque(maxlen=3)).append(
                    (self._search_scope(params), tokens)
                )
        if (
            repeated
            or result.is_error
            or result.status in ("empty", "all_duplicates", "budget_exhausted")
        ):
            self._no_progress_steps += 1
        else:
            self._no_progress_steps = 0

    # 判断是否连续多个工具调用没有新结果，需要结束工具阶段。
    def should_converge(self) -> bool:
        return self._no_progress_steps >= self._max_no_progress


class ToolRuntimeGuard:
    # 聚合熔断器与重复调用检测，提供统一的工具调用前/后守卫。
    def __init__(
        self,
        *,
        breaker: ToolCircuitBreaker | None = None,
        loop_guard: CallLoopGuard | None = None,
    ) -> None:
        self.breaker = breaker or ToolCircuitBreaker()
        self.loop_guard = loop_guard or CallLoopGuard()

    # 工具执行前检查熔断状态和重复调用指纹。
    def before_call(self, tool_name: str, params: dict[str, Any]) -> ToolResult | None:
        if not self.breaker.allow(tool_name):
            return ToolResult(
                content=diagnostic_hint("circuit_open", f"{tool_name} 暂时熔断"),
                is_error=True,
                error_type="circuit_open",
                status="error",
            )
        reason = self.loop_guard.check(tool_name, params)
        if reason is not None:
            return ToolResult(
                content=diagnostic_hint("loop_detected", reason),
                is_error=True,
                error_type="loop_detected",
                status="error",
            )
        return None

    # 工具执行后更新熔断器和调用历史记录。
    def after_call(self, tool_name: str, params: dict[str, Any], result: ToolResult) -> None:
        if result.is_error and not is_deterministic_error(result.error_type):
            self.breaker.record_failure(tool_name)
        elif not result.is_error:
            self.breaker.record_success(tool_name)
        self.loop_guard.record(tool_name, params, result)
