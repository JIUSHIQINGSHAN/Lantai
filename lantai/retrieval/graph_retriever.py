"""贯珠（ADR-0035）：基于图谱拓扑的二度语义联想与多跳召回。

提供：
1. expand_graph_associations: 从种子记忆出发，沿 MemoryEdge 展开 1~2 度 BFS 关联联想；
2. graph_augmented_search: 混合检索初筛 + 图拓扑扩召一体化搜索。
"""

from collections import deque

from sqlmodel import Session, or_, select

from lantai.core.acl import memory_is_visible, read_lanes, viewer_of
from lantai.core.logger import logger
from lantai.core.time import utcnow
from lantai.models.tables import MemoryEdge, MemoryItem
from lantai.retrieval.hybrid import hybrid_search
from lantai.storage import db


def _edge_scope(principal):
    """边的归属 scope（票 `.scratch/readside-gaps/17`）。

    `MemoryEdge` **有**归属四元组却从不按归属过滤——贯珠的边查询一个
    条件都不带，种子集明明已按 principal 收窄，边这一层照样跨用户：
    任何一条从 A 的记忆指向 B 的记忆的边（A 自己建的、B 自己建的、
    票 16 的无归属 apply 造的 supersedes、票 18 的 obsidian 造的 links
    都算）都让 B 的记忆成为 A 种子的「邻居」。

    口径同前 14 票：admin / `principal=None` → `None`（不过滤，worker 不能
    空转）；否则 `user_id == viewer OR IS NULL`。**NULL 属主老边必须可通行**
    ——真实库的边绝大多数是迁移前的历史行，判不可见会让整张图断连。
    """
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return None
    viewer = viewer_of(principal)
    scope = (MemoryEdge.user_id == viewer) | (MemoryEdge.user_id.is_(None))
    tenant = getattr(principal, "tenant_id", None)
    if tenant:
        scope &= (MemoryEdge.tenant_id == tenant) | (MemoryEdge.tenant_id.is_(None))
    return scope


def _owns(mem, principal) -> bool:
    """Memory ownership, tenant and lane scope before graph traversal."""
    return memory_is_visible(principal, user_id=mem.user_id, tenant_id=mem.tenant_id, lane=mem.lane)


def expand_graph_associations(
    seed_memory_ids: list[str],
    max_hops: int = 2,
    min_edge_conf: float = 0.5,
    max_expanded: int = 10,
    session: Session | None = None,
    allowed_lanes: list[str] | None = None,
    principal=None,
) -> list[dict]:
    """沿实体图谱进行 1~2 步广度优先（BFS）联想遍历。

    归属（票 `.scratch/readside-gaps/17`）：边查询补 `_edge_scope`，
    `s.get(MemoryItem, neighbor_id)` 取到行后补 `_owns`。**两处都要**——
    边决定走哪条路，行决定露出什么；`session.get` 按主键直读、绕开 SQL
    层 scope，是票 14 踩过两次的盲区。

    差分探针（`probe_edge_scope_leak.py`，729 种形状）实测的**当前分工**：
    行层 `_owns` 一个人就挡住了全部跨用户正文——被拒的邻居在
    `queue.append` 之前就 `continue`，所以 B 的行永远不会变成 `curr_id`
    去带出下一跳；边层的可观测价值是**收窄遍历**（不沿别人的边走，
    也不把边上的 `relation` / `confidence` / `via_memory_id` 交出去）。
    **别把 `queue.append` 挪到 `_owns` 判定之前**——那一挪，行层立刻不够用，
    `tests/test_graph_ownership.py::TestGraphRejectedNeighborNeverBecomesNextHop`
    会红。
    """
    seeds = [sid for sid in seed_memory_ids if sid]
    if not seeds or max_hops < 1:
        return []

    scope = _edge_scope(principal)

    def _traverse(s: Session) -> list[dict]:
        authorized_seeds = []
        for sid in seeds:
            seed = s.get(MemoryItem, sid)
            if (
                seed is not None
                and seed.status == "active"
                and memory_is_visible(
                    principal,
                    user_id=seed.user_id,
                    tenant_id=seed.tenant_id,
                    lane=seed.lane,
                    allowed_lanes=allowed_lanes,
                )
            ):
                authorized_seeds.append(sid)
        visited = set(authorized_seeds)
        expanded: list[dict] = []
        queue = deque([(sid, 0) for sid in authorized_seeds])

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

                next_hop = curr_hop + 1

                # 读取邻居记忆项（session.get 是归属盲区，须补判定）
                neighbor_item = s.get(MemoryItem, neighbor_id)
                if not neighbor_item or neighbor_item.status != "active":
                    continue
                if not _owns(neighbor_item, principal):
                    logger.info(
                        "贯珠：邻居 %s 不归属当前主体，不展开（宁 miss 不脏写）", neighbor_id
                    )
                    continue
                if allowed_lanes is not None and neighbor_item.lane not in allowed_lanes:
                    continue
                visited.add(neighbor_id)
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
                fact_read_scope,
                fact_source_alive_clause,
                fact_validity_clause,
            )

            # 1. 从已访问的种子与邻居关联的 source_memory_id 反查对应事实
            source_ids = list(visited)
            fact_scope = fact_read_scope(principal, allowed_lanes)
            validity = fact_validity_clause(utcnow(), include_source=True)
            # X-01（P0-A）：fact_atomic 不随 memory 软删除级联，一跳反查必须 JOIN
            # 回来源判存活，否则已归档记忆的隐私原文以 content 回流图谱联想。
            f_stmt = (
                select(FactAtomic)
                .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
                .where(fact_source_alive_clause())
                .where(validity)
                .where(col(FactAtomic.source_memory_id).in_(source_ids))
                .where(FactAtomic.confidence >= min_edge_conf)
            )
            if fact_scope is not None:
                f_stmt = f_stmt.where(fact_scope)
            facts = list(s.exec(f_stmt).all())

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
                            select(FactAtomic)
                            .outerjoin(
                                MemoryItem,
                                col(FactAtomic.source_memory_id) == col(MemoryItem.id),
                            )
                            .where(fact_source_alive_clause())
                            .where(validity)
                            .where(col(FactAtomic.id).in_(co_fact_ids))
                            .where(FactAtomic.confidence >= min_edge_conf)
                        )
                        if fact_scope is not None:
                            f2_stmt = f2_stmt.where(fact_scope)
                        f2_facts = s.exec(f2_stmt.limit(max_expanded - len(facts))).all()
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
                        "hop": 1 if f.source_memory_id in visited else 2,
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

    完璧事实条目（lane == "fact"）不在本闸范围：它们的时态边界由更正链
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
        if isinstance(a, dict) and a.get("lane") != "fact" and a.get("memory_id")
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
        mid = a.get("memory_id") if isinstance(a, dict) and a.get("lane") != "fact" else None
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
) -> dict:
    """图增强混合检索：混合初筛 + 拓扑二度联想。

    归属（票 `.scratch/readside-gaps/17`）：`principal` 要传给**两处**——
    `hybrid_search` 与 `expand_graph_associations`。此前一处都不传：
    初筛结果本身就没收窄（票 15 修的 `vector_owner_filter` 到不了这里），
    种子集带着别人的记忆，图那一层再漏一次。
    """
    bound_lanes = read_lanes(principal)
    lanes = allowed_lanes
    if bound_lanes is not None:
        lanes = [lane for lane in bound_lanes if lanes is None or lane in lanes]
    # 1. 混合检索初筛
    primary_results = hybrid_search(
        query=query,
        top_k=top_k,
        domain=domain,
        lanes=lanes,
        session=session,
        principal=principal,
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
            allowed_lanes=lanes,
        )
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
        allowed_lanes=lanes,
        principal=principal,
    )

    # 4. 更正闸（v0.68 票 13 病灶 5）：graph_expand 的 primary_results 与 /search
    # 同形漏 superseded 行（探针 `.scratch/_t13_probe_graph_expand_supersede.py`
    # 实锤 primary ids 含被取代旧值；立案探针读错返回键误判未复现，本轮实测翻案）。
    # 种子取自授权范围过滤后、更正闸之前的集合；更正闸只管输出面。本函数无
    # 时效视图参数，无需 temporal 跳过分支；开关沿用 SHELL_HOOK_SUPERSEDED_GUARD
    # （闸本体自检，与 /search、MCP、shell_hook 同一开关）。
    from lantai.retrieval.supersede import _apply_supersede_guard

    primary_results = _apply_supersede_guard(primary_results, query)

    # 5. 更正闸·联想面（巡检 2026-11-07 22:00）：票 13 只给 primary_results 套了闸，
    # 可 `late_correction.apply_supersede_correction` 会写一条 new → old 的
    # `supersedes` 边——新值一进种子，旧值就沿这条边以 hop=1 回到
    # associated_memories，正文裸返、不带任何标记（旧值 status 仍是 active，
    # 邻居判定只看 status）。同一响应里 primary 刚丢掉的旧值又从联想面回来了。
    associated = _guard_associated_superseded(associated, primary_results, query, session)

    return {
        "query": query,
        "primary_results": primary_results,
        "associated_memories": associated,
    }
