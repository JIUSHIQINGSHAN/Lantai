"""探颐（ADR-0037）：认知层主动求证探针引擎 (TanyiProbingEngine)

当检索召回命中未决冲突（ConflictEvent）或低置信度模糊事实（0.3 <= confidence <= 0.6）时，
自动生成具备上下文感知、归属安全隔离的主动求证插桩（ProbeInsertion），注入到 Agent Prompt，
促使 Agent 在回复中温和求证，贯彻「宁 miss 不脏写」与主动消歧闭环。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import jieba
from sqlmodel import Session, select
from ulid import ULID

from lantai.core.acl import ensure_can_delete
from lantai.core.logger import loggable, logger
from lantai.core.settings import settings
from lantai.core.time import utcnow
from lantai.models.tables import ConflictEvent, MemoryCheckpoint, MemoryItem
from lantai.security.injection_guard import (
    assert_no_prompt_injection,
    is_blocked_by_injection_guard,
)
from lantai.services.record_ops_service import sync_vector_upsert
from lantai.storage.cas import atomic_update
from lantai.storage.fts import sync_fts


class ResolutionIntent(StrEnum):
    AFFIRMATIVE = "affirmative"
    NEGATIVE = "negative"
    CORRECTION = "correction"
    AMBIGUOUS = "ambiguous"


_REPLY_SPLIT = re.compile(r"[。，,！!；;：:～~、（）()「」『』“”‘’\"'—…\r\n]+")
_REPLY_EDGES = " \t\r\n。。，,！!；;：:～~、（）()「」『』“”‘’\"'—…"
_UNCERTAIN_REPLY = re.compile(
    r"[？?]|是不是|对不对|有没有|要不要|能不能|是否|难道|为什么|"
    r"如果|假如|要是|倘若|也许|可能|大概|不确定|不清楚|不知道|未确认|"
    r"说不好|还没(?:决定|想好|定)|先别|但|不过|是吧|"
    r"不是不|没有不|并非不|不能不|未必|(?:吗|么|呢)(?:$|[\s。，,！!；;])",
    re.IGNORECASE,
)
_ADOPT_REPLY = re.compile(
    r"^(?:是(?:的)?|对(?:的)?|没错|确实|好的|更改了|已变更|变了|"
    r"成了|改了|改好了|确认(?:变更了)?|确有此事|属实|准确|正确|是对的|"
    r"(?:改成|换成|就用|采用)后者|yes|yep|yeah|correct|right|true)"
    r"[的啊呀吧呢了]*(?:没错)?$",
    re.IGNORECASE,
)
_REJECT_REPLY = re.compile(
    r"^(?:(?:都)?不是|不对|并非|没有(?:这回事|变)|没有[啊呀吧呢了]*$|写错|搞错|弄错|"
    r"(?:请)?(?:别|勿)(?:改|记|录|用|采|把)|不可(?:采信|信|当真|算|作为)|"
    r"禁止(?:改|将|把|记|录|采|用|当|作)|未变|没变|"
    r"还是(?:原来|用旧)|依然(?:是|没变|未变)|(?:保持|保留)(?:原样|前者|原来|旧)|不属实|不准确|假的|"
    r"no\b|nope\b|false\b|wrong\b)",
    re.IGNORECASE,
)
_CORRECT_REPLY = re.compile(
    r"^(?:其实(?:是)?|实际上(?:是)?|而是|转到了|换成了|选用了|搬到了|"
    r"(?:改成|改为|换用|改用|换成))\s*(.+)$",
    re.DOTALL,
)


def parse_user_resolution_intent(reply: str) -> tuple[ResolutionIntent, str]:
    """严谨解析用户对探颐求证探针的自然语言答复。

    返回: (ResolutionIntent, 修正事实内容)
    """
    if not isinstance(reply, str) or not reply.strip():
        return ResolutionIntent.AMBIGUOUS, ""
    if len(reply) > 2000:
        raise ValueError("user_reply must not exceed 2000 characters")
    # 只对判定文本合并汉字间空格；提取的事实保留原始英文与小数点。
    normalized = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", reply)
    if _UNCERTAIN_REPLY.search(normalized):
        return ResolutionIntent.AMBIGUOUS, ""
    clauses = [c.strip() for c in _REPLY_SPLIT.split(normalized) if c.strip()]
    while clauses and clauses[0] in {"嗯", "恩", "哦"}:
        clauses.pop(0)
    if not clauses or clauses[0] == "对了":
        return ResolutionIntent.AMBIGUOUS, ""
    first = clauses[0]
    # 沿用 CJK 契约：「没有问题」「还是改成…」单独出现仍待审，不扩大写入授权。
    # 明确的第三值可修订被否定的新说法，但不能从离题段落中捡一个“其实”。
    direct = _ADOPT_REPLY.match(first) or _REJECT_REPLY.match(first) or _CORRECT_REPLY.match(first)
    if not direct:
        return ResolutionIntent.AMBIGUOUS, ""
    # 分句只定位修订词；事实值从原文切片，不能截断网址、时间或逗号后的事实。
    clause_starts = [0, *(match.end() for match in _REPLY_SPLIT.finditer(reply))]
    for start in clause_starts:
        clause = reply[start:].lstrip(_REPLY_EDGES)
        if _ADOPT_REPLY.match(first) and not clause.startswith(("其实", "实际上", "而是")):
            continue
        match = _CORRECT_REPLY.match(clause)
        if match:
            correction = match[1].strip(_REPLY_EDGES)
            if correction not in {"后者", "后者吧", "前者"} and len(correction) >= 2:
                return ResolutionIntent.CORRECTION, correction
    affirmative = any(_ADOPT_REPLY.match(c) for c in clauses)
    negative = any(_REJECT_REPLY.match(c) for c in clauses)
    if affirmative and negative:
        return ResolutionIntent.AMBIGUOUS, ""
    if _REJECT_REPLY.match(first):
        return ResolutionIntent.NEGATIVE, ""
    if _ADOPT_REPLY.match(first):
        return ResolutionIntent.AFFIRMATIVE, ""
    return ResolutionIntent.AMBIGUOUS, ""


def execute_tanyi_resolution(
    conflict_id: str,
    user_reply: str,
    session: Session,
    principal=None,
) -> dict[str, Any]:
    """执行次轮裁决，并在持久化失败时清理事务以便会话继续使用。"""
    try:
        return _execute_tanyi_resolution(conflict_id, user_reply, session, principal)
    except Exception:
        session.rollback()
        raise


def _execute_tanyi_resolution(
    conflict_id: str, user_reply: str, session: Session, principal=None
) -> dict[str, Any]:
    """执行探颐主动求证自动闭环消解。

    肯定：确认新主张并更新正文与 Checkpoint 快照；
    否定：废弃冲突保留原主张；
    修正：按用户提供的新事实写入正文；
    暧昧：deferred 保持原样（宁 miss 不脏写）。
    """
    conf = session.get(ConflictEvent, conflict_id)
    if not conf:
        return {"status": "error", "message": f"ConflictEvent {conflict_id} 不存在"}

    if conf.status != "open":
        return {"status": "already_resolved", "conflict_status": conf.status}

    item = session.get(MemoryItem, conf.memory_id)
    if not item:
        return {"status": "error", "message": f"MemoryItem {conf.memory_id} 不存在"}

    # 严格行级写权限检查（403 阻断）
    if principal is not None:
        ensure_can_delete(
            principal,
            resource_user_id=item.user_id,
            resource_tenant_id=item.tenant_id,
            lane=item.lane,
        )

    intent, correction = parse_user_resolution_intent(user_reply)
    from lantai.services.conflict_service import record_probe_deferral, resolve_conflict_event

    if intent == ResolutionIntent.NEGATIVE:
        try:
            resolve_conflict_event(
                conflict_id,
                "dismissed",
                "tanyi_proactive_user_rejected",
                principal=principal,
                session=session,
            )
        except ValueError:
            session.rollback()
            return {
                "status": "conflict",
                "action": "concurrent_adjudication",
                "conflict_id": conflict_id,
            }
        session.commit()
        logger.info("探颐：用户否定探针，已废弃冲突 %s", conflict_id)
        return {
            "status": "resolved",
            "action": "dismissed",
            "intent": intent,
            "conflict_id": conflict_id,
            "memory_id": item.id,
        }

    if intent in (ResolutionIntent.AFFIRMATIVE, ResolutionIntent.CORRECTION):
        applied_content = (
            correction if intent == ResolutionIntent.CORRECTION else (conf.incoming_ref or "")
        )
        if not applied_content.strip():
            return record_probe_deferral(session, conf)
        # 獬豸（巡检 2026-11-06）：肯定写 incoming_ref、修正写用户答复里的新说法，
        # 两者都会成为正文并注入后续上下文——与终端编辑同闸，命中整条拒、不落库
        try:
            assert_no_prompt_injection(applied_content)
        except ValueError as e:
            logger.warning("探颐：冲突 %s 的待写正文未过獬豸闸，拒绝写入", conflict_id)
            return {
                "status": "rejected",
                "action": "guard_rejected",
                "intent": intent,
                "conflict_id": conflict_id,
                "memory_id": item.id,
                "message": str(e),
            }

        # 票 78：版本前置 CAS——「扫描期快照 → 整组写回」在并发 correct_memory
        # 交错下会把用户显式纠正的正文用旧语义正文覆盖、version 重号（票 23 S8
        # 同级）。条件 UPDATE 认领下一版本号（写阶段第一条 DML 对最新已提交
        # 状态求值），rowcount=0 即并发败方：冲突保留 open 交人工重探，如实
        # 返回 conflict 形状（宁 miss 不脏写）。
        before_snapshot = item.model_dump(mode="json")
        scan_version = item.version or 1
        claimed = atomic_update(
            session,
            MemoryItem,
            item.id,
            {
                "content": applied_content,
                "version": scan_version + 1,
                "decay_score": 1.0,
                "updated_at": utcnow(),
            },
            MemoryItem.version == scan_version,
            MemoryItem.status == "active",
        )
        if not claimed:
            session.rollback()
            logger.info(
                "探颐：冲突 %s 的目标记忆已被并发修改（版本 %s→已推进），消解让路交人工重探",
                conflict_id,
                scan_version,
            )
            return {
                "status": "conflict",
                "action": "concurrent_modification",
                "intent": intent,
                "conflict_id": conflict_id,
                "memory_id": item.id,
                "message": "memory changed concurrently; conflict kept open for re-probe",
            }

        # CAS 胜方：ORM 对象与库端对齐（checkpoint/冲突翻转都要用新值）
        session.refresh(item)
        cp = MemoryCheckpoint(
            id=f"cp_{ULID()}",
            memory_id=item.id,
            version=item.version,
            before=before_snapshot,
            after=item.model_dump(mode="json"),
            trigger="proactive_probe_resolved",
            created_at=utcnow(),
        )
        session.add(cp)

        try:
            resolve_conflict_event(
                conflict_id,
                "resolved",
                "tanyi_proactive_user_confirmed",
                principal=principal,
                session=session,
            )
        except ValueError:
            session.rollback()
            return {
                "status": "conflict",
                "action": "concurrent_adjudication",
                "conflict_id": conflict_id,
            }

        sync_fts(session, item.id, item.content)
        session.commit()

        vector_synced = sync_vector_upsert(item.id, item)
        logger.info(
            "探颐：用户意图 %s 已闭环消解冲突 %s，更新记忆 %s",
            intent,
            conflict_id,
            item.id,
        )
        return {
            "status": "resolved",
            "action": "applied_correction" if intent == ResolutionIntent.CORRECTION else "applied",
            "intent": intent,
            "conflict_id": conflict_id,
            "memory_id": item.id,
            "vector_synced": vector_synced,
        }

    # 模糊暧昧，不脏写
    logger.info("探颐：用户答复表态模糊暧昧，保持冲突待审状态")
    return {**record_probe_deferral(session, conf), "intent": intent, "memory_id": item.id}


@dataclass
class TanyiProbeItem:
    """探颐存储驱动主动扫描的探针候选（Ticket 01）。"""

    memory_id: str
    content: str
    tenant_id: str | None
    confidence: float
    conflict_id: str | None = None
    incoming_ref: str | None = None
    lane: str | None = None


class TanyiEngine:
    """探颐存储驱动主动探针引擎：扫描租户内未决冲突与低置信度模糊事实。

    与召回驱动的 TanyiProbingEngine（ADR-0037 插桩）互补：
    TanyiEngine 直接面向存储层主动巡检，无需等待检索命中。
    """

    def __init__(
        self,
        storage: Session,
        fuzzy_threshold: float = 0.6,
        llm_client: Any | None = None,
    ):
        self.storage = storage
        self.fuzzy_threshold = fuzzy_threshold
        self.llm_client = llm_client

    def probe_ambiguities(
        self,
        tenant_id: str | None,
        query: str | None = None,
        limit: int = 10,
        user_id: str | None = None,
        *,
        memory_filter: Callable[[MemoryItem], bool] | None = None,
    ) -> list[TanyiProbeItem]:
        """主动扫描未决冲突与低置信度事实，输出探针候选列表。

        归属过滤（v0.38 Ticket 02）：
        - tenant_id=None 表示不限租户（admin 全权 / 无租户部署）；
        - user_id 提供时追加属主二级过滤（同租户跨属主零泄漏）；
        - 二者皆 None 时不过滤（MCP/脚本内部调用既有口径）。

        严格租户隔离：仅扫描 status == active 的记忆。
        可选 memory_filter 在计入 limit 前应用调用方的额外可见策略。
        """
        probes: list[TanyiProbeItem] = []
        seen_mem_ids: set[str] = set()

        clean_q = (query or "").strip()
        item_scope = [MemoryItem.status == "active"]
        if tenant_id is not None:
            item_scope.append(MemoryItem.tenant_id == tenant_id)
        if user_id is not None:
            item_scope.append(MemoryItem.user_id == user_id)

        # 1. 未决冲突优先：open 状态 ConflictEvent 挂载的归属范围内记忆
        conflict_rows = self.storage.exec(
            select(ConflictEvent, MemoryItem)
            .join(
                MemoryItem,
                ConflictEvent.memory_id == MemoryItem.id,  # type: ignore[arg-type]
            )
            .where(ConflictEvent.status == "open", *item_scope)
        ).all()
        for conf, item in conflict_rows:
            if memory_filter is not None and not memory_filter(item):
                continue
            # 獬豸：incoming_ref 会被 generate_clarification_prompts 渲染进追问
            if is_blocked_by_injection_guard(conf.incoming_ref):
                continue
            if clean_q and not self._matches_query(clean_q, item.content, conf.incoming_ref):
                continue
            probes.append(
                TanyiProbeItem(
                    memory_id=item.id,
                    content=item.content,
                    tenant_id=item.tenant_id,
                    confidence=float(item.confidence or 0.0),
                    conflict_id=conf.id,
                    incoming_ref=conf.incoming_ref or "",
                    lane=item.lane,
                )
            )
            seen_mem_ids.add(item.id)
            if len(probes) >= limit:
                return probes

        # 2. 低置信度模糊事实：active 且 confidence < 阈值（未挂未决冲突）
        fuzzy_rows = self.storage.exec(
            select(MemoryItem)
            .where(*item_scope, MemoryItem.confidence < self.fuzzy_threshold)
            .order_by(MemoryItem.confidence)  # 最模糊优先
        ).all()
        for item in fuzzy_rows:
            if item.id in seen_mem_ids:
                continue
            if memory_filter is not None and not memory_filter(item):
                continue
            if clean_q and not self._matches_query(clean_q, item.content, None):
                continue
            probes.append(
                TanyiProbeItem(
                    memory_id=item.id,
                    content=item.content,
                    tenant_id=item.tenant_id,
                    confidence=float(item.confidence or 0.0),
                    conflict_id=None,
                    incoming_ref=None,
                    lane=item.lane,
                )
            )
            if len(probes) >= limit:
                break

        return probes

    def generate_clarification_prompts(self, probes: list[TanyiProbeItem]) -> list[str]:
        """将探针候选转换为面向用户自然对话的轻量追问插桩建议。"""
        prompts: list[str] = []
        for p in probes:
            if p.conflict_id:
                prompts.append(
                    f"顺便向您求证确认下：关于「{(p.content or '')[:30]}」，"
                    f"目前是否已变更为「{(p.incoming_ref or '')[:30]}」？"
                )
            else:
                prompts.append(
                    f"顺便向您求证确认下：关于「{(p.content or '')[:30]}」，该事实是否属实准确？"
                )
        return prompts

    @staticmethod
    def _matches_query(query: str, *texts: str | None) -> bool:
        """轻量查询关联过滤：query 分词与探针文本有交集即命中。"""
        q_tokens = {w.strip() for w in jieba.lcut(query) if len(w.strip()) >= 2}
        if not q_tokens:
            return True
        text_tokens: set[str] = set()
        for t in texts:
            if t:
                text_tokens |= {w.strip() for w in jieba.lcut(t) if len(w.strip()) >= 2}
        return bool(q_tokens & text_tokens)


@dataclass
class ProbeInsertion:
    """探颐上下文插桩实体。"""

    probe_id: str
    target_id: str  # 对应 memory_id
    question: str
    suggested_action: str  # "resolve_conflict" | "clarify_fact" | "verify_low_confidence"
    confidence: float = 0.5
    conflict_id: str | None = None
    existing_content: str = ""
    incoming_ref: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "target_id": self.target_id,
            "memory_id": self.target_id,
            "question": self.question,
            "suggested_action": self.suggested_action,
            "confidence": self.confidence,
            "conflict_id": self.conflict_id,
            "existing_content": self.existing_content,
            "incoming_ref": self.incoming_ref,
            "metadata": self.metadata,
        }


class TanyiProbingEngine:
    """探颐主动求证认知引擎。"""

    def __init__(self, min_fuzzy_conf: float = 0.3, max_fuzzy_conf: float = 0.6):
        self.min_fuzzy_conf = min_fuzzy_conf
        self.max_fuzzy_conf = max_fuzzy_conf

    def generate_probes(
        self,
        query: str = "",
        recalled_memories: list[MemoryItem | dict] | None = None,
        unresolved_conflicts: list[ConflictEvent] | None = None,
        session: Session | None = None,
        principal=None,
        limit: int = 5,
    ) -> list[ProbeInsertion]:
        """依据当前 query、召回记忆与未决冲突集合，生成主动求证探针。"""
        if not getattr(settings, "ENABLE_PROACTIVE_PROBING", True):
            return []

        clean_q = (query or "").strip()
        tokens = (
            set(w.strip() for w in jieba.lcut(clean_q) if len(w.strip()) >= 2) if clean_q else set()
        )

        def _is_owner_visible(mem: MemoryItem | dict | None) -> bool:
            """严格租户与属主安全隔离：非管理员只能看见同租户且属于自己的记忆。"""
            if mem is None:
                return False
            if principal is None:
                return True
            if bool(getattr(principal, "is_admin", False)):
                return True

            t_id = mem.tenant_id if isinstance(mem, MemoryItem) else mem.get("tenant_id")
            p_tenant = getattr(principal, "tenant_id", None)
            if p_tenant and t_id and str(p_tenant) != str(t_id):
                return False

            u_id = mem.user_id if isinstance(mem, MemoryItem) else mem.get("user_id")
            from lantai.services.work_item_service import _viewer_of

            viewer = _viewer_of(principal)
            return not (u_id and str(u_id) != str(viewer))

        probes: list[ProbeInsertion] = []
        conflicted_mem_ids: set[str] = set()

        # 1. 优先处理未决冲突 (ConflictEvent)
        if unresolved_conflicts:
            for conf in unresolved_conflicts:
                if conf.status != "open":
                    continue

                mem_item = None
                if session is not None and conf.memory_id:
                    mem_item = session.get(MemoryItem, conf.memory_id)

                if mem_item is not None and not _is_owner_visible(mem_item):
                    continue

                existing_content = mem_item.content if mem_item else ""
                incoming_ref = conf.incoming_ref or ""
                # 獬豸：incoming_ref 会被渲染进问句
                if is_blocked_by_injection_guard(incoming_ref):
                    continue

                text_to_match = f"{existing_content} {incoming_ref}"
                text_tokens = set(
                    w.strip() for w in jieba.lcut(text_to_match) if len(w.strip()) >= 2
                )
                if tokens and not (tokens & text_tokens):
                    continue

                question = (
                    f"顺便向您求证确认下：关于「{existing_content[:30]}」，"
                    f"目前是否已变更为「{incoming_ref[:30]}」？"
                )

                probes.append(
                    ProbeInsertion(
                        probe_id=f"probe_conf_{conf.id}",
                        target_id=conf.memory_id,
                        question=question,
                        suggested_action="resolve_conflict",
                        confidence=mem_item.confidence
                        if mem_item and mem_item.confidence is not None
                        else 0.5,
                        conflict_id=conf.id,
                        existing_content=existing_content,
                        incoming_ref=incoming_ref,
                        metadata={"rule_name": conf.rule_name},
                    )
                )
                conflicted_mem_ids.add(conf.memory_id)
                if len(probes) >= limit:
                    break

        # 2. 处理低置信度模糊记忆 (0.3 <= confidence <= 0.6)
        if recalled_memories and len(probes) < limit:
            for m in recalled_memories:
                m_id = m.id if isinstance(m, MemoryItem) else m.get("id")
                if not m_id or m_id in conflicted_mem_ids:
                    continue

                if not _is_owner_visible(m):
                    continue

                m_conf = m.confidence if isinstance(m, MemoryItem) else m.get("confidence")
                if m_conf is None:
                    continue

                if self.min_fuzzy_conf <= m_conf <= self.max_fuzzy_conf:
                    m_content = m.content if isinstance(m, MemoryItem) else m.get("content", "")
                    m_tokens = set(w.strip() for w in jieba.lcut(m_content) if len(w.strip()) >= 2)
                    if tokens and not (tokens & m_tokens):
                        continue

                    question = f"顺便向您求证确认下：关于「{m_content[:30]}」，该事实是否属实准确？"

                    probes.append(
                        ProbeInsertion(
                            probe_id=f"probe_mem_{m_id}",
                            target_id=m_id,
                            question=question,
                            suggested_action="clarify_fact",
                            confidence=round(m_conf, 3),
                            conflict_id=None,
                            existing_content=m_content,
                            incoming_ref="",
                            metadata={
                                "lane": m.lane if isinstance(m, MemoryItem) else m.get("lane")
                            },
                        )
                    )
                    if len(probes) >= limit:
                        break

        # 票 50：同 probing_service——clean_q 过 loggable 单行化+截断
        logger.info(
            "探颐引擎：为查询 '%s' 检出 %d 条主动求证插桩探针",
            loggable(clean_q, limit=20),
            len(probes),
        )
        return probes

    def format_context(self, probes: list[ProbeInsertion]) -> str:
        """格式化为注入 Agent 对话上下文的 Markdown 块。"""
        if not probes:
            return ""

        lines = [
            "【探颐·待求证事项】（若当前对话语境适宜，建议在回复末尾顺带向用户确认下述事实）："
        ]
        for p in probes:
            ref_id = p.conflict_id or p.probe_id
            lines.append(f"- 探针提示 [ID: {ref_id}]: {p.question}")
        return "\n".join(lines)
