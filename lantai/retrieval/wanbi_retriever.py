"""完璧（ADR-0057）：多实体事实检索与投影查询服务。

以事实主表（FactAtomic）为唯一权威，通过实体投影表（FactEntity）进行索引反查，
保证检索返回的多实体事实结构保整，不丢失关联主体与关系谓词。
"""

import re
from typing import Any

from sqlalchemy import and_, func, true
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, col, select

from lantai.core.acl import is_system_viewer, viewer_of
from lantai.core.time import iso_utc, utcnow
from lantai.models.tables import FactAtomic, FactEntity, MemoryItem


def fact_source_alive_clause():
    """来源存活谓词（需配合 FactAtomic LEFT JOIN MemoryItem 使用）。

    无来源事实放行；有来源事实要求来源记忆存在且 status == 'active'。

    X-01（票 05-v0660-release-gate.md · P0-A）升为**公开**单一真源：`memory`
    是软删除、`fact_atomic` 不级联，所以任何读 `fact_atomic` 的通道都必须用同一
    口径判存活——此前只有本文件三处用了它，贯珠与探颐各自裸查事实表，已删隐私
    照样回流。私有名保留为别名（本文件内既有调用点不动，避免无意义 churn）。
    """
    return (col(FactAtomic.source_memory_id).is_(None)) | (col(MemoryItem.status) == "active")


_source_alive_clause = fact_source_alive_clause


def _fact_scope(principal: Any = None):
    """事实归属过滤：principal 为 None 或 admin 时放行，否则限制 user_id 匹配或为 NULL。"""
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return None
    viewer = viewer_of(principal)
    return (FactAtomic.user_id == viewer) | (FactAtomic.user_id.is_(None))


def fact_visibility_clause(
    principal: Any = None, *, as_of: Any = None, as_of_recorded: Any = None
) -> ColumnElement[bool]:
    """SQL 候选预筛；半开有效期还须经 fact_matches_temporal_view 精确校验。"""
    from lantai.retrieval.temporal import _ensure_utc

    conditions = [true()]
    if (
        principal is not None
        and not bool(getattr(principal, "is_admin", False))
        and not is_system_viewer(principal)
    ):
        conditions.append(
            (FactAtomic.user_id == viewer_of(principal)) | (FactAtomic.user_id.is_(None))
        )
        tenant_id = getattr(principal, "tenant_id", None)
        if tenant_id:
            conditions.append(
                (FactAtomic.tenant_id == tenant_id) | (FactAtomic.tenant_id.is_(None))
            )
        agent_id = getattr(principal, "agent_id", None)
        if agent_id:
            conditions.append((FactAtomic.agent_id == agent_id) | (FactAtomic.agent_id.is_(None)))
    view_time = iso_utc(_ensure_utc(as_of) if as_of is not None else utcnow())
    conditions.extend(
        [
            (FactAtomic.valid_from.is_(None))
            | (func.datetime(FactAtomic.valid_from) <= func.datetime(view_time)),
            (FactAtomic.valid_to.is_(None))
            | (func.datetime(FactAtomic.valid_to) >= func.datetime(view_time)),
        ]
    )
    if as_of_recorded is not None:
        conditions.append(FactAtomic.created_at <= _ensure_utc(as_of_recorded))
    return and_(*conditions)


def fact_matches_temporal_view(
    fact: FactAtomic, *, as_of: Any = None, as_of_recorded: Any = None
) -> bool:
    """按 UTC 微秒精度校验事实半开有效期及记录时点，不改写原始字段。"""
    from lantai.retrieval.temporal import _ensure_utc

    view_time = _ensure_utc(as_of) if as_of is not None else utcnow()
    recorded_cutoff = _ensure_utc(as_of_recorded) if as_of_recorded is not None else None
    try:
        if fact.valid_from is not None and _ensure_utc(fact.valid_from) > view_time:
            return False
        if fact.valid_to is not None and _ensure_utc(fact.valid_to) <= view_time:
            return False
        if recorded_cutoff is not None:
            if fact.created_at is None or _ensure_utc(fact.created_at) > recorded_cutoff:
                return False
    except (TypeError, ValueError):
        return False
    return True


def _hydrate_facts_with_projections(session: Session, facts: list[FactAtomic]) -> list[dict]:
    """批量装配 FactAtomic 实例列表与其对应的 FactEntity 实体投影。消除重复代码。"""
    if not facts:
        return []
    fact_ids = [f.id for f in facts]
    stmt = select(FactEntity).where(col(FactEntity.fact_id).in_(fact_ids))
    all_proj = session.exec(stmt).all()

    proj_map: dict[str, list[dict]] = {}
    for proj in all_proj:
        proj_map.setdefault(proj.fact_id, []).append({"name": proj.entity_name, "role": proj.role})

    out = []
    for f in facts:
        out.append(
            {
                "id": f.id,
                "statement": f.statement,
                "predicate": f.predicate,
                "object": f.object,
                "confidence": f.confidence,
                "valid_from": f.valid_from,
                "valid_to": f.valid_to,
                "source_memory_id": f.source_memory_id,
                "layer": "h1",  # 磨勘（v0.29 · MCMA 建议项 4）：完璧原子事实归属 H1 情境事实层
                "entities": proj_map.get(f.id, []),
            }
        )
    return out


def get_facts_by_entity(session: Session, entity_name: str, principal: Any = None) -> list[dict]:
    """按归一化实体名称反查所有相关的原子事实，并聚合投影实体。"""
    if not entity_name:
        return []

    # 1. 查询匹配实体的 fact_id 集合
    stmt_entity = select(FactEntity.fact_id).where(FactEntity.entity_name == entity_name)
    fact_ids = session.exec(stmt_entity).all()
    if not fact_ids:
        return []

    # 2. 查询 FactAtomic 事实主表（带归属过滤与置信度过滤）
    stmt_fact = (
        select(FactAtomic)
        .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
        .where(col(FactAtomic.id).in_(fact_ids))
        .where(FactAtomic.confidence > 0.0)
        .where(_source_alive_clause())
    )
    scope = _fact_scope(principal)
    if scope is not None:
        stmt_fact = stmt_fact.where(scope)
    facts = session.exec(stmt_fact).all()
    return _hydrate_facts_with_projections(session, list(facts))


def get_facts_by_predicate(session: Session, predicate: str, principal: Any = None) -> list[dict]:
    """按谓词查询原子事实。"""
    if not predicate:
        return []

    stmt_fact = (
        select(FactAtomic)
        .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
        .where(FactAtomic.predicate == predicate)
        .where(FactAtomic.confidence > 0.0)
        .where(_source_alive_clause())
    )
    scope = _fact_scope(principal)
    if scope is not None:
        stmt_fact = stmt_fact.where(scope)
    facts = session.exec(stmt_fact).all()
    return _hydrate_facts_with_projections(session, list(facts))


def search_atomic_facts_by_query(
    session: Session,
    query: str,
    principal: Any = None,
    limit: int = 5,
    as_of: Any = None,
    as_of_recorded: Any = None,
    source_memory_ids: list[str] | None = None,
) -> list[dict]:
    """通过 query 中的实体名或子串反查原子事实。

    1. 从 query 提取候选词精准反查 FactEntity（非全表扫）；
    2. 或通过 query 匹配 statement（必须同时满足 confidence > 0 且在指定时态时点有效）；
    3. 返回聚合了全部关联实体的原子事实列表。
    """
    if not query or not query.strip() or limit == 0:
        return []
    if source_memory_ids is not None and not source_memory_ids:
        return []

    # 从 query 中切取潜在实体词候选（jieba 分词 + 英文/中文词提取）
    candidates = set()
    try:
        import jieba

        for term in jieba.lcut(query):
            term = term.strip()
            if len(term) >= 2:
                candidates.add(term)
    except Exception:
        # 降级提取连续中文字符串或英文词
        candidates.update(re.findall(r"[一-龥]{2,}|[A-Za-z0-9_-]{2,}", query))

    matched_fact_ids = set()
    if candidates:
        stmt_entity = select(FactEntity.fact_id).where(
            col(FactEntity.entity_name).in_(list(candidates))
        )
        matched_fact_ids.update(session.exec(stmt_entity).all())

    # 查 FactAtomic，严格约束 confidence > 0.0。
    # 来源约束只作用于「有来源」的事实：source_memory_id 为空的事实（schema 允许，
    # 抽取/手工/基准写入都会产生）照常可检索；有来源的事实，来源记忆必须仍存在且为
    # active（来源已删除 -> LEFT JOIN 得 NULL -> 排除；来源已归档/撤回 -> 排除）。
    stmt_fact = (
        select(FactAtomic)
        .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
        .where(FactAtomic.confidence > 0.0)
        .where(_source_alive_clause())
    )

    view_time = as_of if as_of is not None else utcnow()
    stmt_fact = stmt_fact.where(
        fact_visibility_clause(principal, as_of=view_time, as_of_recorded=as_of_recorded)
    )
    if source_memory_ids is not None:
        stmt_fact = stmt_fact.where(col(FactAtomic.source_memory_id).in_(source_memory_ids))

    # 统一过滤条件：实体反查命中的 fact_ids 或 statement 包含检索词
    from sqlmodel import or_

    conditions = []
    if matched_fact_ids:
        conditions.append(col(FactAtomic.id).in_(list(matched_fact_ids)))

    # statement 包含候选词或 query 前段
    for term in sorted(candidates, key=len, reverse=True)[:5]:
        conditions.append(col(FactAtomic.statement).contains(term))
    if len(query.strip()) >= 2:
        conditions.append(col(FactAtomic.statement).contains(query.strip()[:30]))

    if conditions:
        stmt_fact = stmt_fact.where(or_(*conditions))

    # SQLite datetime() 截至秒；精确过滤必须先于截断，避免未来事实占满名额。
    facts = []
    for fact in session.exec(stmt_fact):
        if not fact_matches_temporal_view(fact, as_of=view_time, as_of_recorded=as_of_recorded):
            continue
        facts.append(fact)
        if limit > 0 and len(facts) >= limit:
            break
    return _hydrate_facts_with_projections(session, facts)
