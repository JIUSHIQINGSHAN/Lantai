"""迟到更正闭环（更漏 ADR-0048 决策 4 / 票 10，spec §4.2 流程）。

三型分流：替换型（本模块 supersede）/ 自始错误型（导流笔削 retract，ADR-0047，
不设 valid_to——曾为真与从未为真语义分离）/ 失效型（仅回写 valid_to）。

替换型四步（一个事务内，spec §4.2）：
  a. MemoryEdge(new → old, "supersedes")
  b. old.lifecycle_status=SUPERSEDED, superseded_by=new.id, superseded_at=utcnow()
     （事务轴如实：判定发生在今天）
  c. old.valid_to = 锚(new)，new.valid_from = 锚(new)（事件轴如实：现实失效点）
     —— I3 钳制豁免：锚点早于 old.valid_from（回填 created_at 所致）时钳制至
     valid_from，detail 记 clamped/anchor_raw（拒绝会让最常见迟到更正无法落库）
  d. MemoryCheckpoint 快照留底
全程 ConflictEvent(kind="override") 落账 + 直断留痕（人工闸门不绕：本函数只做
「胜出执行」，胜出裁决由 ConflictEngine/人工在调用前完成）。
"""

from datetime import UTC, datetime

from sqlmodel import select

from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.core.text import truncate_codepoints
from lantai.core.time import iso_utc, utcnow
from lantai.evolution.promoter import _make_checkpoint
from lantai.models.tables import ConflictEvent, LifecycleStatus, MemoryEdge, MemoryItem
from lantai.retrieval.temporal import _ensure_utc

_LINEAGE_SCOPE_FIELDS = (
    "tenant_id",
    "federation_id",
    "user_id",
    "agent_id",
    "session_id",
    "namespace",
    "domain",
    "shared_scope",
)


def _same_memory_scope(left: MemoryItem, right: MemoryItem) -> bool:
    return all(
        getattr(left, field, None) == getattr(right, field, None) for field in _LINEAGE_SCOPE_FIELDS
    )


def _premise_correction_events(
    session,
    old_item: MemoryItem,
    new_item: MemoryItem,
    correction_event_id: str,
) -> int:
    """Record one-hop MemoryItem-only premise corrections in the caller's transaction."""
    candidates = session.exec(
        select(MemoryItem).where(
            MemoryItem.status == "active",
            MemoryItem.lifecycle_status == LifecycleStatus.ACTIVE,
        )
    ).all()
    recorded = 0
    for derived in candidates:
        if derived.id in {old_item.id, new_item.id} or not _same_memory_scope(derived, old_item):
            continue
        source_ids = derived.source_ids
        if not isinstance(source_ids, list) or not source_ids:
            continue
        if any(not isinstance(source_id, str) or not source_id for source_id in source_ids):
            continue
        source_ids = list(dict.fromkeys(source_ids))
        sources = [session.get(MemoryItem, source_id) for source_id in source_ids]
        # A mixed lineage array (message/document/failure/unknown ids) is a
        # deliberate miss: never promote a string into a MemoryItem reference.
        if any(source is None for source in sources):
            continue
        if any(not _same_memory_scope(source, old_item) for source in sources):
            continue
        if old_item.id not in source_ids:
            continue

        existing = session.exec(
            select(ConflictEvent).where(
                ConflictEvent.memory_id == derived.id,
                ConflictEvent.kind == "premise_corrected",
            )
        ).all()
        if any(
            isinstance(event.detail, dict)
            and event.detail.get("source_memory_id") == old_item.id
            and event.detail.get("replacement_memory_id") == new_item.id
            for event in existing
        ):
            continue
        session.add(
            ConflictEvent(
                id=new_id("cfev"),
                memory_id=derived.id,
                incoming_ref="",
                kind="premise_corrected",
                detail={
                    "source_memory_id": old_item.id,
                    "replacement_memory_id": new_item.id,
                    "correction_event_id": correction_event_id,
                    "review_required": True,
                },
                status="open",
            )
        )
        recorded += 1
    return recorded


def correction_anchor(new_item: MemoryItem) -> datetime:
    """锚(new) = new.event_time ?? new.valid_from；两者皆无时用 new.created_at（approximated）。

    票 13：三支一律过 _ensure_utc——DB 读回形态随 sqlmodel 版本而变
    （锁定 0.0.42 为 naive），内存直传的 naive created_at（无偏移 ISO 串
    解析产物）也会以裸值进入锚比较面/落库面，与 aware old.valid_from
    比较抛 TypeError 被吞成静默失败。
    """
    if new_item.event_time:
        return _ensure_utc(new_item.event_time)
    if new_item.valid_from:
        return _ensure_utc(new_item.valid_from)
    return _ensure_utc(new_item.created_at) if new_item.created_at else utcnow()


def apply_supersede_correction(
    old_item: MemoryItem,
    new_item: MemoryItem,
    *,
    session=None,
    reason: str = "",
    actor: str = "",
    correction_type: str = "supersede",
) -> dict:
    """替换型迟到更正（spec §4.2 四步 + I3 钳制豁免）。

    session 传入时复用调用方事务（同事务原子性）；否则自开。
    返回 {ok, old_id, new_id, valid_to_anchor, clamped, approximated}。
    """
    own_session = session is None
    s = session or db_get_session()
    try:
        anchor = correction_anchor(new_item)
        approximated = new_item.event_time is None

        # c. 事件轴锚定 + I3 钳制豁免（spec §2.5 I3 的迟到更正例外）
        clamped = False
        anchor_raw = None
        old_vf = _ensure_utc(old_item.valid_from) if old_item.valid_from else None
        if old_vf is not None and anchor < old_vf:
            clamped = True
            anchor_raw = anchor
            anchor = old_vf  # 钳制：宁近似不静默（账本留原始锚点）

        # a. supersedes 边（同事务直写；create_edge 开独立 session 会破坏原子性）
        edge = MemoryEdge(
            id=new_id("edge"),
            source_memory_id=new_item.id,
            target_memory_id=old_item.id,
            relation="supersedes",
            confidence=0.9,
        )
        s.add(edge)

        # d 前置捕获：checkpoint before 须为突变前真实快照（票 13，同 promoter 各分支
        # 口径 before=existing.model_dump(mode="json")），传 {} 则回滚该版本无 before 可依
        before = old_item.model_dump(mode="json")

        # b. 知命转移（事务轴如实：判定发生在今天）
        old_item.lifecycle_status = LifecycleStatus.SUPERSEDED
        old_item.superseded_by = new_item.id
        old_item.superseded_at = utcnow()

        # c. 事件轴回写（替换型：旧值现实失效点 = 新值现实起点）
        old_item.valid_to = anchor
        new_item.valid_from = anchor

        # 完璧（ADR-0057）+ 更漏（ADR-0048）：级联对齐旧记忆与新记忆匹配谓词的原子事实时态边界
        from lantai.models.tables import FactAtomic

        anchor_iso = iso_utc(anchor)
        old_facts = s.exec(
            select(FactAtomic).where(FactAtomic.source_memory_id == old_item.id)
        ).all()
        new_facts = s.exec(
            select(FactAtomic).where(FactAtomic.source_memory_id == new_item.id)
        ).all()

        # 按 predicate 对齐更正边界，避免截断无关事实
        new_predicates = {nf.predicate for nf in new_facts if nf.confidence > 0.0}
        for old_fact in old_facts:
            if old_fact.confidence > 0.0 and (
                not new_predicates or old_fact.predicate in new_predicates
            ):
                # I3 钳制：若 anchor < old_fact.valid_from 则钳制至 valid_from，防倒挂
                target_to = anchor_iso
                if old_fact.valid_from and _ensure_utc(anchor_iso) < _ensure_utc(
                    old_fact.valid_from
                ):
                    target_to = old_fact.valid_from
                if old_fact.valid_to is None or old_fact.valid_to > target_to:
                    old_fact.valid_to = target_to
                    s.add(old_fact)

        for new_fact in new_facts:
            if new_fact.confidence > 0.0 and (
                new_fact.valid_from is None or new_fact.valid_from < anchor_iso
            ):
                new_fact.valid_from = anchor_iso
                s.add(new_fact)

        correction_event_id = new_id("cfev")
        _premise_correction_events(s, old_item, new_item, correction_event_id)

        # d. checkpoint 快照留底（旧值）
        _make_checkpoint(
            s, old_item, before, actor or reason or "late_correction", trigger="late_correction"
        )

        # 落账：ConflictEvent(kind="override") detail 契约（spec §4.2 步骤 1/2）
        s.add(
            ConflictEvent(
                id=correction_event_id,
                memory_id=old_item.id,
                # 票 49：incoming_ref 是冲突判别的「对方主张」引用位——存全长
                # （语义完整性优先，工单口径；content 有摄取上界，账本不受无界输入威胁）
                incoming_ref=new_item.content,
                kind="override",
                detail={
                    "correction_type": correction_type,
                    "old_event_time": iso_utc(old_item.event_time) or None,
                    "new_event_time": iso_utc(new_item.event_time) or None,
                    "valid_to_anchor": iso_utc(anchor) or None,
                    "recency_axis": "event" if new_item.event_time else "created",
                    "approximated": approximated,
                    "clamped": clamped,
                    "anchor_raw": iso_utc(anchor_raw) or None,
                    "reason": reason,
                    "actor": actor,
                },
                status="resolved",
            )
        )
        s.add_all([old_item, new_item])
        s.flush()  # 同事务落写（commit 时机归调用方；避免 refresh 读回旧值）
        if own_session:
            s.commit()
        return {
            "ok": True,
            "old_id": old_item.id,
            "new_id": new_item.id,
            "valid_to_anchor": iso_utc(anchor) or None,
            "clamped": clamped,
            "approximated": approximated,
        }
    except Exception as exc:  # noqa: BLE001 —— 事务失败如实上抛给调用方处置
        # 票 13：返回体虽带 error 明细，调用方（worker/批量闭环）可能不消费——
        # 同步 warning 留痕，失败不无迹可查
        logger.warning(
            "替换型迟到更正失败 old=%s new=%s：%s",
            old_item.id,
            new_item.id,
            exc,
        )
        if own_session:
            s.rollback()
        return {"ok": False, "error": str(exc)}
    finally:
        if own_session:
            s.close()


def apply_expire_correction(
    old_item: MemoryItem,
    *,
    valid_to: datetime,
    reason: str = "",
    actor: str = "",
    session=None,
) -> dict:
    """失效型：事实自然到期，无新值、无 supersedes 边——仅回写 valid_to（I3 校验：违例拒写）。"""
    own_session = session is None
    s = session or db_get_session()
    try:
        vt_norm = _ensure_utc(valid_to)
        vf_norm = _ensure_utc(old_item.valid_from) if old_item.valid_from else None
        if vf_norm is not None and vt_norm < vf_norm:
            return {"ok": False, "error": "I3: valid_to < valid_from"}
        before = old_item.model_dump(mode="json")  # 突变前真实快照（票 13，同 promoter 口径）
        old_item.valid_to = vt_norm
        _make_checkpoint(
            s, old_item, before, actor or reason or "expire", trigger="late_correction"
        )
        s.add(
            ConflictEvent(
                id=new_id("cfev"),
                memory_id=old_item.id,
                # 票 49：reason 是调用方无界输入——保留钳制但被截必须可见
                incoming_ref=truncate_codepoints(reason, 200, "..."),
                kind="override",
                detail={
                    "correction_type": "expire",
                    "valid_to_anchor": iso_utc(valid_to),
                    "approximated": False,
                    "clamped": False,
                    "actor": actor,
                },
                status="resolved",
            )
        )
        s.add(old_item)
        s.flush()  # 同事务落写（commit 时机归调用方）
        if own_session:
            s.commit()
        return {"ok": True, "old_id": old_item.id, "valid_to": iso_utc(vt_norm)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("失效型迟到更正失败 old=%s：%s", old_item.id, exc)
        if own_session:
            s.rollback()
        return {"ok": False, "error": str(exc)}
    finally:
        if own_session:
            s.close()


def db_get_session():
    from lantai.storage import db

    return db.get_session()
