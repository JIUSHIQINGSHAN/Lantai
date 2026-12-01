"""佐证（Zuozheng）证据链反查与可解释性溯源图谱引擎 (ADR-0068)。

出处：《宋刑统》「案情显明，须得佐证」；喻指辅助证据、相互勘验印证与决策依据解释。
职责：
1. 抽象多维证据节点（EvidenceNode）与证据拓扑链（ProofChain）；
2. 围绕目标记忆展开 MemoryEdge 因果推演边（causes / supports / refines 等）与关联 Evidence 实体；
3. 支持基于自然语言断言的佐证动态召回与置信度量化评定；
4. 全链路应用樊篱（wrap_as_data）防注入标记隔离；
5. 落实行级租户与属主安全隔离（宁 miss 不脏写）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import jieba
from sqlalchemy import and_, or_
from sqlmodel import Session, select

from lantai.core.acl import is_system_viewer, viewer_of
from lantai.core.auth import Principal
from lantai.llm.fence import wrap_as_data
from lantai.models.tables import Evidence, MemoryEdge, MemoryItem
from lantai.storage import db

_TRACE_RELATIONS = ("supports", "causes", "refines", "triggered_by", "leads_to")
_MAX_TRACE_DEPTH = 5
_MAX_TRACE_NODES = 256
_MAX_TRACE_EDGES = 512
_MAX_TRACE_PATHS = 128


@dataclass
class EvidenceNode:
    """佐证证据图谱节点。"""

    id: str
    content: str
    node_type: str  # memory | evidence | raw_document
    confidence: float = 1.0
    support_direction: str = "supports"  # supports | causes | refines | direct_evidence
    relation_reason: str = ""
    user_id: str | None = None
    tenant_id: str | None = None
    created_at: datetime | None = None
    depth: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, fenced: bool = True) -> dict[str, Any]:
        """序列化输出，支持樊篱安全包裹。"""
        fenced_c = (
            wrap_as_data(self.content, item_id=self.id, score=self.confidence)
            if fenced
            else self.content
        )
        return {
            "id": self.id,
            "content": self.content,
            "fenced_content": fenced_c,
            "node_type": self.node_type,
            "confidence": round(self.confidence, 4),
            "support_direction": self.support_direction,
            "relation_reason": self.relation_reason,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "depth": self.depth,
            "metadata": self.metadata,
        }


@dataclass
class ProofChain:
    """证据链与反查结论。"""

    target_memory_id: str | None
    target_content: str
    evidence_nodes: list[EvidenceNode] = field(default_factory=list)
    overall_confidence: float = 0.0
    confidence_basis: dict[str, Any] = field(default_factory=dict)
    fenced_target_content: str = ""
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    paths: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_memory_id": self.target_memory_id,
            "target_content": self.target_content,
            "fenced_target_content": self.fenced_target_content
            or wrap_as_data(self.target_content, item_id=self.target_memory_id),
            "confidence_score": round(self.overall_confidence, 4),
            "confidence_basis": self.confidence_basis,
            "total_nodes": len(self.evidence_nodes),
            "evidence_nodes": [node.to_dict(fenced=True) for node in self.evidence_nodes],
            "nodes": self.nodes,
            "edges": self.edges,
            "paths": self.paths,
            "truncated": self.truncated,
        }


class ZuozhengEngine:
    """佐证（Zuozheng）证据链反查与可解释性溯源图谱引擎。"""

    def __init__(self, session: Session | None = None, principal: Principal | None = None):
        self.session = session
        self.principal = principal

    def _check_access(
        self,
        *,
        owner_id: str | None,
        tenant_id: str | None,
        federation_id: str | None = None,
        shared_scope: str = "private",
        agent_id: str | None = None,
    ) -> bool:
        """行级安全隔离校验（宁 miss 不脏写）。"""
        if getattr(self.principal, "is_admin", False) or is_system_viewer(self.principal):
            return True
        current_tenant = getattr(self.principal, "tenant_id", None)
        current_user = getattr(self.principal, "user_id", None)
        current_federation = getattr(self.principal, "federation_id", None)
        if federation_id is not None and (
            not current_federation
            or federation_id != current_federation
            or not current_tenant
            or tenant_id != current_tenant
            or not current_user
            or owner_id != current_user
        ):
            return False

        # 票 57：无身份收敛 "default"（同 zhaji 口径），不再全放
        if self.principal is None:
            return owner_id in (None, "default")

        viewer = viewer_of(self.principal)
        current_agent = getattr(self.principal, "agent_id", None)
        if (
            current_agent
            and agent_id is not None
            and agent_id != current_agent
            and shared_scope != "swarm_shared"
        ):
            return False

        if tenant_id and current_tenant and tenant_id != current_tenant:
            return False

        if shared_scope == "swarm_shared":
            return not tenant_id or tenant_id == current_tenant

        return not (owner_id is not None and owner_id != viewer)

    def _access_condition(self, model, *, include_shared_scope: bool = False):
        """SQL 等价表达 `_check_access`，供资源限额前过滤行级权限。"""
        if getattr(self.principal, "is_admin", False) or is_system_viewer(self.principal):
            return None

        owner_condition = or_(model.user_id.is_(None), model.user_id == viewer_of(self.principal))
        tenant_id = getattr(self.principal, "tenant_id", None)
        tenant_condition = or_(
            model.tenant_id.is_(None), model.tenant_id == "", model.tenant_id == tenant_id
        )
        if tenant_id:
            owner_condition = and_(owner_condition, tenant_condition)

        if include_shared_scope and self.principal is not None:
            private_condition = and_(
                or_(model.shared_scope.is_(None), model.shared_scope != "swarm_shared"),
                owner_condition,
            )
            shared_condition = and_(model.shared_scope == "swarm_shared", tenant_condition)
            owner_condition = or_(private_condition, shared_condition)

        if hasattr(model, "federation_id"):
            federation_condition = model.federation_id.is_(None)
            federation_id = getattr(self.principal, "federation_id", None)
            user_id = getattr(self.principal, "user_id", None)
            if federation_id and tenant_id and user_id:
                federation_condition = or_(
                    federation_condition,
                    and_(
                        model.federation_id == federation_id,
                        model.tenant_id == tenant_id,
                        model.user_id == user_id,
                    ),
                )
            owner_condition = and_(owner_condition, federation_condition)
        agent_id = getattr(self.principal, "agent_id", None)
        if include_shared_scope and agent_id and hasattr(model, "agent_id"):
            owner_condition = and_(
                owner_condition,
                or_(
                    model.agent_id == agent_id,
                    model.agent_id.is_(None),
                    model.shared_scope == "swarm_shared",
                ),
            )
        return owner_condition

    def inspect_evidence(self, memory_id: str, max_depth: int = 2) -> dict[str, Any]:
        """针对指定 memory_id，反向追踪其证据支撑拓扑图谱。"""
        if not memory_id:
            return ProofChain(target_memory_id=None, target_content="").to_dict()

        max_depth = max(0, max_depth)
        if self.session is not None:
            return self._inspect_evidence(self.session, memory_id, max_depth)
        with db.get_session() as s:
            return self._inspect_evidence(s, memory_id, max_depth)

    def _visible_incoming_edges(
        self,
        s: Session,
        target_ids: list[str],
        *,
        remaining: int,
        excluded_ids: set[str] | None = None,
    ) -> tuple[list[tuple[MemoryEdge, MemoryItem]], bool]:
        """在 SQL 行级过滤后读取入边，避免隐藏行挤占限额。"""
        if not target_ids:
            return [], False
        excluded = excluded_ids or set()
        stmt = (
            select(MemoryEdge, MemoryItem)
            .join(MemoryItem, MemoryEdge.source_memory_id == MemoryItem.id)
            .where(
                MemoryEdge.target_memory_id.in_(target_ids),
                MemoryEdge.relation.in_(_TRACE_RELATIONS),
                MemoryItem.status == "active",
                MemoryItem.lifecycle_status.in_(("active", "weakened")),
            )
        )
        edge_access = self._access_condition(MemoryEdge)
        source_access = self._access_condition(MemoryItem, include_shared_scope=True)
        if edge_access is not None:
            stmt = stmt.where(edge_access)
        if source_access is not None:
            stmt = stmt.where(source_access)
        if excluded:
            stmt = stmt.where(MemoryEdge.id.not_in(excluded))

        edge_rows = s.exec(stmt.order_by(MemoryEdge.id).limit(max(0, remaining) + 1)).all()
        truncated = len(edge_rows) > max(0, remaining)
        return edge_rows[: max(0, remaining)], truncated

    def _visible_evidence(
        self,
        s: Session,
        memory_ids: list[str],
        *,
        remaining: int,
    ) -> tuple[list[Evidence], bool]:
        """在 SQL 行级过滤后读取直接证据，避免隐藏行挤占节点限额。"""
        if not memory_ids:
            return [], False
        stmt = (
            select(Evidence)
            .where(Evidence.source_memory_id.in_(memory_ids), Evidence.status == "active")
            .order_by(Evidence.id)
        )
        access = self._access_condition(Evidence)
        if access is not None:
            stmt = stmt.where(access)
        rows = s.exec(stmt.limit(max(0, remaining) + 1)).all()
        truncated = len(rows) > max(0, remaining)
        return rows[: max(0, remaining)], truncated

    def _collect_reverse_graph(
        self,
        s: Session,
        root_memories: dict[str, MemoryItem],
        *,
        max_depth: int,
    ) -> tuple[dict[str, MemoryItem], dict[str, int], dict[str, dict[str, Any]], bool]:
        """从一个或多个断言/目标记忆出发，收集有界、ACL 过滤后的前置图。"""
        memories = dict(root_memories)
        depths = dict.fromkeys(root_memories, 0)
        edges_by_id: dict[str, dict[str, Any]] = {}
        frontier = list(root_memories)
        truncated = False

        for _ in range(max(0, min(max_depth, _MAX_TRACE_DEPTH))):
            if not frontier:
                break
            edge_rows, edge_truncated = self._visible_incoming_edges(
                s,
                frontier,
                remaining=max(0, _MAX_TRACE_EDGES - len(edges_by_id)),
                excluded_ids=set(edges_by_id),
            )
            truncated = truncated or edge_truncated
            next_frontier = []
            for edge, source in edge_rows:
                if source.id not in depths and len(memories) >= _MAX_TRACE_NODES:
                    truncated = True
                    continue
                edge_depth = depths[edge.target_memory_id] + 1
                edges_by_id[edge.id] = {
                    "id": edge.id,
                    "source_memory_id": edge.source_memory_id,
                    "target_memory_id": edge.target_memory_id,
                    "relation": edge.relation,
                    "confidence": round(edge.confidence, 4),
                    "reason": edge.reason,
                    "depth": edge_depth,
                }
                if source.id in depths:
                    continue
                memories[source.id] = source
                depths[source.id] = edge_depth
                next_frontier.append(source.id)
            frontier = next_frontier

        # Mark only an accessible, active next edge as truncated at the depth boundary.
        if frontier:
            _, boundary_truncated = self._visible_incoming_edges(
                s,
                frontier,
                # Any accessible edge beyond the requested depth means the
                # returned graph is partial, regardless of remaining capacity.
                remaining=0,
                excluded_ids=set(edges_by_id),
            )
            truncated = truncated or boundary_truncated
        return memories, depths, edges_by_id, truncated

    @staticmethod
    def _collect_proof_paths(
        root_ids: list[str],
        incoming_edges: dict[str, list[dict[str, Any]]],
        evidence_by_memory: dict[str, list[str]],
        *,
        max_depth: int = _MAX_TRACE_DEPTH,
    ) -> tuple[dict[str, list[dict[str, Any]]], bool]:
        """为图中根记忆生成有界、环安全的来源到目标路径。"""
        paths_by_root: dict[str, list[dict[str, Any]]] = {root_id: [] for root_id in root_ids}
        path_count = 0
        truncated = False

        def add_path(
            root_id: str,
            reverse_nodes: list[str],
            reverse_edges: list[str],
            evidence_id: str | None,
        ) -> None:
            nonlocal path_count, truncated
            if path_count >= _MAX_TRACE_PATHS:
                truncated = True
                return
            paths_by_root[root_id].append(
                {
                    "memory_ids": list(reversed(reverse_nodes)),
                    "edge_ids": list(reversed(reverse_edges)),
                    "evidence_id": evidence_id,
                    "depth": len(reverse_edges),
                }
            )
            path_count += 1

        def walk(
            root_id: str,
            current_id: str,
            reverse_nodes: list[str],
            reverse_edges: list[str],
            active_ids: set[str],
        ) -> None:
            nonlocal truncated
            if path_count >= _MAX_TRACE_PATHS:
                truncated = True
                return
            for evidence_id in evidence_by_memory.get(current_id, []):
                add_path(root_id, reverse_nodes, reverse_edges, evidence_id)

            predecessors = incoming_edges.get(current_id, [])
            if len(reverse_edges) >= max(0, min(max_depth, _MAX_TRACE_DEPTH)):
                if any(edge["source_memory_id"] not in active_ids for edge in predecessors):
                    truncated = True
                if not evidence_by_memory.get(current_id):
                    add_path(root_id, reverse_nodes, reverse_edges, None)
                return
            expanded = False
            for edge in predecessors:
                source_id = edge["source_memory_id"]
                if source_id in active_ids:
                    continue
                expanded = True
                walk(
                    root_id,
                    source_id,
                    [*reverse_nodes, source_id],
                    [*reverse_edges, edge["id"]],
                    active_ids | {source_id},
                )
            if not expanded and not evidence_by_memory.get(current_id):
                add_path(root_id, reverse_nodes, reverse_edges, None)

        for root_id in root_ids:
            walk(root_id, root_id, [root_id], [], {root_id})
        return paths_by_root, truncated

    def _inspect_evidence(self, s: Session, memory_id: str, max_depth: int) -> dict[str, Any]:
        target = s.get(MemoryItem, memory_id)
        # 票 62：认识论态过滤——supersede 只写 lifecycle_status=superseded
        # （status 仍 active），只看 status 时被取代旧主张仍可作佐证目标。
        if (
            not target
            or target.status != "active"
            or (target.lifecycle_status or "")
            not in (
                "active",
                "weakened",
            )
        ):
            return ProofChain(target_memory_id=None, target_content="").to_dict()

        if not self._check_access(
            owner_id=target.user_id,
            tenant_id=target.tenant_id,
            federation_id=getattr(target, "federation_id", None),
            shared_scope=getattr(target, "shared_scope", "private"),
            agent_id=target.agent_id,
        ):
            return ProofChain(target_memory_id=None, target_content="").to_dict()

        memories, depths, edges_by_id, truncated = self._collect_reverse_graph(
            s,
            {memory_id: target},
            max_depth=max_depth,
        )

        evidence_nodes: list[EvidenceNode] = []
        graph_nodes = [
            {"id": item_id, "node_type": "memory", "depth": depths[item_id]} for item_id in memories
        ]
        remaining_node_slots = max(0, _MAX_TRACE_NODES - len(graph_nodes))
        evs, evidence_truncated = self._visible_evidence(
            s,
            list(memories),
            remaining=remaining_node_slots,
        )
        truncated = truncated or evidence_truncated
        for ev in evs:
            source_id = ev.source_memory_id
            evidence_nodes.append(
                EvidenceNode(
                    id=ev.id,
                    content=ev.content,
                    node_type="evidence",
                    confidence=ev.reliability,
                    support_direction="direct_evidence",
                    relation_reason=f"直接证据（类型: {ev.evidence_type}）",
                    user_id=ev.user_id,
                    tenant_id=ev.tenant_id,
                    created_at=ev.created_at,
                    depth=depths[source_id],
                    metadata={
                        "evidence_type": ev.evidence_type,
                        "source_memory_id": source_id,
                        "reliability": ev.reliability,
                        "independence": ev.independence,
                    },
                )
            )
            graph_nodes.append(
                {
                    "id": ev.id,
                    "node_type": "evidence",
                    "depth": depths[source_id],
                    "attached_to": source_id,
                }
            )

        memory_evidence_nodes: dict[str, EvidenceNode] = {}
        for edge in edges_by_id.values():
            source = memories[edge["source_memory_id"]]
            if source.id == memory_id:
                continue
            direction = edge["relation"]
            node = memory_evidence_nodes.get(source.id)
            edge_confidence = min(
                edge["confidence"],
                source.confidence if source.confidence is not None else 0.8,
            )
            if node is None:
                node = EvidenceNode(
                    id=source.id,
                    content=source.content,
                    node_type="memory",
                    confidence=edge_confidence,
                    support_direction=direction,
                    relation_reason=edge["reason"] or f"关联关系: {direction}",
                    user_id=source.user_id,
                    tenant_id=source.tenant_id,
                    created_at=source.created_at,
                    depth=depths[source.id],
                    metadata={
                        "edge_ids": [edge["id"]],
                        "relations": [direction],
                    },
                )
                memory_evidence_nodes[source.id] = node
                evidence_nodes.append(node)
            else:
                node.confidence = max(node.confidence, edge_confidence)
                node.metadata["edge_ids"].append(edge["id"])
                if direction not in node.metadata["relations"]:
                    node.metadata["relations"].append(direction)

        incoming_edges: dict[str, list[dict[str, Any]]] = {}
        for edge in edges_by_id.values():
            incoming_edges.setdefault(edge["target_memory_id"], []).append(edge)
        evidence_by_memory: dict[str, list[str]] = {}
        for node in evidence_nodes:
            if node.node_type == "evidence":
                source_id = node.metadata["source_memory_id"]
                evidence_by_memory.setdefault(source_id, []).append(node.id)

        paths_by_root, paths_truncated = self._collect_proof_paths(
            [memory_id],
            incoming_edges,
            evidence_by_memory,
            max_depth=max_depth,
        )
        paths = paths_by_root.get(memory_id, [])
        truncated = truncated or paths_truncated

        # 计算综合置信度
        scores = [n.confidence for n in evidence_nodes]
        base_confidence = target.confidence if target.confidence is not None else 0.8
        if scores:
            overall_confidence = max(base_confidence, sum(scores) / len(scores))
        else:
            overall_confidence = base_confidence

        chain = ProofChain(
            target_memory_id=target.id,
            target_content=target.content,
            fenced_target_content=wrap_as_data(target.content, item_id=target.id),
            evidence_nodes=evidence_nodes,
            overall_confidence=overall_confidence,
            confidence_basis={
                "target_memory_confidence": base_confidence,
                "supporting_nodes_mean": round(sum(scores) / len(scores), 4) if scores else None,
                "aggregation": "max(target_memory_confidence, supporting_nodes_mean)",
            },
            nodes=graph_nodes,
            edges=list(edges_by_id.values()),
            paths=paths,
            truncated=truncated,
        )
        return chain.to_dict()

    def verify_claim(self, claim: str, limit: int = 5) -> dict[str, Any]:
        """根据自然语言断言，检索匹配支撑的佐证节点并计算置信度。"""
        limit = max(1, min(limit, 20))
        if not claim:
            return {
                "claim": "",
                "supporting_nodes": [],
                "corroborating_nodes": [],
                "corroborating_edges": [],
                "evidence_nodes": [],
                "corroboration": [],
                "verification_basis": {
                    "method": "keyword_overlap",
                    "matched_memory_count": 0,
                    "corroborating_edge_count": 0,
                    "evidence_count": 0,
                    "independent_evidence_count": 0,
                    "independently_supported_count": 0,
                },
                "truncated": False,
                "verified": False,
                "overall_confidence": 0.0,
            }

        if self.session is not None:
            return self._verify_claim(self.session, claim, limit)
        with db.get_session() as s:
            return self._verify_claim(s, claim, limit)

    def _verify_claim(self, s: Session, claim: str, limit: int) -> dict[str, Any]:
        # 中文分词与实词提取
        cut_words = [w.strip().lower() for w in jieba.cut(claim) if len(w.strip()) > 1]
        tokens = set(cut_words) if cut_words else set(re.findall(r"[\w一-龥]+", claim.lower()))
        meaningful_tokens = sorted({t for t in tokens if len(t) > 1} or tokens)

        stmt = select(MemoryItem).where(
            MemoryItem.status == "active",
            # 票 62：断言佐证只认认识论生效行（同 inspect 口径）
            MemoryItem.lifecycle_status.in_(("active", "weakened")),
        )
        access = self._access_condition(MemoryItem, include_shared_scope=True)
        if access is not None:
            stmt = stmt.where(access)
        all_memories = s.exec(stmt).all()

        scored_nodes: list[tuple[float, EvidenceNode]] = []
        for mem in all_memories:
            if not self._check_access(
                owner_id=mem.user_id,
                tenant_id=mem.tenant_id,
                federation_id=getattr(mem, "federation_id", None),
                shared_scope=getattr(mem, "shared_scope", "private"),
                agent_id=mem.agent_id,
            ):
                continue

            content_text = (mem.content or "").lower()
            hit_count = sum(1 for token in meaningful_tokens if token in content_text)
            match_ratio = hit_count / max(len(meaningful_tokens), 1)
            # 至少需命中 50% 关键词（或至少命中 2 个核心词），避免泛化单实词噪声召回
            if hit_count == 0 or (
                len(meaningful_tokens) >= 2 and hit_count < 2 and match_ratio < 0.5
            ):
                continue

            mem_conf = mem.confidence if mem.confidence is not None else 0.8
            final_score = match_ratio * 0.6 + mem_conf * 0.4

            node = EvidenceNode(
                id=mem.id,
                content=mem.content,
                node_type="memory",
                confidence=final_score,
                support_direction="supports",
                relation_reason=f"断言关键词命中 ({hit_count}/{len(meaningful_tokens)})",
                user_id=mem.user_id,
                tenant_id=mem.tenant_id,
                created_at=mem.created_at,
                metadata={
                    "matched_tokens": [
                        token for token in meaningful_tokens if token in content_text
                    ],
                    "match_ratio": round(match_ratio, 4),
                },
            )
            scored_nodes.append((final_score, node))

        scored_nodes.sort(key=lambda x: (-x[0], x[1].id))
        top_nodes = [node for _, node in scored_nodes[:limit]]

        candidate_ids = [node.id for node in top_nodes]
        candidate_memories = {
            memory_id: memory
            for memory_id in candidate_ids
            if (memory := s.get(MemoryItem, memory_id)) is not None
        }
        memories, depths, edges_by_id, truncated = self._collect_reverse_graph(
            s,
            candidate_memories,
            max_depth=_MAX_TRACE_DEPTH,
        )
        evidence_rows, evidence_truncated = self._visible_evidence(
            s,
            list(memories),
            remaining=max(0, _MAX_TRACE_NODES - len(memories)),
        )
        corroborating_evidence = [
            EvidenceNode(
                id=evidence.id,
                content=evidence.content,
                node_type="evidence",
                confidence=evidence.reliability,
                support_direction="direct_evidence",
                relation_reason=f"直接证据（类型: {evidence.evidence_type}）",
                user_id=evidence.user_id,
                tenant_id=evidence.tenant_id,
                created_at=evidence.created_at,
                depth=depths[evidence.source_memory_id],
                metadata={
                    "evidence_type": evidence.evidence_type,
                    "source_memory_id": evidence.source_memory_id,
                    "reliability": evidence.reliability,
                    "independence": evidence.independence,
                },
            )
            for evidence in evidence_rows
        ]
        evidence_by_memory: dict[str, list[str]] = {}
        evidence_by_id = {item.id: item for item in corroborating_evidence}
        for item in corroborating_evidence:
            evidence_by_memory.setdefault(item.metadata["source_memory_id"], []).append(item.id)

        incoming_edges: dict[str, list[dict[str, Any]]] = {}
        for edge in edges_by_id.values():
            incoming_edges.setdefault(edge["target_memory_id"], []).append(edge)
        paths_by_root, paths_truncated = self._collect_proof_paths(
            candidate_ids,
            incoming_edges,
            evidence_by_memory,
        )
        corroborating_edges_list = list(edges_by_id.values())
        candidate_id_set = set(candidate_ids)
        corroborating_memories = {
            memory_id: memory
            for memory_id, memory in memories.items()
            if memory_id not in candidate_id_set
        }

        chains: dict[str, dict[str, Any]] = {}
        for root_id in candidate_ids:
            reachable_memory_ids = [root_id]
            reachable_edge_ids = []
            seen_memory_ids = {root_id}
            pending = [root_id]
            while pending:
                current_id = pending.pop(0)
                for edge in incoming_edges.get(current_id, []):
                    if edge["id"] not in reachable_edge_ids:
                        reachable_edge_ids.append(edge["id"])
                    source_id = edge["source_memory_id"]
                    if source_id not in seen_memory_ids:
                        seen_memory_ids.add(source_id)
                        reachable_memory_ids.append(source_id)
                        pending.append(source_id)
            evidence_ids = [
                evidence_id
                for memory_id in reachable_memory_ids
                for evidence_id in evidence_by_memory.get(memory_id, [])
            ]
            chains[root_id] = {
                "memory_ids": reachable_memory_ids,
                "edge_ids": reachable_edge_ids,
                "evidence_ids": evidence_ids,
                "paths": paths_by_root.get(root_id, []),
                "truncated": truncated or evidence_truncated or paths_truncated,
            }
        truncated = truncated or evidence_truncated or paths_truncated

        corroboration = []
        for node in top_nodes:
            chain = chains.get(
                node.id,
                {
                    "memory_ids": [node.id],
                    "edge_ids": [],
                    "evidence_ids": [],
                    "paths": [],
                    "truncated": truncated,
                },
            )
            evidence_nodes = [
                evidence_by_id[evidence_id]
                for evidence_id in chain["evidence_ids"]
                if evidence_id in evidence_by_id
            ]
            independent_evidence_ids = [
                item.id for item in evidence_nodes if item.metadata["independence"] > 0
            ]
            evidence_quality = [
                item.metadata["reliability"] * item.metadata["independence"]
                for item in evidence_nodes
            ]
            corroboration.append(
                {
                    "memory_id": node.id,
                    "matched_tokens": node.metadata["matched_tokens"],
                    "linked_support": bool(chain["edge_ids"] or chain["evidence_ids"]),
                    "independent_evidence_ids": independent_evidence_ids,
                    "independence_score": round(sum(evidence_quality) / len(evidence_quality), 4)
                    if evidence_quality
                    else 0.0,
                    "independently_supported": bool(independent_evidence_ids),
                    "proof_chain": chain,
                }
            )

        corroborating_nodes = []
        edges_by_source: dict[str, list[dict[str, Any]]] = {}
        for edge in corroborating_edges_list:
            edges_by_source.setdefault(edge["source_memory_id"], []).append(edge)
        for memory_id, memory in corroborating_memories.items():
            edges = edges_by_source.get(memory_id, [])
            if not edges:
                continue
            best_edge = max(edges, key=lambda edge: edge["confidence"])
            corroborating_nodes.append(
                EvidenceNode(
                    id=memory.id,
                    content=memory.content,
                    node_type="memory",
                    confidence=min(
                        best_edge["confidence"],
                        memory.confidence if memory.confidence is not None else 0.8,
                    ),
                    support_direction=best_edge["relation"],
                    relation_reason=best_edge["reason"] or f"关联关系: {best_edge['relation']}",
                    user_id=memory.user_id,
                    tenant_id=memory.tenant_id,
                    created_at=memory.created_at,
                    depth=best_edge["depth"],
                )
            )

        verified = False
        overall_conf = 0.0
        if top_nodes:
            overall_conf = sum(n.confidence for n in top_nodes) / len(top_nodes)
            verified = overall_conf >= 0.5

        return {
            "claim": claim,
            "supporting_nodes": [n.to_dict(fenced=True) for n in top_nodes],
            "corroborating_nodes": [n.to_dict(fenced=True) for n in corroborating_nodes],
            "corroborating_edges": corroborating_edges_list,
            "evidence_nodes": [n.to_dict(fenced=True) for n in corroborating_evidence],
            "corroboration": corroboration,
            "verification_basis": {
                "method": "keyword_overlap",
                "node_score_formula": "match_ratio * 0.6 + memory_confidence * 0.4",
                "verification_threshold": 0.5,
                "overall_confidence_method": "mean_of_returned_supporting_nodes",
                "matched_memory_count": len(top_nodes),
                "corroborating_edge_count": len(corroborating_edges_list),
                "evidence_count": len(corroborating_evidence),
                "independent_evidence_count": sum(
                    node.metadata["independence"] > 0 for node in corroborating_evidence
                ),
                "independently_supported_count": sum(
                    item["independently_supported"] for item in corroboration
                ),
            },
            "truncated": truncated,
            "verified": verified,
            "overall_confidence": round(overall_conf, 4),
        }
