from __future__ import annotations

import asyncio
import datetime
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any, Literal

from shorekeeper.core.bus.events import PermissionRequestedEvent
from shorekeeper.core.permissions.policy import (
    DEFAULT_POLICIES,
    PermissionDecision,
    ToolPolicy,
    is_hard_denied,
    matches_outside_cwd_params,
    param_preview,
)
from shorekeeper.core.permissions.policy import (
    evaluate as evaluate_policy,
)
from shorekeeper.core.permissions.storage import load_policy_file, save_policy_file
from shorekeeper.core.workbench import Edit, current_turn

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.datetime.now(UTC).isoformat()


@dataclass
class _PendingRequest:
    future: asyncio.Future[str]
    event: PermissionRequestedEvent


_READ_ONLY_SAFE_TOOLS = frozenset({
    "read_file",
    "list_dir",
    "grep_search",
    "glob_files",
    "db_schema",
    "db_query",
    "memory_search",
    "episode_search",
    "knowledge_search",
    "document_read_section",
    "task_list",
    "task_get",
})


# 管理工具调用权限：策略评估、用户审批挂起、session 级和持久化 always 缓存、超时与只读/拒绝模式
class PermissionManager:
    # 初始化权限策略表、自定义规则、策略持久化文件与审批超时配置
    def __init__(
        self,
        policies: dict[str, ToolPolicy] | None = None,
        *,
        policy_file: Path | None = None,
        timeout_s: float = 60.0,
        bash_allow_patterns: Sequence[str] = (),
        bash_deny_patterns: Sequence[str] = (),
    ) -> None:
        self._policies: dict[str, ToolPolicy] = policies or dict(DEFAULT_POLICIES)
        # tool_use_id → pending Future + metadata
        self._pending: dict[str, _PendingRequest] = {}
        # (session_id, tool_name) → "allow" | "deny"（session 内存，重启丢失）
        self._session_always: dict[tuple[str, str], str] = {}
        # session_id → "default" | "deny" | "read_only"
        self._session_modes: dict[str, str] = {}
        self._commands: set[tuple[str, str]] = set()
        # tool_name → "allow" | "deny"（持久化，从 policy_file 加载）
        self._policy_file = policy_file
        self._persistent_always: dict[str, str] = (
            load_policy_file(policy_file) if policy_file is not None else {}
        )
        # 0 表示不超时
        self._timeout_s = timeout_s
        self._bash_allow_patterns = tuple(bash_allow_patterns)
        self._bash_deny_patterns = tuple(bash_deny_patterns)

    # 设置指定会话的无头审批模式（default / deny / read_only）
    def set_session_approval_mode(self, session_id: str, mode: str) -> None:
        self._session_modes[session_id] = mode

    # 清除指定会话的临时无头审批模式
    def clear_session_approval_mode(self, session_id: str) -> None:
        self._session_modes.pop(session_id, None)

    # 绑定项目后，相同命令的工作目录发生改变，必须重新确认。
    def clear_command_grants(self, session_id: str) -> None:
        self._commands = {key for key in self._commands if key[0] != session_id}

    # 对工具名 + 参数执行多层静态评估，不挂起
    def evaluate(self, tool_name: str, params: dict[str, Any]) -> PermissionDecision:
        policy = self._policies.get(tool_name)
        return evaluate_policy(
            tool_name,
            params,
            policy,
            extra_allow_patterns=self._bash_allow_patterns,
            extra_deny_patterns=self._bash_deny_patterns,
        )

    # 检查权限；如需 ask 则向客户端发事件并等待响应；返回 (allowed, decision_str)
    async def check_and_wait(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        run_id: str = "",
        private: bool = False,
        hide_parameters: bool = False,
        force_ask: bool = False,
        edit: Edit | None = None,
    ) -> tuple[bool, str]:
        command = str(params.get("command", "")) if tool_name == "bash" else ""
        policy = self._policies.get(tool_name)
        deny_list = list(policy.deny_patterns if policy else ()) + list(self._bash_deny_patterns)

        # Tier 0: sensitive paths & destructive bash deny_patterns（不可被任何缓存或审批绕过）
        if is_hard_denied(tool_name, params, extra_deny_patterns=deny_list):
            logger.debug("permission: hard deny hit tool=%s", tool_name)
            return False, "auto_deny"

        turn = current_turn.get()
        mode = turn.mode if turn else self._session_modes.get(session_id, "default")

        # Tier 1: 已显式记录 always_deny 时优先级高于 outside_cwd / force_ask，避免重复弹窗
        session_key = (session_id, tool_name)
        if self._session_always.get(session_key) == "deny":
            logger.debug("permission: session deny hit tool=%s", tool_name)
            return False, "auto_deny"
        if self._persistent_always.get(tool_name) == "deny":
            logger.debug("permission: persistent deny hit tool=%s", tool_name)
            return False, "auto_deny"

        # Tier 2: OUTSIDE_CWD_HEURISTICS / path boundary / force_ask（不可被 allow 缓存绕过）
        outside_cwd = matches_outside_cwd_params(tool_name, params)
        requires_prompt = outside_cwd or force_ask
        if policy and policy.default == PermissionDecision.DENY:
            return False, "auto_deny"
        if mode == "read_only":
            if requires_prompt or tool_name not in _READ_ONLY_SAFE_TOOLS:
                return False, "auto_deny"
            return True, "auto_allow"
        grant_scope: Literal["legacy", "once", "command", "edit"] = "legacy"
        if turn and tool_name in ("bash", "write_file"):
            grant_scope = "once"
            if not requires_prompt and not hide_parameters:
                if command:
                    grant_scope = "command"
                elif edit:
                    grant_scope = "edit"
                if command and (session_id, command) in self._commands:
                    return True, "auto_allow"
                if edit and mode == "edit" and not any(
                    part.startswith(".") for part in Path(edit.name).parts
                ):
                    return True, "auto_allow"
            requires_prompt = True

        if not requires_prompt:
            # Tier 3: session always 缓存
            if session_key in self._session_always:
                cached = self._session_always[session_key]
                logger.debug("permission: session cache hit tool=%s decision=%s", tool_name, cached)
                return cached == "allow", f"auto_{cached}"

            # Tier 4: persistent always（跨 session）
            if tool_name in self._persistent_always:
                cached = self._persistent_always[tool_name]
                logger.debug(
                    "permission: persistent cache tool=%s decision=%s", tool_name, cached
                )
                return cached == "allow", f"auto_{cached}"

            # Tier 5: allow_patterns（bash only）
            if command:
                allow_list = list(policy.allow_patterns if policy else ()) + list(
                    self._bash_allow_patterns
                )
                for pat in allow_list:
                    if re.search(pat, command):
                        return True, "auto_allow"

            # Tier 6: tool default
            if policy is not None:
                if policy.default == PermissionDecision.ALLOW:
                    return True, "auto_allow"
                if policy.default == PermissionDecision.DENY:
                    return False, "auto_deny"
            # default == ASK（bash、unknown tool）→ fall through to Future or non-interactive deny

        if mode == "deny":
            logger.debug("permission: non-interactive deny mode blocked tool=%s", tool_name)
            return False, "auto_deny"

        # ASK 路径（来自 OUTSIDE_CWD 强制 ASK，或 default=ASK）
        if tool_use_id in self._pending:
            raise ValueError(f"工具调用 {tool_use_id} 已有待审批请求")
        event = PermissionRequestedEvent(
            run_id=run_id,
            tool_use_id=tool_use_id,
            tool_name=tool_name,
            params={} if hide_parameters else (
                {"path": edit.name, "diff": edit.diff()} if edit else params
            ),
            param_preview="" if hide_parameters else param_preview(tool_name, params),
            session_id=session_id,
            ts=_now(),
            transient=edit is not None or (private and not hide_parameters),
            grant_scope=grant_scope,
        )
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        pending = _PendingRequest(future=future, event=event)
        self._pending[tool_use_id] = pending
        try:
            await event_emitter(event.model_dump())
            try:
                async with asyncio.timeout(self._timeout_s if self._timeout_s > 0 else None):
                    raw = await future
            except TimeoutError:
                logger.info("permission: timeout tool_use_id=%s tool=%s", tool_use_id, tool_name)
                return False, "timeout"
        finally:
            if self._pending.get(tool_use_id) is pending:
                self._pending.pop(tool_use_id)
            future.cancel()

        if raw == "session_command" and grant_scope == "command":
            self._commands.add((session_id, command))
            return True, raw
        if raw == "session_edit" and turn and grant_scope == "edit":
            turn.mode = "edit"
            return True, raw
        allowed = self._apply_response(raw, session_id, tool_name, scoped_prompt=requires_prompt)
        return allowed, raw

    # 返回指定会话仍在等待响应的审批事件
    def pending_permissions(self, session_id: str) -> list[PermissionRequestedEvent]:
        return [
            request.event for request in self._pending.values()
            if request.event.session_id == session_id and not request.future.done()
        ]

    # 处理客户端返回的审批决策，resolve 对应 Future，返回是否命中活跃审批
    def respond(self, tool_use_id: str, decision: str) -> bool:
        req = self._pending.pop(tool_use_id, None)
        if req is None:
            logger.warning("permission.respond: unknown tool_use_id=%s", tool_use_id)
            return False
        if not req.future.done():
            req.future.set_result(decision)
            return True
        return False

    # 应用审批决策，更新 session + persistent 缓存，返回是否放行
    def _apply_response(
        self,
        decision: str,
        session_id: str,
        tool_name: str,
        *,
        scoped_prompt: bool = False,
    ) -> bool:
        allow = decision in ("allow_once", "always_allow")
        if decision == "always_allow":
            if scoped_prompt:
                # 越界/强询问提示不允许反写为全局 tool=allow
                return True
            self._session_always[(session_id, tool_name)] = "allow"
            self._persistent_always[tool_name] = "allow"
            logger.info(
                "permission: always allow tool=%s policy_file=%s persistent=%s",
                tool_name, self._policy_file, self._persistent_always,
            )
            if self._policy_file is not None:
                try:
                    save_policy_file(self._persistent_always, self._policy_file)
                    logger.info("permission: policy.toml written path=%s", self._policy_file)
                except Exception:
                    logger.exception("permission: failed to write policy at %s", self._policy_file)
            else:
                logger.warning("permission: policy_file is None, skipping persistence")
        elif decision == "always_deny":
            self._session_always[(session_id, tool_name)] = "deny"
            self._persistent_always[tool_name] = "deny"
            logger.info(
                "permission: always deny tool=%s policy_file=%s persistent=%s",
                tool_name, self._policy_file, self._persistent_always,
            )
            if self._policy_file is not None:
                try:
                    save_policy_file(self._persistent_always, self._policy_file)
                    logger.info("permission: policy.toml written path=%s", self._policy_file)
                except Exception:
                    logger.exception("permission: failed to write policy at %s", self._policy_file)
            else:
                logger.warning("permission: policy_file is None, skipping persistence")
        return allow

    # 客户端断连时拒绝该 session 所有待审批请求，防止 Future 永久挂起
    def cancel_session(self, session_id: str, reason: str = "client_disconnected") -> None:
        to_cancel = [
            uid for uid, req in self._pending.items()
            if req.event.session_id == session_id
        ]
        for uid in to_cancel:
            req = self._pending.pop(uid)
            if not req.future.done():
                logger.debug(
                    "permission: cancel pending tool_use_id=%s reason=%s", uid, reason
                )
                req.future.set_result("deny_once")
