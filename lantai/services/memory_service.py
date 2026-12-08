"""记忆写入与 CoreMemory service 层"""

import hashlib
from datetime import datetime

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from lantai.core.attribution import Attribution, resolve_attribution
from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.core.provenance import (
    PROVENANCE_PROMPT_EXTRACT,
    PROVENANCE_PROMPT_FASTPATH_DIRECT,
    PROVENANCE_PROMPT_VISION,
    make_provenance,
)
from lantai.core.settings import settings
from lantai.core.text import normalize_for_index
from lantai.core.time import ensure_aware, iso_utc, utcnow
from lantai.evolution.promoter import _make_checkpoint
from lantai.gate.dedup import find_similar
from lantai.ingestion.coalesce import get_coalesce_buffer
from lantai.ingestion.safety import sanitize_source_url
from lantai.llm.client import embed
from lantai.memory.decay_class import DECAY_CLASS_HALFLIFE
from lantai.models.enums import MemoryTier
from lantai.models.schemas import AddMemoryReq, RawMemoryReq
from lantai.models.tables import (
    CoreMemoryBlock,
    Evidence,
    IngestEvent,
    MemoryCandidate,
    MemoryItem,
    MemoryProposal,
    RawDocument,
)
from lantai.observability.ingest_events import (
    ingest_attempt,
    record_ingest_outcome,
    start_ingest_event,
)
from lantai.parsing.extractor import extract_candidate
from lantai.parsing.fastpath import fastpath_check
from lantai.retrieval.hybrid import index_memory_item
from lantai.storage import db
from lantai.storage.cas import atomic_update
from lantai.storage.fts import sync_fts
from lantai.storage.vector_store import get_vector_store


def _principal_of(principal, user_id: str | None = None, tenant_id: str | None = None):
    """构造读侧 principal（票 `.scratch/readside-gaps/15`）。

    `add_memory` 一直接收 `user_id` / `tenant_id`，但只用来盖**新**候选的
    归属列，从不下传给去重——于是去重在**全库**范围找最近邻。这里把已有的
    两个参数补构造 principal：显式传入的优先，否则按 user_id 收敛
    （同 `_viewer_of` 口径，`None` → `"default"`）。

    **安全默认是收窄而非放行**：此前全库去重，本票之后按属主收敛。
    要看全库的调用方（admin / worker）显式传 admin principal。
    """
    if principal is not None:
        return principal
    from lantai.core.auth import Principal

    return Principal(
        user_id=user_id or "default",
        tenant_id=tenant_id,
        allowed_lanes=None,
    )


def _owns(mem, principal) -> bool:
    """行级归属判定（票 `.scratch/readside-gaps/15`）。

    `session.get` 按主键直读，**绕开一切 SQL 层 scope**（票 14 的 rejecter
    就是这么漏的）——所以向量层滤对了，这一下仍要单独判。

    NULL 属主（真实库 636/657 行）判「不可见」会让单人部署整体空转，
    故放行；admin 全权。口径同 `acl.ensure_can_delete`，但不抛异常——
    调用方要的是「跳过这条」而不是 403。
    """
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return True
    from lantai.core.acl import viewer_of

    return (mem.user_id or None) in (None, viewer_of(principal))


def _apply_dedup(
    s, content: str, fastpath: bool, principal=None
) -> tuple[str, MemoryItem | None, float]:
    """余弦预判（ADR-0019 结构判别第一相位）。

    返回 (action, target_or_None, sim)：
    - "merge"：余弦 ≥ merge 带（fastpath=0.90 / 提取路径预筛 0.95）→ 直合
    - "update"：fastpath 中带 → update 提案（有刹车）
    - "undecided"：提取路径中带 → 提取后交结构判别（relation.py）
    - "insert"：低相似 → 继续正常建候选

    归属（票 `.scratch/readside-gaps/15`）：此前 `search` 一个过滤都不带，
    返回**全库最近邻**——A 控制新记忆的正文即控制 embedding，反复试探即可
    命中 B 的记忆，随后 `_dedup_structural` 把 B 的正文送进外部 LLM、
    `_dedup_merge` 改 B 的 `importance`。现按 `principal` 收敛。
    """
    try:
        qv = embed([content])[0]
        from lantai.core.acl import vector_owner_filter

        filters = vector_owner_filter(principal)
        vec_results = get_vector_store().search(qv, top_k=1, filters=filters)
        if not isinstance(vec_results, list):
            return "insert", None, 0.0
        return find_similar(s, vec_results, fastpath=fastpath, principal=principal)
    except Exception as e:
        logger.warning("dedup prescreen failed (insert fallback): %s", e)
        return "insert", None, 0.0


def _dedup_merge(
    s, target: MemoryItem, sim: float, principal=None, *, ingest_event_ids: list[str] | None = None
) -> dict | None:
    """merge 直合：仅 bump，不吞新文本（新文本已在更高相似带被排除）。

    归属（票 `.scratch/readside-gaps/15`）：这里改的是**别人的行**
    （`importance` +0.1、`last_used_at`），而上游已按主键直读——单独判一次，
    不放任「上游忘了传 principal」把缺口带到这里。
    """
    if not _owns(target, principal):
        logger.info("dedup merge: target %s 不归属当前主体，跳过（宁 miss 不脏写）", target.id)
        return None
    now = utcnow()
    # 票 23：合并保活改原子 UPDATE（min(1.0, importance+0.1) 对当前已提交值
    # 求值）——快照 RMW 会吃掉并发反馈的 +0.2（红测 F3）。refresh 让调用方
    # 侧对象回到真值，避免 sync=False 的旧属性搭后续 commit 顺车写回。
    atomic_update(
        s,
        MemoryItem,
        target.id,
        values={
            "last_used_at": now,
            "importance": func.min(1.0, MemoryItem.importance + 0.1),
        },
    )
    record_ingest_outcome(
        s,
        event_ids=ingest_event_ids,
        memory_id=target.id,
        outcome="merged",
        reason_code="deduplicated",
    )
    s.commit()
    # refresh 要求 target persistent 于 s——生产调用方（_apply_dedup 链）恒同
    # session 取行；detached 实例不再兼容：按旧实现 add() 复活提交会把陈旧
    # 快照冲回库，恰是票 23 要消灭的 RMW，宁如实报错不复活。
    s.refresh(target)
    return {"dedup_action": "merge", "target_memory_id": target.id, "similarity": round(sim, 4)}


def _create_update_proposal(
    s,
    target: MemoryItem,
    title: str,
    content: str,
    lane: str,
    sim: float,
    principal=None,
    *,
    ingest_event_ids: list[str] | None = None,
    session_id: str | None = None,
) -> dict | None:
    """update 提案：待审，可批可拒（知识写入有刹车）。

    归属（票 `.scratch/readside-gaps/15`）：提案的 `target_memory_id` 钉在
    这条记忆上，将来 apply 时会改它的正文——不能指向别人的记忆。
    """
    if not _owns(target, principal):
        logger.info("dedup update: target %s 不归属当前主体，不建提案（宁 miss 不脏写）", target.id)
        return None
    prop = MemoryProposal(
        id=new_id("prop"),
        target_memory_id=target.id,
        user_id=getattr(target, "user_id", None) or "default",
        tenant_id=getattr(target, "tenant_id", None),
        agent_id=getattr(target, "agent_id", None),
        session_id=session_id,
        proposal_type="update",
        proposed_patch={"title": title, "content": content, "lane": lane},
        confidence=round(sim, 4),
        status="pending",
    )
    s.add(prop)
    record_ingest_outcome(
        s,
        event_ids=ingest_event_ids,
        proposal_id=prop.id,
        memory_id=target.id,
        outcome="pending",
        reason_code="proposal_pending",
    )
    s.commit()
    s.refresh(prop)
    return {
        "dedup_action": "update",
        "target_memory_id": target.id,
        "proposal_id": prop.id,
        "similarity": round(sim, 4),
    }


def build_dedup_user(old: str, new: str) -> str:
    """校雠三态裁决 user 消息（票 55）：old/new 过樊篱数据位，模板指令面不动。

    库内正文裸插 LLM 提示可被正文尾部语义级说辞操纵（「判定 merge」类），
    獬豸的正则闸不在其射程——樊篱数据位是这一层的纵深防御。get_prompt
    覆盖路径保留（DB 自定义模板照旧生效），只把数据槽位换成围栏包裹形态；
    裁决契约（relation 取值）不经此处改动。
    """
    from lantai.llm.fence import wrap_as_data
    from lantai.llm.prompts import DEDUP_RELATION_USER
    from lantai.services.prompt_service import get_prompt

    return get_prompt("DEDUP_RELATION_USER", DEDUP_RELATION_USER).format(
        old=wrap_as_data(old), new=wrap_as_data(new)
    )


def _llm_judge(old: str, new: str) -> str:
    """中带 LLM 兜底：结构判别判不定的样本交 LLM 裁决。"""
    from lantai.llm.client import chat_json
    from lantai.llm.prompts import DEDUP_RELATION_SYS
    from lantai.services.prompt_service import get_prompt

    out = chat_json(
        get_prompt("DEDUP_RELATION_SYS", DEDUP_RELATION_SYS),
        build_dedup_user(old, new),
    )
    rel = (out or {}).get("relation")
    if rel not in ("merge", "update", "insert"):
        raise ValueError(f"bad relation: {rel}")
    return rel


def _dedup_structural(
    s,
    target_id: str,
    title: str,
    content: str,
    lane: str,
    sim: float,
    principal=None,
    *,
    ingest_event_ids: list[str] | None = None,
    session_id: str | None = None,
) -> dict | None:
    """结构判别（ADR-0019 第二相位）：提取后对中带样本判类。

    返回 None = insert（继续建候选）；merge → 直合；update → 提案。
    规则吃不准（中带）交 LLM 兜底；LLM 缺席/失败 → insert（宁 miss 不脏写）。

    归属（票 `.scratch/readside-gaps/15`）：`target` 按主键直读后必须判归属
    才准送进 `classify_relation`——那个调用把 **B 的正文 + A 的正文一起
    发给外部 LLM**（`DEDUP_RELATION_*`），内容离开本机即无法撤回。
    别人的目标一律当 insert 处理（不改、不提案、不送 LLM）。
    """
    target = s.get(MemoryItem, target_id)
    if target is None or target.status != "active":
        return None
    if not _owns(target, principal):
        logger.info(
            "dedup structural: target %s 不归属当前主体，按 insert 处理（宁 miss 不脏写）",
            target_id,
        )
        return None
    if not settings.DEDUP_STRUCTURAL_ENABLED:
        # 关掉结构判别 → 保守走 update 提案（有刹车，不吞内容）
        return _create_update_proposal(
            s,
            target,
            title,
            content,
            lane,
            sim,
            principal,
            ingest_event_ids=ingest_event_ids,
            session_id=session_id,
        )
    from lantai.gate.relation import classify_relation

    judge = _llm_judge if settings.DEDUP_STRUCTURAL_LLM_ENABLED else None
    rel = classify_relation(target.content, content, llm_judge=judge)
    if rel == "merge":
        return _dedup_merge(s, target, sim, principal, ingest_event_ids=ingest_event_ids)
    if rel == "update":
        return _create_update_proposal(
            s,
            target,
            title,
            content,
            lane,
            sim,
            principal,
            ingest_event_ids=ingest_event_ids,
            session_id=session_id,
        )
    return None  # insert


def add_memory(
    req: AddMemoryReq,
    user_id: str = "default",
    *,
    tenant_id: str | None = None,
    principal=None,
    attribution: dict | Attribution | None = None,
    _ingest_event_ids: list[str] | None = None,
) -> dict:
    """Create/reuse one attributed add event, then run the candidate funnel."""
    context_value = attribution if attribution is not None else req.attribution
    context = resolve_attribution(req.session_id, context_value)
    event_ids = list(_ingest_event_ids or [])
    if not event_ids:
        event_ids = [
            start_ingest_event(
                channel="add",
                user_id=user_id,
                tenant_id=tenant_id,
                agent_id=getattr(principal, "agent_id", None),
                session_id=req.session_id,
                attribution=context_value,
            )
        ]
    request = req.model_copy(update={"session_id": context["session_id"] or ""})
    with ingest_attempt(event_ids):
        result = _add_memory(
            request,
            user_id=user_id,
            tenant_id=tenant_id,
            principal=principal,
            ingest_event_ids=event_ids,
        )
    return {**result, "ingest_event_id": event_ids[0] if len(event_ids) == 1 else None}


def _add_memory(
    req: AddMemoryReq,
    user_id: str = "default",
    *,
    tenant_id: str | None = None,
    principal=None,
    ingest_event_ids: list[str] | None = None,
) -> dict:
    """创建 RawDocument + MemoryCandidate。

    user_id / tenant_id：归属四元组（票 .scratch/ownership-gaps/03）。此前
    参数收了却不落列，`MemoryCandidate.user_id` 恒 NULL → 来源链继承到
    MemoryItem 也是 NULL → 属主过滤把**所有人**的检索结果过滤光。
    缺省 "default" 与 DEV MODE principal（auth.py:187）同值，内部调用方
    不传时仍落到可见归属而不是 NULL。

    principal（票 .scratch/readside-gaps/15）：去重范围的归属边界。
    显式传入优先；否则按 user_id 收敛（`_principal_of`）。REST 路由应传
    `Depends(get_current_user)` 的 ctx。
    """
    # 獬豸（票据 .scratch/xiezhi-injection-guard/01）：必须在 coalesce 缓冲
    # **之前**拦——冲刷端 worker 对 ValueError 会 buffer.requeue 无限重试，
    # 注入载荷若进缓冲会变成毒丸批死循环；入口拦干净，缓冲里只有已过闸内容。
    from lantai.security.injection_guard import assert_no_prompt_injection

    assert_no_prompt_injection(req.content)

    # 密钥熔断（X-06，v0.63 票 02）：REST/MCP 写入面此前完全不过密钥闸
    # （仅 dialogue 摄取有）。shadow 默认：检测+记录不阻断；enforce 命中
    # 在候选创建后转待审（见下方三个创建点的 route_secret_hits）。
    from lantai.security.secret_guard import detect_secret_shapes, redact_secret_text

    secret_hits = detect_secret_shapes(req.content)
    redacted_values = {
        field: redact_secret_text(getattr(req, field) or "")
        for field in ("content", "title", "url")
    }
    updates = {
        field: value
        for field, value in redacted_values.items()
        if value != (getattr(req, field) or "")
    }
    if updates:
        req = req.model_copy(update=updates)

    def _route_secret(result: dict) -> dict:
        from lantai.security.secret_guard import route_secret_hits

        return route_secret_hits(result, secret_hits)

    if (req.media_url or "").strip():
        from lantai.services.vision_service import build_vision_memory, vision_provenance_extra

        req = build_vision_memory(req)
        return _route_secret(
            _create_candidate_with_extraction(
                req,
                user_id=user_id,
                tenant_id=tenant_id,
                provenance_prompt=PROVENANCE_PROMPT_VISION,
                provenance_extra=vision_provenance_extra(req),
                principal=principal,
                ingest_event_ids=ingest_event_ids,
            )
        )
    # Fastpath 白名单直写——缓冲前判断
    fp = fastpath_check(req.content)
    if fp:
        return _route_secret(
            _create_candidate_direct(
                req,
                fp,
                user_id=user_id,
                tenant_id=tenant_id,
                principal=principal,
                ingest_event_ids=ingest_event_ids,
            )
        )

    # Coalesce 开关——true 时走缓冲
    if settings.COALESCE_ENABLED:
        buffer = get_coalesce_buffer()
        result = buffer.add(
            user_id=user_id,
            lane=req.lane,
            content=req.content,
            title=req.title,
            # 会话分键（票据 .scratch/coalesce-session-key/01）：同 user 多
            # 会话不混并；出身随键透传，冲刷端不再被迫留空
            session_id=(getattr(req, "session_id", "") or ""),
            event_id=(ingest_event_ids or [None])[0],
            tenant_id=tenant_id,
            agent_id=getattr(principal, "agent_id", None),
        )
        if result.get("buffered"):
            return {"buffered": True, "count": result.get("count", 0)}
        # 缓冲冲刷——批量提取；分键后合并内容同 session，出身如实落列
        if result.get("flushed"):
            combined = result.get("combined_content", req.content)
            req_copy = req.model_copy()
            req_copy.content = combined
            req_copy.session_id = result.get("session_id") or req.session_id or ""
            return _route_secret(
                _create_candidate_with_extraction(
                    req_copy,
                    user_id=user_id,
                    tenant_id=tenant_id,
                    principal=principal,
                    ingest_event_ids=result.get("ingest_event_ids") or ingest_event_ids,
                )
            )

    # 默认同步路径
    return _route_secret(
        _create_candidate_with_extraction(
            req,
            user_id=user_id,
            tenant_id=tenant_id,
            principal=principal,
            ingest_event_ids=ingest_event_ids,
        )
    )


def _source_trust_of(req: AddMemoryReq) -> str:
    """守藏（ADR-0096）：写入请求的来源信任档（候选 provenance 落库用）。"""
    from lantai.security.trust_tier import source_trust

    return source_trust(getattr(req, "source_type", None))


def _create_candidate_direct(
    req: AddMemoryReq,
    fp_data: dict,
    *,
    user_id: str = "default",
    tenant_id: str | None = None,
    principal=None,
    ingest_event_ids: list[str] | None = None,
) -> dict:
    """fastpath 命中——直接创建 RawDocument + MemoryCandidate，不走 LLM

    principal（票 readside-gaps/15）：下传去重链；未传则按 user_id 收敛
    （`_principal_of`）。
    """
    h = hashlib.sha256(req.content.encode("utf-8")).hexdigest()
    p = _principal_of(principal, user_id, tenant_id)
    with db.get_session() as s:
        action, target, sim = _apply_dedup(s, req.content, fastpath=True, principal=p)
        if action == "merge" and target is not None:
            out = _dedup_merge(s, target, sim, p, ingest_event_ids=ingest_event_ids)
            if out is not None:
                return out
        elif action == "update" and target is not None:
            out = _create_update_proposal(
                s,
                target,
                req.title,
                req.content,
                req.lane,
                sim,
                p,
                ingest_event_ids=ingest_event_ids,
                session_id=req.session_id,
            )
            if out is not None:
                return out
        # content_hash 在场检查（票 .scratch/v068-perf/02，与提取路径同口径）：
        # _apply_dedup 只搜 MemoryItem，搜不到还停在候选/文档阶段的相同内容，
        # 直插会撞 rawdocument.content_hash 唯一约束 → API 500
        existed = s.exec(select(RawDocument).where(RawDocument.content_hash == h)).first()
        if existed:
            doc = existed
        else:
            # 票 69：url 过 scheme 白名单（伪协议置空），source_id 同步回退 h[:12]
            src_url = sanitize_source_url(req.url)
            doc = RawDocument(
                id=new_id("doc"),
                source_type=req.source_type,
                source_id=src_url or h[:12],
                url=src_url,
                title=req.title,
                content=req.content,
                content_hash=h,
                meta=req.metadata,
            )
            s.add(doc)
            s.flush()

        agent_id = getattr(principal, "agent_id", None) if principal else None
        federation_id = getattr(principal, "federation_id", None) if principal else None
        cand = MemoryCandidate(
            id=new_id("cand"),
            # 归属四元组（票 .scratch/ownership-gaps/03）：不落列则来源链
            # 继承到 MemoryItem 也是 NULL，属主过滤把所有人的结果都滤光
            user_id=user_id,
            tenant_id=tenant_id,
            federation_id=federation_id,
            agent_id=agent_id,
            shared_scope=getattr(req, "shared_scope", "private") or "private",
            session_id=(getattr(req, "session_id", "") or "").strip() or None,
            document_id=doc.id,
            topic=fp_data["topic"] or req.tags,
            summary=fp_data["summary"],
            claims=fp_data["claims"],
            methods=fp_data["methods"],
            constraints=fp_data["constraints"],
            actions=fp_data["actions"],
            extractor_confidence=fp_data["extractor_confidence"],
            provenance=make_provenance(
                PROVENANCE_PROMPT_FASTPATH_DIRECT,
                # 守藏（ADR-0096）：与提取路径同口径，来源信任档随链继承
                {"source_trust": _source_trust_of(req)},
            ),
            lane=fp_data.get("lane", req.lane),
            status="fastpath",
        )
        s.add(cand)
        record_ingest_outcome(
            s, event_ids=ingest_event_ids, candidate_id=cand.id, outcome="candidate"
        )
        s.commit()
        s.refresh(cand)
        return {"document_id": doc.id, "candidate_id": cand.id, "fastpath": True}


def _create_candidate_with_extraction(
    req: AddMemoryReq,
    *,
    user_id: str = "default",
    tenant_id: str | None = None,
    provenance_prompt: str | None = None,
    provenance_extra: dict | None = None,
    principal=None,
    ingest_event_ids: list[str] | None = None,
) -> dict:
    """LLM 提取路径；provenance_prompt 覆盖默认 extract-v1（如 vision-caption）。

    principal（票 readside-gaps/15）：同 `_create_candidate_direct`。
    """
    h = hashlib.sha256(req.content.encode("utf-8")).hexdigest()
    p = _principal_of(principal, user_id, tenant_id)
    with db.get_session() as s:
        action, target, sim = _apply_dedup(s, req.content, fastpath=False, principal=p)
        if action == "merge" and target is not None:
            out = _dedup_merge(s, target, sim, p, ingest_event_ids=ingest_event_ids)
            if out is not None:
                return out
        # undecided：提取后交结构判别；insert：正常建候选（仍提取）
        undecided_target_id = target.id if (action == "undecided" and target is not None) else None

    data = extract_candidate(req.title, req.content)

    with db.get_session() as s:
        if undecided_target_id is not None:
            structural = _dedup_structural(
                s,
                undecided_target_id,
                req.title,
                req.content,
                req.lane,
                sim,
                p,
                ingest_event_ids=ingest_event_ids,
                session_id=req.session_id,
            )
            if structural is not None:
                return structural
        existed = s.exec(select(RawDocument).where(RawDocument.content_hash == h)).first()
        if existed:
            doc = existed
        else:
            # 票 69：提取路径写点同过 scheme 白名单（与 fastpath 直写点同口径）
            src_url = sanitize_source_url(req.url)
            doc = RawDocument(
                id=new_id("doc"),
                source_type=req.source_type,
                source_id=src_url or h[:12],
                url=src_url,
                title=req.title,
                content=req.content,
                content_hash=h,
                meta=req.metadata,
            )
            s.add(doc)
            s.flush()

        # errsig 写侧登记（票据 03，与检索侧共用单一真源正则）：
        # 报错签名记入 provenance，供审计与优先级参考
        from lantai.retrieval.errsig import extract_error_signatures

        errsig_hits = list(extract_error_signatures(req.content))
        prov_extra = dict(provenance_extra or {})
        if errsig_hits:
            prov_extra["errsig"] = errsig_hits
        # 守藏（ADR-0096）：来源信任档随候选 provenance 落库，一路继承到
        # MemoryItem，注入帧据此标注「这条来自外部摄取」
        prov_extra["source_trust"] = _source_trust_of(req)

        agent_id = getattr(principal, "agent_id", None) if principal else None
        federation_id = getattr(principal, "federation_id", None) if principal else None
        cand = MemoryCandidate(
            id=new_id("cand"),
            # 归属四元组（票 .scratch/ownership-gaps/03）：同 fastpath 路径口径
            user_id=user_id,
            tenant_id=tenant_id,
            federation_id=federation_id,
            agent_id=agent_id,
            shared_scope=getattr(req, "shared_scope", "private") or "private",
            session_id=(getattr(req, "session_id", "") or "").strip() or None,
            document_id=doc.id,
            topic=data["topic"] or req.tags,
            summary=data["summary"],
            claims=data["claims"],
            methods=data["methods"],
            constraints=data["constraints"],
            actions=data["actions"],
            extractor_confidence=data["extractor_confidence"],
            provenance=make_provenance(
                provenance_prompt or PROVENANCE_PROMPT_EXTRACT,
                extra=prov_extra,
            ),
            lane=req.lane,
        )
        s.add(cand)
        record_ingest_outcome(
            s, event_ids=ingest_event_ids, candidate_id=cand.id, outcome="candidate"
        )
        s.commit()
        s.refresh(cand)
        return {"document_id": doc.id, "candidate_id": cand.id}


def add_memory_async(
    req: AddMemoryReq,
    user_id: str = "default",
    *,
    tenant_id: str | None = None,
    principal=None,
    attribution: dict | Attribution | None = None,
) -> dict:
    """异步批量写入（幂等）：COALESCE_ENABLED=false 时降级同步，不丢数据。

    COALESCE_ENABLED=true 时入队；若入队即触发冲刷，在此处持久化
    combined_content（缓冲数据绝不静默丢弃），失败则清除指纹允许重试。

    principal（票 readside-gaps/15）：同 `add_memory`，下传去重链。
    """
    # 獬豸：同 add_memory——异步路径必须在入缓冲前拦（毒丸批防死循环）
    from lantai.security.injection_guard import assert_no_prompt_injection

    assert_no_prompt_injection(req.content)

    # 密钥熔断（X-06）：入队内容检测（shadow 记录）；enforce 在冲刷落库时
    # 由 _create_candidate_* 出口路由转待审
    from lantai.security.secret_guard import detect_secret_shapes, redact_secret_text

    secret_hits = detect_secret_shapes(req.content)
    redacted_values = {
        field: redact_secret_text(getattr(req, field) or "")
        for field in ("content", "title", "url")
    }
    updates = {
        field: value
        for field, value in redacted_values.items()
        if value != (getattr(req, field) or "")
    }
    if updates:
        req = req.model_copy(update=updates)
    buffer = get_coalesce_buffer()
    context_value = attribution if attribution is not None else req.attribution
    context = resolve_attribution(req.session_id, context_value)
    origin = req.session_id
    req = req.model_copy(update={"session_id": context["session_id"] or ""})
    if not settings.COALESCE_ENABLED:
        result = add_memory(
            req.model_copy(update={"session_id": origin}),
            user_id=user_id,
            tenant_id=tenant_id,
            principal=principal,
            **({"attribution": context_value} if context_value is not None else {}),
        )
        return {
            "status": "synced",
            "job_id": buffer.job_id(
                user_id,
                req.lane,
                req.content,
                req.session_id,
                tenant_id=tenant_id,
                agent_id=getattr(principal, "agent_id", None),
            ),
            **result,
        }

    # The buffer calls this only for the retry-window winner, under its lock.
    # A duplicate retry neither creates a new event nor reassigns its provenance.
    def create_event():
        return start_ingest_event(
            channel="add",
            user_id=user_id,
            tenant_id=tenant_id,
            agent_id=getattr(principal, "agent_id", None),
            session_id=origin,
            attribution=context_value,
        )

    result = buffer.add_async(
        user_id,
        req.lane,
        req.content,
        req.title,
        session_id=req.session_id,
        event_factory=create_event,
        content_safety={"secret_hits": secret_hits},
        tenant_id=tenant_id,
        agent_id=getattr(principal, "agent_id", None),
    )
    if result.get("duplicate") or result.get("status") != "flushed":
        return result
    detail = result.get("detail") or {}
    event_ids = detail.get("ingest_event_ids") or []
    req_copy = req.model_copy(update={"content": detail.get("combined_content", req.content)})
    try:
        from lantai.security.secret_guard import route_secret_hits

        persisted = route_secret_hits(
            _create_candidate_with_extraction(
                req_copy,
                user_id=user_id,
                tenant_id=tenant_id,
                principal=principal,
                ingest_event_ids=event_ids,
            ),
            (detail.get("safety") or {}).get("secret_hits") or secret_hits,
        )
    except Exception:
        buffer.forget_fingerprint(result["job_id"])
        if detail.get("key"):
            buffer.requeue(detail["key"], detail.get("items", []))
        raise
    return {
        "status": "flushed",
        "job_id": result["job_id"],
        "ingest_event_id": result.get("ingest_event_id"),
        **persisted,
    }


def set_decay_class(memory_id: str, decay_class: str) -> dict:
    """手动调整记忆衰减类；写 MemoryCheckpoint 以便回滚。"""
    if decay_class not in DECAY_CLASS_HALFLIFE:
        raise ValueError(f"invalid decay_class: {decay_class}")
    with db.get_session() as s:
        mem = s.get(MemoryItem, memory_id)
        if not mem:
            return {"ok": False, "reason": "memory missing"}
        before = {"decay_class": mem.decay_class}
        mem.decay_class = decay_class
        mem.updated_at = utcnow()
        _make_checkpoint(s, mem, before, "", trigger="decay_class")
        s.add(mem)
        s.commit()
        return {"ok": True, "memory_id": memory_id, "decay_class": decay_class}


def get_core_memory(namespace: str = "default", principal=None) -> dict:
    """读取 CoreMemoryBlock 列表。

    归属过滤（票 .scratch/ownership-gaps/04）：此前本表一个归属列都没有，
    `/core-memory` 又不带身份，A 写的 policy 块任意登录用户一读就到。
    传入 principal 时非 admin 只见自己的块；admin 全见（同 acl.py 口径）。

    NULL 属主的老行（迁移 v25 之前写的）按 "default" 归属可见——与票 03
    「内部调用落到 DEV MODE 的 default」同一口径：NULL 是「未记录」的事实
    状态，不是「属于所有人」，否则要么永远看不见要么人人可读。
    principal=None 仅限内部调用（MCP / 脚本），同样按 "default" 收敛。
    """
    viewer = (
        (getattr(principal, "user_id", None) or "default") if principal is not None else "default"
    )
    is_admin = bool(getattr(principal, "is_admin", False)) if principal is not None else False
    with db.get_session() as s:
        stmt = select(CoreMemoryBlock).where(CoreMemoryBlock.namespace == namespace)
        if not is_admin:
            stmt = stmt.where(
                (CoreMemoryBlock.user_id == viewer) | (CoreMemoryBlock.user_id.is_(None))
            )
            tenant_id = getattr(principal, "tenant_id", None)
            if tenant_id:
                stmt = stmt.where(
                    (CoreMemoryBlock.tenant_id == tenant_id) | (CoreMemoryBlock.tenant_id.is_(None))
                )
        blocks = s.exec(stmt.order_by(CoreMemoryBlock.block)).all()
        return {"blocks": [b.model_dump(mode="json") for b in blocks]}


def _update_core_memory_row(
    session,
    row: CoreMemoryBlock,
    values: dict,
    *,
    block: str,
    namespace: str,
    is_admin: bool,
) -> None:
    from lantai.cognition.shishi import ShishiConflictError

    guard = (
        CoreMemoryBlock.block == block,
        CoreMemoryBlock.namespace == namespace,
        CoreMemoryBlock.user_id == row.user_id,
        CoreMemoryBlock.tenant_id == row.tenant_id,
    )
    if str(row.agent_id or "").startswith("sha256="):
        guard += (
            CoreMemoryBlock.agent_id == row.agent_id,
            CoreMemoryBlock.content == row.content,
        )
    else:
        # 普通 agent_id 的变化仍是末写胜，但不能清掉读后新加的封存。
        guard += (
            or_(
                CoreMemoryBlock.agent_id.is_(None),
                and_(
                    CoreMemoryBlock.agent_id.not_like("%sha256=%"),
                    CoreMemoryBlock.agent_id.not_like("%:sealed%"),
                ),
            ),
        )
    if not is_admin:
        guard += (
            or_(
                CoreMemoryBlock.agent_id.is_(None),
                CoreMemoryBlock.agent_id.not_like("%:sealed:immutable%"),
            ),
        )

    if atomic_update(session, CoreMemoryBlock, row.id, values, *guard):
        return

    session.rollback()
    current = session.get(CoreMemoryBlock, row.id)
    if (
        not is_admin
        and current is not None
        and current.agent_id
        and ":sealed:immutable" in str(current.agent_id)
    ):
        raise PermissionError(
            f"CoreMemoryBlock '{block}' in namespace '{namespace}' "
            "is sealed in Shishi vault and immutable"
        )
    raise ShishiConflictError(
        f"CoreMemoryBlock '{block}' in namespace '{namespace}' changed during update; retry"
    )


def _core_memory_agent_id_after_write(
    row: CoreMemoryBlock,
    *,
    block: str,
    content: str,
    namespace: str,
    agent_id: str | None,
    tenant_id: str | None,
    is_admin: bool,
) -> str | None:
    from lantai.cognition.shishi import compute_content_digest, validate_existing_seal

    if not is_admin:
        if tenant_id and row.tenant_id and tenant_id != row.tenant_id:
            raise PermissionError("CoreMemoryBlock belongs to another tenant")
        if row.agent_id and ":sealed:immutable" in str(row.agent_id):
            raise PermissionError(
                f"CoreMemoryBlock '{block}' in namespace '{namespace}' "
                "is sealed in Shishi vault and immutable"
            )
    recorded_digest, immutable = validate_existing_seal(row)
    if recorded_digest is None:
        return agent_id
    suffix = ":sealed:immutable" if immutable else ":sealed"
    new_digest = compute_content_digest(block, content, namespace)
    return f"sha256={new_digest}{suffix}"


def put_core_memory(block: str, content: str, namespace: str = "default", principal=None) -> dict:
    """创建或更新 CoreMemoryBlock（归属随 principal 落列，票 ownership-gaps/04）。

    非 admin 只能改自己的块：定位不到自己的行时**新建自己名下的块**，
    而不是覆写别人的（宁 miss 不越权）。
    """
    if block not in ("identity", "task", "policy"):
        raise ValueError("invalid block")
    # 獬豸（票据 .scratch/xiezhi-injection-guard/01）：核心记忆内容直接进 prompt，
    # 是注入文本的特权位——直写前先过写入侧注入检测
    from lantai.security.injection_guard import assert_no_prompt_injection

    assert_no_prompt_injection(content)
    if principal is None:
        tenant_id, user_id, agent_id = None, "default", None
    else:
        tenant_id = getattr(principal, "tenant_id", None)
        user_id = getattr(principal, "user_id", None) or "default"
        agent_id = getattr(principal, "agent_id", None)
    is_admin = bool(getattr(principal, "is_admin", False)) if principal is not None else False

    with db.get_session() as s:
        stmt = select(CoreMemoryBlock).where(
            CoreMemoryBlock.block == block, CoreMemoryBlock.namespace == namespace
        )
        if not is_admin:
            # 只在自己的行（含未记录归属的老行）里找；找不到 → 自己名下新建
            stmt = stmt.where(
                (CoreMemoryBlock.user_id == user_id) | (CoreMemoryBlock.user_id.is_(None))
            )
        row = s.exec(stmt).first()
        # 票 23：版本号改库端自增——两路并发更新各 +1 都落账（红测 F5b 的
        # 姊妹场景）；content 末写者胜，updated_at/归属补写同语句原子。
        bump_values = {
            "content": content,
            "version": CoreMemoryBlock.version + 1,
            "updated_at": utcnow(),
            "user_id": user_id,
            "tenant_id": tenant_id,
            "agent_id": (
                _core_memory_agent_id_after_write(
                    row,
                    block=block,
                    content=content,
                    namespace=namespace,
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    is_admin=is_admin,
                )
                if row is not None
                else agent_id
            ),
        }
        if row:
            _update_core_memory_row(
                s,
                row,
                bump_values,
                block=block,
                namespace=namespace,
                is_admin=is_admin,
            )
            s.commit()
            s.refresh(row)
        else:
            row = CoreMemoryBlock(
                id=new_id("core"),
                block=block,
                namespace=namespace,
                content=content,
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
            )
            s.add(row)
            try:
                s.commit()
            except IntegrityError:
                # 票 23：并发首写撞 (block, namespace, user_id) 唯一约束
                # （红测 F5a）——败方重读既有行转更新路（末写者胜），不再双插双行。
                s.rollback()
                row = s.exec(stmt).first()
                if row is None:
                    raise
                bump_values["agent_id"] = _core_memory_agent_id_after_write(
                    row,
                    block=block,
                    content=content,
                    namespace=namespace,
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    is_admin=is_admin,
                )
                _update_core_memory_row(
                    s,
                    row,
                    bump_values,
                    block=block,
                    namespace=namespace,
                    is_admin=is_admin,
                )
                s.commit()
            # 两路汇合后统一刷新：提交即过期，不刷新时 SQLModel 的
            # model_dump 走不到惰性加载，返回空 dict（e2e put_core_memory 回归）。
            s.refresh(row)
        return row.model_dump(mode="json")


def build_verbatim_item(
    content: str,
    lane: str,
    tags: list | None = None,
    *,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    user_id: str | None = None,
    tenant_id: str | None = None,
    federation_id: str | None = None,
    agent_id: str | None = None,
    shared_scope: str = "private",
) -> MemoryItem:
    """verbatim 直存项构造（纯函数）：sha256 幂等 key + 固定语义字段。

    身份键过归一缝（票 46 / ADR-0085）：key = sha256(normalize_for_index(content))，
    全角/NFD/零宽变体同归一键，不再分裂双份记忆；正文仍逐字节原样（归一派生键
    ≠ 内容改写）。存量旧口径行（key=原文 sha）由 add_raw_memory /
    _store_imported_memory 双键并查兜底；脏存量行 × 字节不同改写的残余缺口宁
    miss 不脏写（收口需键列迁移，未立项）。

    add_raw_memory 与冷启动导入（services/import_service.py）共用，消除重复
    构造；created_at/updated_at 缺省取 utcnow，updated_at 缺省取 created_at
    （导入路径保留原始时刻）；无偏移输入按项目约定解释为 UTC，带偏移输入
    归一 UTC，确保内存项和 UTCDateTime 绑定参数都满足 aware UTC 契约。

    归属四元组（票 .scratch/ownership-gaps/03）：不传即如实 NULL——宁 miss
    不脏写，不猜归属；但调用方（尤其 HTTP 路由）必须把 principal 传下来，
    否则这条记忆在按属主过滤的检索里永久不可见。
    """
    h = hashlib.sha256(normalize_for_index(content).encode("utf-8")).hexdigest()
    created = ensure_aware(created_at) or utcnow()
    return MemoryItem(
        id=new_id("mem"),
        memory_type="verbatim",
        key=h,
        content=content,
        lane=lane,
        tier=MemoryTier.LONG_TERM,
        confidence=1.0,
        importance=0.5,
        tags=tags or [],
        decay_class="semantic",  # 原文直存衰减慢；procedural 永不衰减过强
        user_id=user_id,
        tenant_id=tenant_id,
        federation_id=federation_id,
        agent_id=agent_id,
        shared_scope=shared_scope or "private",
        valid_from=created,  # 主张自落库起生效（票 08：模型层默认 None，写入点显式声明）
        created_at=created,
        updated_at=ensure_aware(updated_at) or created,
    )


def add_raw_memory(
    req: RawMemoryReq,
    *,
    user_id: str = "default",
    tenant_id: str | None = None,
    federation_id: str | None = None,
    agent_id: str | None = None,
    principal=None,
    attribution: dict | Attribution | None = None,
) -> dict:
    """Record the new invocation even when verbatim dedup reuses an old item."""
    federation_id = federation_id or getattr(principal, "federation_id", None)
    envelope = attribution if attribution is not None else req.attribution
    context = resolve_attribution(req.session_id, envelope)
    event_id = start_ingest_event(
        channel="raw",
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=agent_id or getattr(principal, "agent_id", None),
        session_id=req.session_id,
        attribution=envelope,
    )
    request = req.model_copy(update={"session_id": context["session_id"] or ""})
    with ingest_attempt([event_id]):
        result = _add_raw_memory(
            request,
            user_id=user_id,
            tenant_id=tenant_id,
            federation_id=federation_id,
            agent_id=agent_id,
            principal=principal,
            ingest_event_ids=[event_id],
        )
    return {**result, "ingest_event_id": event_id}


def _add_raw_memory(
    req: RawMemoryReq,
    *,
    user_id: str = "default",
    tenant_id: str | None = None,
    federation_id: str | None = None,
    agent_id: str | None = None,
    principal=None,
    ingest_event_ids: list[str] | None = None,
) -> dict:
    """原文直存（verbatim 记忆）：零 LLM、不走提取/闸门/演化，直接写 MemoryItem。

    幂等：内容 sha256 作 key（票 46：身份键过归一缝 + 存量原文 sha 双键并查），
    重复内容返回已有记忆（不重复索引）。

    归属四元组（票 .scratch/ownership-gaps/03）：此前签名里没有这些参数，
    verbatim 是条数最多的一类（本机真实库 391/635 条），属主恒 NULL 让
    `fts.py:160` 的 `AND m.user_id = ?` 把它们全部滤掉。

    去重补归属（票 `.scratch/readside-gaps/20`）：去重查询此前
    `memory_type + key + status` 三个条件、**不带任何归属过滤**——A 提交
    一段与 B 的 verbatim 内容 sha256 相同的文本（读同一篇公开文档即可构造），
    返回的就是 **B 的** `memory_id`。调用方 `obsidian_service.sync_obsidian_note`
    拿这个 id 去 `s.get(MemoryItem, note_id)`，于是 A 的下一次 sync 会把
    **A 的双链实体从 B 的记忆行连出去**（`links` 边方向是「笔记 → 实体」）。
    所以去重按 `user_id == viewer OR IS NULL` 收窄。

    **NULL 属主判「重复」不判「新建」**：这是本函数唯一需要拍价值观的地方，
    实测支撑——真实库 391 条 verbatim **全部** `user_id` 为 NULL。verbatim 是
    **内容寻址**（sha256 即 id 语义），同一段文本就是同一条记忆，属主只是
    标注、不是身份判据。判「新建」会让每一条既有无主 verbatim 都无法去重，
    同一内容每 sync 一次就多存一份——把内容寻址退化成多份存储。
    """
    # 票 46：身份键过归一缝——新行 key = sha256(归一后文本)；存量旧口径行
    # （key=原文 sha）与脏内容字节级重写经原文 sha 双键并查兜底（ADR-0085）。
    h_norm = hashlib.sha256(normalize_for_index(req.content).encode("utf-8")).hexdigest()
    h_raw = hashlib.sha256(req.content.encode("utf-8")).hexdigest()
    lane = req.lane or settings.RAW_MEMORY_DEFAULT_LANE
    # 獬豸（票据 .scratch/xiezhi-injection-guard/01）：verbatim 原样进 FTS+向量，
    # 是注入文本直达检索面的最短路径——sha256/去重之前先过写入侧注入检测
    from lantai.security.injection_guard import assert_no_prompt_injection

    assert_no_prompt_injection(req.content)
    with db.get_session() as s:
        q = select(MemoryItem).where(
            MemoryItem.memory_type == "verbatim",
            MemoryItem.key.in_([h_norm, h_raw]),
            MemoryItem.status == "active",
        )
        # 去重归属（票 20）：admin / principal=None → 不过滤（worker/MCP 不能空转）；
        # 否则收窄到 `user_id == viewer OR IS NULL`（NULL 老行判重复，见 docstring）。
        if principal is not None and not bool(getattr(principal, "is_admin", False)):
            from lantai.core.acl import viewer_of

            q = q.where(
                (MemoryItem.user_id == viewer_of(principal)) | (MemoryItem.user_id.is_(None))
            )
        existing = s.exec(q).first()
        if existing:
            record_ingest_outcome(
                s,
                event_ids=ingest_event_ids,
                memory_id=existing.id,
                outcome="reinforced",
                reason_code="deduplicated",
            )
            s.commit()
            return {"memory_id": existing.id, "dedup": True, "verbatim": True}
        emb = embed([req.content])[0]
        if agent_id is None and principal is not None:
            agent_id = getattr(principal, "agent_id", None)
        mem = build_verbatim_item(
            req.content,
            lane,
            tags=req.tags,
            user_id=user_id,
            tenant_id=tenant_id,
            federation_id=federation_id,
            agent_id=agent_id,
            shared_scope=getattr(req, "shared_scope", "private") or "private",
        )
        # 来源链（v022 票据 01）：直存也带 session 出身；空则 NULL
        if (getattr(req, "session_id", "") or "").strip():
            mem.session_id = req.session_id.strip()
        s.add(mem)
        try:
            s.flush()
        except IntegrityError:
            # 票 24 子项 2：并发同文撞 (memory_type, key, user_id) 部分唯一索引
            # ——败方回滚重读收敛到胜者那行（幂等回执形状与串行去重命中一致），
            # 不再两行 verbatim + 双份向量/FTS，也不再 500。重读按原口径
            # （owner 收窄 + status='active'）：胜者行必 active，恒可寻址；
            # 寻址不到说明出现了超出索引口径的真异常，如实上抛不吞。
            s.rollback()
            existing = s.exec(q).first()
            if existing is None:
                raise
            record_ingest_outcome(
                s,
                event_ids=ingest_event_ids,
                memory_id=existing.id,
                outcome="reinforced",
                reason_code="deduplicated",
            )
            s.commit()
            return {"memory_id": existing.id, "dedup": True, "verbatim": True}
        index_memory_item(
            mem.id,
            emb,
            {
                "key": mem.key,
                "memory_type": mem.memory_type,
                "lane": getattr(mem, "lane", "general") or "general",
                "domain": getattr(mem, "domain", "user") or "user",
                "shared_scope": getattr(mem, "shared_scope", "private") or "private",
                "tenant_id": getattr(mem, "tenant_id", "") or "",
                "federation_id": getattr(mem, "federation_id", "") or "",
                "user_id": getattr(mem, "user_id", "") or "",
                "session_id": getattr(mem, "session_id", "") or "",
                "agent_id": getattr(mem, "agent_id", "") or "",
            },
        )
        sync_fts(s, mem.id, mem.content)
        s.add(
            Evidence(
                id=new_id("ev"),
                tenant_id=mem.tenant_id,
                user_id=mem.user_id,
                agent_id=mem.agent_id,
                session_id=mem.session_id,
                evidence_type="verbatim_ingest",
                source_memory_id=mem.id,
                content=mem.content,
                reliability=1.0,
                independence=1.0,
                provenance={"source": "raw_add", "lane": lane},
                created_at=utcnow(),
            )
        )
        record_ingest_outcome(s, event_ids=ingest_event_ids, memory_id=mem.id, outcome="created")
        s.commit()
        return {"memory_id": mem.id, "dedup": False, "verbatim": True}


def build_memories_page(
    session,
    lane: str = "",
    principal=None,
    status: str = "",
    decay_class: str = "",
    memory_type: str = "",
    limit: int = 50,
    offset: int = 0,
    content_max: int = 160,
) -> dict:
    """档案浏览（VAULT，Ticket 06）：只读分页 + 过滤，updated_at 新→旧。

    纯函数：给定 session 直查，不打开会话（测试可直接传真实临时 session）。
    content 按 content_max 截断（超出加省略号），避免列表页拖全文。
    """
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1,100]")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if content_max < 0:
        raise ValueError("content_max must be >= 0")

    from sqlmodel import func

    conds = []
    if lane:
        conds.append(MemoryItem.lane == lane)
    if status:
        conds.append(MemoryItem.status == status)
    if decay_class:
        conds.append(MemoryItem.decay_class == decay_class)
    if memory_type:
        conds.append(MemoryItem.memory_type == memory_type)

    # 归属·无身份（票 `.scratch/mcp-identity-gaps/02` 续）：`principal=None`
    # 时**此前一个归属条件都不加**——整个块挂在下面的 `if principal:` 里，
    # 同文件 :752 那段精心写的 `viewer_of` 收敛 + `OR IS NULL` 整段不可达。
    # MCP `mem_recent` 的宿主不透传 `user_id` 时正是 None
    # （`mcp.py:132` 的 `_principal_from_params` 返回 None），于是一次调用
    # 拿走全库记忆正文。实测（`.scratch/mcp-identity-gaps/
    # probe_02c_three_way.py`）：None → 4 条（含 B 的私有记忆正文），
    # user-A → 2 条，user-B → 2 条。
    #
    # 收敛到 `"default"` 而不是一律拒，也不是保持全表：
    # · 保持全表 = 上面那个洞，不修；
    # · 一律拒 = MCP 客户端（普遍不传 user_id）的 `mem_recent` 全部空转；
    # · 收敛到 default = 与同文件 :503/:532/:644 三处、`cognitive_context`、
    #   `candidates_pending`、`build_overview` 同一口径（那些实测都是
    #   None → default），不新造第四种。
    # 真实库唯一非空属主就是 `default`，单人部署收敛后照见自己的全部历史。
    #
    # **只改 None 这一种形态**，显式 principal 与 admin 逐字不动：
    # admin 走 HTTP 时是 `user_id="api_key", role="admin"`
    # （`auth.py:168`），本来就落进下面的 user 分支被收窄；admin 带
    # `user_id=None` 时则靠下面的 user 判空**意外**绕过收窄。两种形态行为
    # 不同是既存事实，统一它属于另一处改动（已另开票），本票不夹带——
    # 按 01b 教训分开提交、分开验证。
    if principal is None:
        from lantai.core.acl import viewer_of

        conds.append((MemoryItem.user_id == viewer_of(None)) | (MemoryItem.user_id.is_(None)))

    if principal:
        # 归属·admin（票 `.scratch/mcp-identity-gaps/08`）：admin 一律不加
        # user 归属过滤，与同文件 :73（`_kaogong_scope`）/ :498
        # （`get_core_memory`）/ :523（`put_core_memory`）/ :640
        # （`find_duplicate_verbatim`）四处形状逐字一致——那四处都显式
        # `is_admin` → 不加 scope，只有本站靠在 `user_id` 上判空"意外"放过了
        # `user_id=None` 的 admin，`user_id="api_key"` 的 admin（`auth.py:168`
        # HTTP 环境变量 API key 的真形态）则被收窄到 `user_id=='api_key'
        # OR IS NULL`——真实库没有这个属主的行，**档案页基本空白**，
        # 排查"这条记忆去哪了"会得到错误结论。
        # 实测（`.scratch/mcp-identity-gaps/probe_08_admin_two_forms.py`，修前）：
        #   user_id='api_key' → total=1（只剩 NULL 老行）
        #   user_id=None      → total=3
        # **只统一 user_id 这一处**（两种形态差异的唯一来源）：tenant /
        # session / agent / allowed_lanes 是调用方显式传的收窄条件，不属
        # 身份差异；顺带放开会把「admin 全表」扩大成「admin 无条件」，
        # 那是另一个决定，不夹带在本票。
        is_admin = bool(getattr(principal, "is_admin", False))
        if getattr(principal, "tenant_id", None):
            conds.append(MemoryItem.tenant_id == principal.tenant_id)
        if getattr(principal, "user_id", None) and not is_admin:
            # 归属（票 .scratch/mcp-identity-gaps/03）：补 `OR IS NULL`，
            # 与同文件 :503/:532/:644 三处口径逐字一致。此前这里是裸
            # `== principal.user_id`——NULL 属主老行（v022 之前写入没有
            # 属主概念，真实库 650 行里 629 行）对 DEV MODE 与任何显式
            # 属主用户**全部不可见**，单用户部署的 VAULT 档案页基本空白。
            # 实测：修前 DEV MODE 只见 3/650，修后 632/650。
            #
            # `OR IS NULL` 不是"放开隔离"：B 的行仍然不可见（老行人人可读，
            # 他人新行不可读），测试 `test_explicit_owner_sees_null_rows_but_not_others`
            # 专门锁这条，防"把条件整个删掉"的变异。
            #
            # 用 `acl.viewer_of` 收敛而非直接取 `principal.user_id`：前者对
            # 空 user_id 回落到 "default"，与 DEV MODE 同值，不新造默认属主。
            from lantai.core.acl import viewer_of

            viewer = viewer_of(principal)
            conds.append((MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None)))
        if getattr(principal, "session_id", None):
            conds.append(MemoryItem.session_id == principal.session_id)
        if getattr(principal, "agent_id", None):
            conds.append(MemoryItem.agent_id == principal.agent_id)
        if getattr(principal, "allowed_lanes", None) is not None:
            from sqlmodel import col

            conds.append(col(MemoryItem.lane).in_(principal.allowed_lanes))

    total = session.exec(select(func.count()).select_from(MemoryItem).where(*conds)).one()
    rows = session.exec(
        select(MemoryItem)
        .where(*conds)
        .order_by(MemoryItem.updated_at.desc(), MemoryItem.id.asc())
        .offset(offset)
        .limit(limit)
    ).all()

    def _row(m: MemoryItem) -> dict:
        content = m.content
        truncated = False
        if len(content) > content_max:
            content, truncated = content[:content_max], True
        return {
            "id": m.id,
            "memory_type": m.memory_type,
            "lane": m.lane,
            # 归属标识（票 .scratch/ownership-gaps/01）：让调用方能自查这条
            # 是不是自己的——此前列表页看不出归属，越权与否只能靠猜。
            "user_id": m.user_id,
            "tenant_id": m.tenant_id,
            "status": m.status,
            "tier": m.tier,
            "decay_class": m.decay_class,
            "decay_score": m.decay_score,
            "use_count": m.use_count,
            "scene_id": m.scene_id,
            "created_at": iso_utc(m.created_at) or None,
            "updated_at": iso_utc(m.updated_at) or None,
            "content": content + ("…" if truncated else ""),
        }

    return {
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "memories": [_row(m) for m in rows],
    }


def list_memories(
    lane: str = "",
    principal=None,
    status: str = "",
    decay_class: str = "",
    memory_type: str = "",
    limit: int = 50,
    offset: int = 0,
    content_max: int = 160,
) -> dict:
    """打开默认会话执行档案浏览（只读）。"""
    with db.get_session() as s:
        return build_memories_page(
            s,
            lane=lane,
            status=status,
            decay_class=decay_class,
            memory_type=memory_type,
            limit=limit,
            offset=offset,
            content_max=content_max,
            principal=principal,
        )
