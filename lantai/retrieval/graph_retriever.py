"""贯珠（ADR-0035）：基于图谱拓扑的二度语义联想与多跳召回。

提供：
1. expand_graph_associations: 从种子记忆出发，沿 MemoryEdge 展开 1~2 度 BFS 关联联想；
2. graph_augmented_search: 混合检索初筛 + 图拓扑扩召一体化搜索。
"""

from collections import deque

from sqlmodel import Session, or_, select

from lantai.core.acl import (
    is_system_viewer,
    memory_is_visible,
    read_lanes,
    validate_optional_namespace,
    viewer_of,
)
from lantai.core.logger import logger
from lantai.core.time import utcnow
from lantai.models.tables import MemoryEdge, MemoryItem
from lantai.retrieval.hybrid import (
    RetrievalParams,
    _converge_principal,
    _load_scoped_items,
    hybrid_search,
)
from lantai.storage import db


def _edge_scope(principal, as_of_recorded=None):
    """边自身的用户、租户、代理归属与记录时点过滤。

    NULL 归属老边兼容放行；显式管理员或系统身份豁免身份限制，但记录时点
    仍生效。公开检索入口先将 None 收敛为 default，再调用本函数。
    """
    privileged = (
        principal is None
        or bool(getattr(principal, "is_admin", False))
        or is_system_viewer(principal)
    )
    scope = None
    if not privileged:
        viewer = viewer_of(principal)
        scope = (MemoryEdge.user_id == viewer) | (MemoryEdge.user_id.is_(None))
        tenant_id = getattr(principal, "tenant_id", None)
        if tenant_id:
            scope &= (MemoryEdge.tenant_id == tenant_id) | (MemoryEdge.tenant_id.is_(None))
        agent_id = getattr(principal, "agent_id", None)
        if agent_id:
            scope &= (MemoryEdge.agent_id == agent_id) | (MemoryEdge.agent_id.is_(None))
    if as_of_recorded is not None:
        from lantai.retrieval.temporal import _ensure_utc

        recorded_scope = MemoryEdge.created_at <= _ensure_utc(as_of_recorded)
        scope = recorded_scope if scope is None else scope & recorded_scope
    return scope


def _owns(mem, principal) -> bool:
    """Memory ownership, tenant and lane scope before graph traversal."""
    return memory_is_visible(principal, user_id=mem.user_id, tenant_id=mem.tenant_id, lane=mem.lane)


def _effective_lanes(principal, requested: list[str] | None) -> list[str] | None:
    effective = requested
    for authorized in (read_lanes(principal), getattr(principal, "allowed_lanes", None)):
        if authorized is not None:
            effective = (
                list(authorized)
                if effective is None
                else [lane for lane in effective if lane in authorized]
            )
    return effective


def one_hop_neighbor_ids(
    seed_memory_ids: list[str],
    *,
    min_edge_conf: float = 0.5,
    max_neighbors: int = 10,
    session: Session | None = None,
    principal=None,
    as_of_recorded=None,
) -> list[dict]:
    """Return one-hop neighbor IDs without returning memory content.

    This is the narrow graph channel for ordinary hybrid search. It only walks
    edges owned by the current principal (or NULL-owned legacy edges) and never
    reads ``MemoryItem`` rows; callers must rehydrate these IDs through the same
    scope/temporal filters as the main search before scoring. Keeping content
    out of this helper prevents an unrehydrated graph row from leaking into a
    response.
    """
    seeds = [memory_id for memory_id in seed_memory_ids if memory_id]
    if not seeds or max_neighbors <= 0:
        return []
    seed_set = set(seeds)
    scope = _edge_scope(_converge_principal(principal), as_of_recorded=as_of_recorded)

    def _traverse(s: Session) -> list[dict]:
        statement = (
            select(MemoryEdge)
            .where(
                or_(
                    MemoryEdge.source_memory_id.in_(seeds),
                    MemoryEdge.target_memory_id.in_(seeds),
                )
            )
            .where(MemoryEdge.confidence >= min_edge_conf)
        )
        if scope is not None:
            statement = statement.where(scope)

        by_neighbor: dict[str, dict] = {}
        for edge in s.exec(statement).all():
            neighbor_id = (
                edge.target_memory_id
                if edge.source_memory_id in seed_set
                else edge.source_memory_id
            )
            if not neighbor_id or neighbor_id in seed_set:
                continue
            current = by_neighbor.get(neighbor_id)
            if current is None or edge.confidence > current["edge_confidence"]:
                by_neighbor[neighbor_id] = {
                    "memory_id": neighbor_id,
                    "via_memory_id": (
                        edge.source_memory_id
                        if edge.target_memory_id == neighbor_id
                        else edge.target_memory_id
                    ),
                    "relation": edge.relation,
                    "edge_confidence": edge.confidence,
                }
        return sorted(by_neighbor.values(), key=lambda item: item["edge_confidence"], reverse=True)[
            :max_neighbors
        ]

    if session is not None:
        return _traverse(session)
    with db.get_session() as s:
        return _traverse(s)


def expand_graph_associations(
    seed_memory_ids: list[str],
    max_hops: int = 2,
    min_edge_conf: float = 0.5,
    max_expanded: int = 10,
    session: Session | None = None,
    allowed_lanes: list[str] | None = None,
    principal=None,
    *,
    namespace: str | None = None,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    domain: str | None = None,
    memory_types: list[str] | None = None,
    shared_scope: str | None = None,
) -> list[dict]:
    """沿实体图谱进行 1~2 步广度优先（BFS）联想遍历。

    种子与邻居复用主搜索的权威行过滤；只有通过校验的节点才能成为下一跳
    或事实来源。边与原子事实还分别检查自身身份、有效期和记录时点。
    """
    namespace = validate_optional_namespace(namespace)
    principal = _converge_principal(principal)
    allowed_lanes = _effective_lanes(principal, allowed_lanes)
    seeds = [sid for sid in seed_memory_ids if sid]
    if not seeds or max_hops < 1 or allowed_lanes == []:
        return []

    scope = _edge_scope(principal, as_of_recorded=as_of_recorded)
    scope_kwargs = {
        "memory_types": memory_types,
        "lanes": allowed_lanes,
        "domain": domain,
        "shared_scope": shared_scope,
        "as_of": as_of,
        "time_from": time_from,
        "time_to": time_to,
        "as_of_recorded": as_of_recorded,
        # Explicit graph IDs retain verbatim rows; memory_types still narrows them.
        "params": RetrievalParams(verbatim_in_recall=True),
        "principal": principal,
        "namespace": namespace,
    }

    def _traverse(s: Session) -> list[dict]:
        accepted = {m.id for m in _load_scoped_items(seeds, session=s, **scope_kwargs)}
        visited = set(seeds)
        expanded: list[dict] = []
        queue = deque([(sid, 0) for sid in seeds if sid in accepted])

        while queue and len(expanded) < max_expanded:
            curr_id, curr_hop = queue.popleft()
            if curr_hop >= max_hops:
                continue

            # 查找以 curr_id 为起点或终点的所有满足置信度要求的边
            q = (
                select(MemoryEdge)
                .where(
                    or_(
                        MemoryEdge.source_memory_id == curr_id,
                        MemoryEdge.target_memory_id == curr_id,
                    )
                )
                .where(MemoryEdge.confidence >= min_edge_conf)
            )
            if scope is not None:
                q = q.where(scope)
            edges = s.exec(q).all()

            for edge in edges:
                neighbor_id = (
                    edge.target_memory_id
                    if edge.source_memory_id == curr_id
                    else edge.source_memory_id
                )
                if neighbor_id in visited:
                    continue

                visited.add(neighbor_id)
                next_hop = curr_hop + 1

                neighbors = _load_scoped_items([neighbor_id], session=s, **scope_kwargs)
                if not neighbors:
                    continue
                neighbor_item = neighbors[0]
                accepted.add(neighbor_id)
                expanded.append(
                    {
                        "memory_id": neighbor_id,
                        "hop": next_hop,
                        "via_memory_id": curr_id,
                        "relation": edge.relation,
                        "edge_confidence": edge.confidence,
                        "content": neighbor_item.content,
                        "lane": neighbor_item.lane,
                        "domain": getattr(neighbor_item, "domain", "user"),
                    }
                )
                queue.append((neighbor_id, next_hop))
                if len(expanded) >= max_expanded:
                    break

        # 完璧（ADR-0057）：沿原子事实（FactAtomic / FactEntity）展开多实体保整关联与二度实体联想
        try:
            from sqlmodel import col

            from lantai.models.tables import FactAtomic, FactEntity
            from lantai.retrieval.wanbi_retriever import (
                fact_matches_temporal_view,
                fact_read_scope,
                fact_source_alive_clause,
                fact_validity_clause,
                fact_visibility_clause,
            )

            # 1. 从已访问的种子与邻居关联的 source_memory_id 反查对应事实
            # 原子事实没有事件轴，无法证明满足显式事件窗口时不扩散。
            source_ids = [] if time_from is not None or time_to is not None else list(accepted)
            view_time = as_of if as_of is not None else utcnow()
            fact_scope = fact_read_scope(principal, allowed_lanes)
            validity = fact_validity_clause(view_time, include_source=True)
            # X-01（P0-A）：fact_atomic 不随 memory 软删除级联，一跳反查必须 JOIN
            # 回来源判存活，否则已归档记忆的隐私原文以 content 回流图谱联想。
            f_stmt = (
                select(FactAtomic, MemoryItem)
                .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
                .where(fact_source_alive_clause())
                .where(validity)
                .where(col(FactAtomic.source_memory_id).in_(source_ids))
                .where(FactAtomic.confidence >= min_edge_conf)
                .where(
                    fact_visibility_clause(
                        principal, as_of=view_time, as_of_recorded=as_of_recorded
                    )
                )
            )
            if fact_scope is not None:
                f_stmt = f_stmt.where(fact_scope)
            facts = [
                fact
                for fact, source in s.exec(f_stmt).all()
                if fact_matches_temporal_view(
                    fact, source=source, as_of=view_time, as_of_recorded=as_of_recorded
                )
            ]

            # 2. 沿 fact_entity 做二度拓扑实体扩散：若已命中事实，查询包含相同实体的其他原子事实
            all_fact_ids = [f.id for f in facts]
            if all_fact_ids:
                seed_ents_stmt = select(FactEntity.entity_name).where(
                    col(FactEntity.fact_id).in_(all_fact_ids)
                )
                shared_entity_names = list(set(s.exec(seed_ents_stmt).all()))
                if shared_entity_names and len(facts) < max_expanded:
                    # 反查共享这些实体的二度原子事实
                    co_fact_ids_stmt = (
                        select(FactEntity.fact_id)
                        .where(col(FactEntity.entity_name).in_(shared_entity_names))
                        .where(~col(FactEntity.fact_id).in_(all_fact_ids))
                    )
                    co_fact_ids = list(set(s.exec(co_fact_ids_stmt).all()))
                    if co_fact_ids:
                        # X-01（P0-A）：二度实体扩散同样必须判来源存活（同上一跳）
                        f2_stmt = (
                            select(FactAtomic, MemoryItem)
                            .outerjoin(
                                MemoryItem,
                                col(FactAtomic.source_memory_id) == col(MemoryItem.id),
                            )
                            .where(fact_source_alive_clause())
                            .where(validity)
                            .where(col(FactAtomic.id).in_(co_fact_ids))
                            .where(FactAtomic.confidence >= min_edge_conf)
                            .where(
                                fact_visibility_clause(
                                    principal, as_of=view_time, as_of_recorded=as_of_recorded
                                )
                            )
                        )
                        if fact_scope is not None:
                            f2_stmt = f2_stmt.where(fact_scope)
                        f2_candidates = [
                            fact
                            for fact, source in s.exec(f2_stmt).all()
                            if fact_matches_temporal_view(
                                fact,
                                source=source,
                                as_of=view_time,
                                as_of_recorded=as_of_recorded,
                            )
                        ]
                        candidate_sources = {
                            fact.source_memory_id for fact in f2_candidates if fact.source_memory_id
                        }
                        visible_sources = {
                            memory.id
                            for memory in _load_scoped_items(
                                candidate_sources, session=s, **scope_kwargs
                            )
                        }
                        allow_orphans = (
                            namespace is None
                            and allowed_lanes is None
                            and not memory_types
                            and domain in (None, "all")
                            and shared_scope in (None, "all")
                        )
                        f2_facts = [
                            fact
                            for fact in f2_candidates
                            if fact.source_memory_id in visible_sources
                            or (fact.source_memory_id is None and allow_orphans)
                        ][: max_expanded - len(facts)]
                        facts.extend(f2_facts)

            # 批量加载全部事实的实体投影，彻底消除循环内 N+1 查询
            final_fact_ids = [f.id for f in facts]
            proj_map: dict[str, list[str]] = {}
            if final_fact_ids:
                all_proj_stmt = select(FactEntity).where(
                    col(FactEntity.fact_id).in_(final_fact_ids)
                )
                for pe in s.exec(all_proj_stmt).all():
                    proj_map.setdefault(pe.fact_id, []).append(pe.entity_name)

            for f in facts:
                if len(expanded) >= max_expanded:
                    break
                expanded.append(
                    {
                        "memory_id": f.source_memory_id or f.id,
                        "hop": 1 if f.source_memory_id in accepted else 2,
                        "via_memory_id": f.source_memory_id or "fact_atomic",
                        "relation": f"wanbi:{f.predicate}",
                        "edge_confidence": f.confidence,
                        "content": f.statement,
                        "lane": "fact",
                        "domain": "entity_network",
                        "entities": proj_map.get(f.id, []),
                    }
                )
        except Exception as exc:
            logger.warning("贯珠完璧原子事实扩散跳过: %s", exc)

        logger.info(
            "贯珠：从 %d 个种子出发，经 %d 跳展开 %d 条图谱联想记忆",
            len(seeds),
            max_hops,
            len(expanded),
        )
        return expanded

    if session is not None:
        return _traverse(session)
    with db.get_session() as s:
        return _traverse(s)


def _guard_associated_superseded(
    associated: list[dict],
    primary_results: list,
    query: str,
    session: Session | None,
) -> list[dict]:
    """联想面的更正闸：口径与 `supersede._apply_supersede_guard` 逐条对齐。

    - 只动 lifecycle_status == superseded 且 superseded_by 非空的记忆邻居；
    - 问句不带回看词、且取代它的新记忆就在本次响应里（primary 或联想面）→ 丢掉；
    - 否则保留，content 前加「[已更正：YYYY-MM-DD 起不再成立，仅作历史]」。

    完璧事实条目（带 entities 字段，允许空列表）不在本闸范围：它们的时态边界由更正链
    级联对齐（late_correction 步骤 c），条目上也没有记忆级 lifecycle 字段。
    开关沿用 SHELL_HOOK_SUPERSEDED_GUARD；不改入参、不写库。
    """
    from lantai.core.settings import settings
    from lantai.retrieval.supersede import _RETROSPECTIVE_RE, _superseded_marker

    if not associated or not getattr(settings, "SHELL_HOOK_SUPERSEDED_GUARD", True):
        return associated

    mem_ids = [
        a.get("memory_id")
        for a in associated
        if isinstance(a, dict) and "entities" not in a and a.get("memory_id")
    ]
    if not mem_ids:
        return associated

    def _load(s: Session) -> dict[str, dict]:
        from sqlmodel import col

        rows = s.exec(select(MemoryItem).where(col(MemoryItem.id).in_(mem_ids))).all()
        info: dict[str, dict] = {}
        for row in rows:
            if str(row.lifecycle_status or "") == "superseded" and row.superseded_by:
                info[row.id] = {
                    "superseded_by": row.superseded_by,
                    "valid_to": row.valid_to,
                    "superseded_at": row.superseded_at,
                }
        return info

    try:
        if session is not None:
            superseded = _load(session)
        else:
            with db.get_session() as s:
                superseded = _load(s)
    except Exception as exc:  # best-effort：查不到就按旧行为返回，不拖垮检索
        logger.warning("贯珠更正闸：联想面 lifecycle 查询失败，原样返回: %s", exc)
        return associated
    if not superseded:
        return associated

    present: set[str] = set()
    for r in primary_results or []:
        if not isinstance(r, dict):
            continue
        mem = r.get("memory")
        rid = (mem.get("id") if isinstance(mem, dict) else None) or r.get("id")
        if rid:
            present.add(rid)
    present.update(mid for mid in mem_ids if mid)
    retrospective = bool(_RETROSPECTIVE_RE.search(query or ""))

    out: list[dict] = []
    dropped = 0
    for a in associated:
        mid = a.get("memory_id") if isinstance(a, dict) and "entities" not in a else None
        meta = superseded.get(mid) if mid else None
        if meta is None:
            out.append(a)
            continue
        if not retrospective and meta["superseded_by"] in present:
            dropped += 1
            continue
        marked = dict(a)
        marked["content"] = _superseded_marker(meta) + (a.get("content") or "")
        out.append(marked)
    if dropped:
        logger.info("贯珠更正闸：%d 条已被取代的旧值未进联想面（新值已在本次响应里）", dropped)
    return out


def graph_augmented_search(
    query: str,
    top_k: int = 5,
    max_hops: int = 2,
    min_edge_conf: float = 0.5,
    domain: str | None = None,
    session: Session | None = None,
    allowed_lanes: list[str] | None = None,
    principal=None,
    *,
    namespace: str | None = None,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    memory_types: list[str] | None = None,
    shared_scope: str | None = None,
) -> dict:
    """图增强混合检索：混合初筛 + 拓扑二度联想。

    请求范围与主体授权先取交集，再传给主搜索和图扩展；缺身份按 default
    收敛。显式时间视图保留历史值，不套当前态更正闸。
    """
    namespace = validate_optional_namespace(namespace)
    principal = _converge_principal(principal)
    allowed_lanes = _effective_lanes(principal, allowed_lanes)
    if allowed_lanes == []:
        return {"query": query, "primary_results": [], "associated_memories": []}
    scope_kwargs = {
        name: value
        for name, value in {
            "namespace": namespace,
            "as_of": as_of,
            "time_from": time_from,
            "time_to": time_to,
            "as_of_recorded": as_of_recorded,
            "memory_types": memory_types,
            "shared_scope": shared_scope,
        }.items()
        if value is not None
    }
    hybrid_kwargs = dict(scope_kwargs)
    if allowed_lanes is not None:
        hybrid_kwargs["lanes"] = allowed_lanes
    # 1. 混合检索初筛，调用方范围在正文进入远程重排前生效。
    primary_results = hybrid_search(
        query=query,
        top_k=top_k,
        domain=domain,
        session=session,
        principal=principal,
        **hybrid_kwargs,
    )
    if isinstance(primary_results, tuple):
        primary_results = primary_results[0]
    primary_results = [
        item
        for item in primary_results
        if memory_is_visible(
            principal,
            user_id=item.get("memory", {}).get("user_id"),
            tenant_id=item.get("memory", {}).get("tenant_id"),
            lane=item.get("memory", {}).get("lane"),
            allowed_lanes=allowed_lanes,
        )
    ]

    primary_ids = [item.get("id") or item.get("memory", {}).get("id") for item in primary_results]
    visible_ids = {
        memory.id
        for memory in _load_scoped_items(
            primary_ids,
            memory_types=memory_types,
            lanes=allowed_lanes,
            domain=domain,
            shared_scope=shared_scope,
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
            params=RetrievalParams(),
            principal=principal,
            session=session,
            namespace=namespace,
        )
    }
    primary_results = [
        item
        for item in primary_results
        if (item.get("id") or item.get("memory", {}).get("id")) in visible_ids
    ]

    # 2. 提取种子 ID
    seed_ids = []
    for item in primary_results:
        sid = item.get("id") or item.get("memory", {}).get("id")
        if sid:
            seed_ids.append(sid)

    # 3. 展开图谱联想
    associated = expand_graph_associations(
        seed_memory_ids=seed_ids,
        max_hops=max_hops,
        min_edge_conf=min_edge_conf,
        session=session,
        allowed_lanes=allowed_lanes,
        principal=principal,
        **({"domain": domain} if domain is not None else {}),
        **scope_kwargs,
    )

    # 种子取自授权过滤后、更正闸之前；当前态输出使用更正闸，显式历史视图跳过。
    from lantai.retrieval.supersede import _apply_supersede_guard

    has_time_view = any(value is not None for value in (as_of, time_from, time_to, as_of_recorded))
    if not has_time_view:
        primary_results = _apply_supersede_guard(primary_results, query)

    # 5. 更正闸·联想面（巡检 2026-11-07 22:00）：票 13 只给 primary_results 套了闸，
    # 可 `late_correction.apply_supersede_correction` 会写一条 new → old 的
    # `supersedes` 边——新值一进种子，旧值就沿这条边以 hop=1 回到
    # associated_memories，正文裸返、不带任何标记（旧值 status 仍是 active，
    # 邻居判定只看 status）。同一响应里 primary 刚丢掉的旧值又从联想面回来了。
    if not has_time_view:
        associated = _guard_associated_superseded(associated, primary_results, query, session)

    return {
        "query": query,
        "primary_results": primary_results,
        "associated_memories": associated,
    }
