"""考功（ADR-0031 / ADR-0078）：长程反馈驱动的记忆价值演化与升降评定核心服务。

基于认知层 KaogongEngine 统一封装：
1. evaluate_memory_item_grade: 纯函数评估单条记忆功过（保持历史契约兼容）；
2. run_kaogong_cycle: 批量执行升降级并落库；
3. get_kaogong_report: 获取最新考功评定审计报告；
4. kaogong_inspect_service: 单条记忆多因子价值深度考评。
"""

from typing import Any

from sqlmodel import Session, select

from lantai.cognition.kaogong import KaogongEngine, KaogongResult
from lantai.models.tables import MemoryItem
from lantai.storage import db


def evaluate_memory_item_grade(memory: MemoryItem) -> dict[str, Any]:
    """纯函数评估单条记忆的功过评级（基于 KaogongEngine，保持历史契约兼容）。"""
    res: KaogongResult = KaogongEngine.evaluate_item(memory)
    # 转换为服务层历史结构字典
    out: dict[str, Any] = {
        "action": res.action,
        "memory_id": res.memory_id,
        "reason": res.reason,
        "score": res.score,
        "score_factors": res.score_factors,
    }
    if res.action == "promote_longterm":
        out["new_tier"] = res.new_tier
        out["new_decay_class"] = "semantic"
        out["new_importance"] = res.new_importance
    elif res.action == "demote_deprecate":
        out["new_importance"] = res.new_importance
    return out


def run_kaogong_cycle(
    session: Session | None = None, principal=None, limit: int = 100, *, dry_run: bool = False
) -> dict[str, Any]:
    """Run a cycle or inspect its proposed changes without committing."""
    engine = KaogongEngine(session=session, principal=principal)
    if not dry_run:
        from lantai.core.settings import settings

        if settings.KAOGONG_PAIRED_ACCEPTANCE_ENABLED and principal is not None:
            if session is None:
                with db.get_session() as owned_session:
                    return run_kaogong_cycle(owned_session, principal, limit)
            return _run_replayed_cycle(session, principal, limit)
        return engine.run_cycle(limit=limit)

    if session is None:
        with db.get_session() as owned_session:
            return run_kaogong_cycle(owned_session, principal, limit, dry_run=True)
    if principal is None:
        return {"dry_run": True, "evaluated": 0, "details": [], "skipped_no_principal": True}
    query = select(MemoryItem).where(MemoryItem.status == "active").order_by(MemoryItem.id)
    scope = engine._owned_scope()
    if scope is not None:
        query = query.where(scope)
    items = session.exec(query.limit(limit)).all()
    details = [
        engine.evaluate_item(item).to_dict()
        for item in items
        if engine._check_access(owner_id=item.user_id, tenant_id=item.tenant_id)
    ]
    return {"dry_run": True, "evaluated": len(details), "details": details}


def _run_replayed_cycle(session: Session, principal, limit: int) -> dict:
    """Compare an uncommitted proposal on scoped, explicitly used recall receipts."""
    from lantai.core.acl import viewer_of
    from lantai.core.logger import logger
    from lantai.eval.batch_acceptance import paired_acceptance
    from lantai.models.tables import RetrievalEvent
    from lantai.retrieval.hybrid import hybrid_search

    if session.new or session.dirty or session.deleted:
        raise ValueError("批量验收需要没有未提交修改的独立会话")
    engine = KaogongEngine(session=session, principal=principal)
    query = (
        select(RetrievalEvent)
        .where(
            RetrievalEvent.user_id == viewer_of(principal),
            RetrievalEvent.tenant_id == getattr(principal, "tenant_id", None),
            RetrievalEvent.agent_id == getattr(principal, "agent_id", None),
            RetrievalEvent.query_text != "",
            RetrievalEvent.is_system_noise.is_(False),
        )
        .order_by(RetrievalEvent.created_at.desc())
        .limit(30)
    )
    events = [event for event in session.exec(query).all() if event.used_ids]
    if not events:
        logger.info("考功批量验收：没有可回放且明确用过的查询，沿用既有判定")
        result = engine.run_cycle(limit=limit)
        result["batch_acceptance"] = {"accepted": True, "reason": "no_replay_data_legacy_fallback"}
        return result

    def replay():
        values = {}
        for event in events:
            hits = hybrid_search(
                event.query_text, session=session, principal=principal, use_rerank=False
            )
            ids = {hit["memory"]["id"] for hit in hits}
            values[event.id] = set(event.used_ids).issubset(ids)
        return values

    before = [replay(), replay()]

    def validate(_session):
        result = paired_acceptance(before, [replay(), replay()])
        if not result["accepted"]:
            logger.info("kaogong_batch_rejected: %s", result["reason"])
        return result

    # Validate the actual conditional writes, then commit that same transaction.
    # A rejection or replay exception rolls back only this cycle's savepoint.
    return engine.run_cycle(limit=limit, before_commit=validate)


def get_kaogong_report(session: Session | None = None, principal=None) -> dict[str, Any]:
    """获取最新考功报告。若尚无报告则执行一次。"""
    engine = KaogongEngine(session=session, principal=principal)
    return engine.get_report()


def kaogong_inspect_service(
    memory_id: str,
    session: Session | None = None,
    principal=None,
    write: bool = False,
) -> dict[str, Any]:
    """对单条记忆执行深度多因子考功审查（只读审评或直接落库）。"""
    mem_id = (memory_id or "").strip()
    if not mem_id:
        raise ValueError("memory_id 不能为空")

    def _run(s: Session) -> dict[str, Any]:
        engine = KaogongEngine(session=s, principal=principal)
        if write:
            res = engine.evaluate_memory_id(mem_id)
        else:
            mem = s.get(MemoryItem, mem_id)
            if not mem:
                raise ValueError(f"记忆记录未找到: {mem_id}")
            if not engine._check_access(owner_id=mem.user_id, tenant_id=mem.tenant_id):
                raise PermissionError(f"无权查看此记忆考功详情（行级隔离）: {mem_id}")
            res = engine.evaluate_item(mem)
        return res.to_dict(fenced=True)

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)
