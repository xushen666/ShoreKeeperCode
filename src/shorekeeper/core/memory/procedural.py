from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

from shorekeeper.core.memory.base import ProceduralRule, checked_text
from shorekeeper.core.retrieval.base import StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence


class ProceduralMemory:
    # 管理程序性行为规则（触发条件 + 操作指令），经确认后参与系统提示注入与检索。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 保存或更新一条已确认的程序性规则。
    def save_rule(
        self,
        scope: str,
        title: str,
        trigger_condition: str,
        instruction: str,
        *,
        rule_id: str | None = None,
        expected_revision: int | None = None,
        priority: float = 0.7,
        source_episodes: Sequence[str] = (),
    ) -> ProceduralRule:
        title_clean = checked_text(title)[:120]
        trigger_clean = checked_text(trigger_condition)
        instr_clean = checked_text(instruction)
        now = datetime.now(UTC).isoformat()
        with self._db.write() as db:
            existing: ProceduralRule | None = None
            if rule_id is not None:
                row = db.execute(
                    "SELECT payload FROM memory_procedural_rules WHERE scope = ? AND id = ?",
                    (scope, rule_id),
                ).fetchone()
                if row is None:
                    raise StoreError("程序性规则不存在")
                existing = ProceduralRule.model_validate_json(row[0])
                if existing.revision != expected_revision:
                    raise StoreError("程序性规则修订已变化")
            rule = ProceduralRule(
                rule_id=existing.rule_id if existing else f"rule-{uuid4().hex}",
                scope=scope,
                title=title_clean,
                trigger_condition=trigger_clean,
                instruction=instr_clean,
                priority=max(0.0, min(1.0, priority)),
                revision=(existing.revision + 1) if existing else 1,
                updated_at=now,
                source_episodes=list(source_episodes),
            )
            db.execute(
                """INSERT INTO memory_procedural_rules
                (id, scope, status, priority, revision, updated_at, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
                status = excluded.status, priority = excluded.priority,
                revision = excluded.revision, updated_at = excluded.updated_at,
                payload = excluded.payload""",
                (
                    rule.rule_id, scope, rule.status, rule.priority,
                    rule.revision, now, rule.model_dump_json(),
                ),
            )
            remove_evidence(db, rule.rule_id)
            body = f"适用场景: {rule.trigger_condition}\n操作规则: {rule.instruction}"
            add_evidence(
                db, scope, "procedural", rule.rule_id, rule.revision,
                "操作规则", rule.title, body,
            )
        return rule

    # 列出指定作用域的程序性规则，按优先级降序排列。
    def list_rules(
        self, scope: str, *, active_only: bool = True, limit: int = 20,
    ) -> list[ProceduralRule]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memory_procedural_rules WHERE scope = ? "
                "AND (? = 0 OR status = 'active') ORDER BY priority DESC, updated_at DESC LIMIT ?",
                (scope, active_only, limit),
            ).fetchall()
        return [ProceduralRule.model_validate_json(row[0]) for row in rows]

    # 停用程序性规则并从活动索引中移除。
    def disable_rule(self, scope: str, rule_id: str, expected_revision: int) -> ProceduralRule:
        with self._db.write() as db:
            row = db.execute(
                "SELECT payload FROM memory_procedural_rules WHERE scope = ? AND id = ?",
                (scope, rule_id),
            ).fetchone()
            if row is None:
                raise StoreError("程序性规则不存在")
            rule = ProceduralRule.model_validate_json(row[0])
            if rule.revision != expected_revision:
                raise StoreError("程序性规则修订已变化")
            rule.status = "disabled"
            rule.revision += 1
            rule.updated_at = datetime.now(UTC).isoformat()
            db.execute(
                "UPDATE memory_procedural_rules SET status = 'disabled', revision = ?, "
                "updated_at = ?, payload = ? WHERE id = ?",
                (rule.revision, rule.updated_at, rule.model_dump_json(), rule_id),
            )
            remove_evidence(db, rule_id)
        return rule
