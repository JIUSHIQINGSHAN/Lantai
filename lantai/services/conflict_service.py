"""冲突账本 service 层（P0-2）：list / resolve ConflictEvent。

账本由 gate/decision.py 在闸门决策时写入（确定性规则命中）；此处提供审计
与人工裁决入口（REST + MCP），裁决不影响闸门结果，只标记处置。

归属（票 .scratch/readside-gaps/07 修法口径 3）：
- `list_conflict_events` 此前全表捞，把别人的 `incoming_ref` 正文连同
  `memory_id` 一起吐出来（`OBSERVED3.txt` 实证）。
- `resolve_conflict_event` 此前无校验，实测 A 能把 B 的冲突
  `open → dismissed`——那是替 B 做判断。

`ConflictEvent` **没有归属列**（`tables.py:371-383`），判据过渡推导：
`conf.memory_id → MemoryItem.user_id`。账本的存在意义就是挂在某条记忆上，
记忆换属主、冲突可见性跟着换，比加列更准。
"""

from sqlalchemy import func
from sqlmodel import Session, select

from lantai.core.acl import memory_is_visible
from lantai.core.time import iso_utc, utcnow
from lantai.models.tables import ConflictEvent, MemoryItem
from lantai.storage import db
from lantai.storage.cas import atomic_update, cas_update

_ALLOWED_STATUSES = ("open", "resolved", "dismissed")


def _conflict_owner_user_id(s, event_id: str) -> str | None:
    """冲突的属主：过渡到它挂载的那条记忆（账本本身没有归属列）。"""
    ev = s.get(ConflictEvent, event_id)
    if not ev:
        return None
    item = s.get(MemoryItem, ev.memory_id)
    return item.user_id if item else None


def _visible_conflict_ids(s, principal, *, event_id: str | None = None) -> set[str] | None:
    """当前 principal 可见的冲突 id 集合；None 表示 admin 全权（不过滤）。

    口径同 `work_item_service._owner_scope`：admin/system 全权；
    否则只认 `user_id == viewer`，**NULL 属主不可见**
    （宁可漏列，不可错放——`incoming_ref` 是正文级字段）。

    **孤儿冲突（`memory_id` 指向已删除的记忆）对非 admin 不可见**：
    账本没有归属列，归属只能从挂载记忆过渡推导；记忆没了就推导不出属主，
    于是无法证明它"不是别人的"。这正是 `_owner_scope` 的 NULL 口径——
    NULL 不等于 default，宁可漏列。代价是孤儿账本从列表里消失；
    但 admin 仍看得见、仍可裁决，不会永久卡死。

    **`principal=None` 不是"不过滤"，是收敛到 `"default"`**——
    同 `_viewer_of` 的既有约定（`work_item_service.py:503-517`）。
    所以这里只对 admin 提前返回 None。
    """
    if principal is not None and bool(getattr(principal, "is_admin", False)):
        return None
    from lantai.services.work_item_service import _viewer_of

    viewer = _viewer_of(principal)
    stmt = select(ConflictEvent.id, MemoryItem.user_id, MemoryItem.tenant_id, MemoryItem.lane).join(
        MemoryItem, ConflictEvent.memory_id == MemoryItem.id, isouter=True
    )
    if event_id is not None:
        stmt = stmt.where(ConflictEvent.id == event_id)
    rows = s.exec(stmt).all()
    return {
        cid
        for cid, uid, tenant, lane in rows
        if uid is not None
        and uid == viewer
        and memory_is_visible(principal, user_id=uid, tenant_id=tenant, lane=lane)
    }


def list_conflict_events(limit: int = 50, status: str = "open", principal=None) -> dict:
    """冲突账本列表（默认 open），按创建时间倒序。

    归属收窄（票 .scratch/readside-gaps/07 修法口径 3）：见模块 docstring。
    `principal=None`（内部 CLI/MCP/worker）**收敛到 `"default"`**
    ——同 `_viewer_of` 的既有约定，不是完全不过滤。
    """
    if status not in _ALLOWED_STATUSES:
        raise ValueError(f"status must be one of {_ALLOWED_STATUSES}")
    with db.get_session() as s:
        visible = _visible_conflict_ids(s, principal)
        q = select(ConflictEvent).order_by(ConflictEvent.created_at.desc())
        if status != "all":
            q = q.where(ConflictEvent.status == status)
        # 票 42：可见性过滤与 limit 全部下推 SQL——原实现 .all() 全表捞回
        # 内存过滤再 rows[:limit] 切片（limit 负值在 Python 切片语义是
        # 「去掉末尾 N 条」，不是无上限；全表捞本身是性能债）。
        # 空集 in_([]) 编译为恒假，无可见冲突时仍返回空列表。
        if visible is not None:
            q = q.where(ConflictEvent.id.in_(visible))
        rows = s.exec(q.limit(limit)).all()
        return {"events": [r.model_dump(mode="json") for r in rows]}


def resolve_conflict_event(
    event_id: str, decision: str, note: str = "", principal=None, *, session: Session | None = None
) -> dict:
    """人工裁决冲突事件：decision ∈ resolved（确认冲突成立）/ dismissed（误报）。

    归属校验（票 .scratch/readside-gaps/07 修法口径 3）：裁决是**破坏性操作**
    （状态机不可逆，已裁决的冲突再裁会报 "not open"），复用
    `acl.ensure_can_delete` 单一真源（同票 02 口径）：admin/system 全权；
    非 admin 只能裁决自己记忆上的冲突。403 发生在任何 `s.commit()` 之前。

    `principal=None`（内部 CLI/MCP）不加校验，与改动前逐字一致。
    """
    if decision not in ("resolved", "dismissed"):
        raise ValueError("decision must be 'resolved' or 'dismissed'")
    if not (note or "").strip():
        raise ValueError("decision reason is required")

    def resolve(s: Session) -> dict:
        ev = s.get(ConflictEvent, event_id)
        if not ev:
            raise ValueError("conflict event not found")
        if principal is not None:
            from fastapi import HTTPException

            from lantai.core.acl import ensure_can_delete

            visible = _visible_conflict_ids(s, principal, event_id=event_id)
            if visible is not None and event_id not in visible:
                raise HTTPException(
                    status_code=403, detail="conflict not visible to this principal"
                )
            item = s.get(MemoryItem, ev.memory_id)
            ensure_can_delete(
                principal,
                resource_user_id=item.user_id if item else None,
                resource_tenant_id=item.tenant_id if item else None,
                lane=item.lane if item else None,
            )

        if ev.status != "open":
            raise ValueError(f"conflict event not open (status={ev.status})")

        # 票 22 S6：裁决认领——「open → 终态」条件 UPDATE 原子翻转。此前
        # SELECT-判态-UPDATE 无守护：两人并发裁同一冲突双双 200、后写覆盖先写
        # （裁决审计被静默替换）。rowcount=0 即并发败方：刷新取最新状态后按
        # 既有契约报错（错误信息与 :104 同款，路由保持 ValueError 映射）。
        claimed = cas_update(
            s,
            ConflictEvent,
            event_id,
            {"status": "open"},
            {"status": decision, "resolved_by": note.strip()[:200], "resolved_at": utcnow()},
        )
        if claimed != 1:
            s.refresh(ev)
            raise ValueError(f"conflict event not open (status={ev.status})")
        return {"ok": True, "event_id": event_id, "status": decision}

    # 显式会话由调用方统一提交，避免裁决先于正文、索引、快照独立落库。
    if session is not None:
        return resolve(session)
    with db.get_session() as s:
        result = resolve(s)
        s.commit()
        return result


def record_probe_deferral(session: Session, event: ConflictEvent) -> dict:
    """仅在冲突仍 open 时原子累计观测次数；不保存用户原话或修改事实。"""
    count_path = "$.tanyi_observation.deferred_count"
    count = func.coalesce(func.json_extract(ConflictEvent.detail, count_path), 0) + 1
    claimed = atomic_update(
        session,
        ConflictEvent,
        event.id,
        {
            "detail": func.json_set(
                ConflictEvent.detail,
                "$.tanyi_observation",
                func.json_object("deferred_count", count, "last_intent", "ambiguous"),
            )
        },
        ConflictEvent.status == "open",
    )
    if not claimed:
        session.rollback()
        return {"status": "conflict", "action": "concurrent_adjudication", "conflict_id": event.id}
    session.commit()
    session.refresh(event)
    return {
        "status": "deferred",
        "action": "pending",
        "conflict_id": event.id,
        "observation_count": event.detail["tanyi_observation"]["deferred_count"],
    }


def audit_consistency_service(
    memory_ids: list[str] | None = None,
    entity_name: str | None = None,
    limit: int = 50,
    principal=None,
) -> dict:
    """参商（ADR-0062）：信念一致性审计矩阵服务。"""
    from lantai.cognition.canshang import CanshangEngine

    engine = CanshangEngine(principal=principal)
    report = engine.audit_consistency(memory_ids=memory_ids, entity_name=entity_name, limit=limit)

    return {
        "total_scanned": report.total_scanned,
        "violation_count": report.violation_count,
        "violations": [
            {
                "conflicting_memory_ids": v.conflicting_memory_ids,
                "violation_type": v.violation_type,
                "severity": v.severity,
                "description": v.description,
                "metadata": v.metadata,
            }
            for v in report.violations
        ],
        "audited_at": iso_utc(report.audited_at),
        "entity_name": report.entity_name,
    }


def arbitrate_deep_service(
    conflicting_ids: list[str],
    principal=None,
) -> dict:
    """参商（ADR-0062）：深层多方冲突仲裁直断服务。"""
    from lantai.cognition.canshang import CanshangEngine

    engine = CanshangEngine(principal=principal)
    result = engine.arbitrate_deep_conflict(conflicting_ids=conflicting_ids)

    return {
        "dominant_memory_id": result.dominant_memory_id,
        "subordinate_memory_ids": result.subordinate_memory_ids,
        "resolution_strategy": result.resolution_strategy,
        "decision_trace": result.decision_trace,
        "narrative": result.narrative,
    }
