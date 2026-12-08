from fastapi import HTTPException

from lantai.core.ids import new_id
from lantai.core.time import utcnow
from lantai.models.tables import MemoryItem, MemoryUsageFeedback
from lantai.storage import db
from lantai.storage.cas import atomic_update


def record_feedback(
    memory_id: str,
    query: str,
    helped: bool | None,
    user_accepted: bool | None,
    hallucination_risk: float,
    principal=None,
) -> dict:
    """登记检索反馈并回写记忆权重。

    归属（票 .scratch/readside-gaps/13）：此前只按 id 取行、一个身份都不取——
    任何持 key 者都能刷别人的 `use_count` / `helpful_count` / `importance`，
    而这三个字段正是考功与遗忘的**输入**（改它们等于间接操控别人的演化结果）。
    校验复用 `acl.ensure_can_delete` 单一真源（同票 04/06/11 写侧范式）。

    `principal=None`（worker/CLI/scheduler）保持全表，与已修各票逐字一致。
    """
    with db.get_session() as s:
        mem = s.get(MemoryItem, memory_id)
        if not mem:
            return {"ok": False}
        if principal is not None:
            from lantai.core.acl import ensure_can_delete

            try:
                ensure_can_delete(
                    principal,
                    resource_user_id=mem.user_id,
                    resource_tenant_id=mem.tenant_id,
                    lane=mem.lane,
                )
            except HTTPException as exc:
                # service 契约是 dict（被 worker/eval/MCP 多处消费，形状不能动），
                # 403 语义在路由边界由 _ok_or_raise 翻译；这里只报「不允许」。
                return {"ok": False, "reason": f"forbidden: {exc.detail}"}
        is_omitted = helped is None and user_accepted is None
        delta = (
            0.0
            if is_omitted
            else (0.1 if helped else -0.05)
            + (0.1 if user_accepted else 0)
            - 0.2 * hallucination_risk
        )
        now = utcnow()
        # 票 23：计数器改单语句原子 UPDATE——SQL 表达式（use_count+1 /
        # min(1.0, max(0.0, importance+:delta))）由 SQLite 对当前已提交值求值，
        # 并发反馈各 +1 都落库；ORM 快照 RMW 会把另一路的计数整批吃掉
        # （tests/test_counter_rmw_lost_updates.py F1 红测）。
        if not is_omitted:
            atomic_update(
                s,
                MemoryItem,
                memory_id,
                values={
                    "use_count": func.coalesce(MemoryItem.use_count, 0) + 1,
                    "helpful_count": func.coalesce(MemoryItem.helpful_count, 0) + int(bool(helped)),
                    "importance": func.min(1.0, func.max(0.0, MemoryItem.importance + delta)),
                    "last_used_at": now,
                },
            )
        s.refresh(mem)  # 返回值与账面读最新值（sync=False 下 ORM 属性是旧快照）
        fb = MemoryUsageFeedback(
            id=new_id("fb"),
            memory_id=memory_id,
            query=query,
            used=not is_omitted,
            helped=bool(helped),
            user_accepted=bool(user_accepted),
            hallucination_risk=hallucination_risk,
            score_delta=delta,
        )
        s.add(fb)

        # 闭环：当用户明确拒绝、未帮助或存在高幻觉风险时，生成 ActionOutcome 与 FailureRecord
        if not is_omitted and (
            helped is False or user_accepted is False or hallucination_risk >= 0.5
        ):
            from lantai.models.tables import ActionOutcome, FailureRecord

            act_id = new_id("out")
            action_out = ActionOutcome(
                id=act_id,
                task_id=query[:100] or "retrieval_feedback",
                action_type="retrieval_response",
                action_summary=f"Query: {query[:120]} -> Memory: {mem.content[:120]}",
                success=False,
                score=max(0.0, 0.5 + delta),
                side_effects=["retrieval_rejected_or_hallucinated"],
                feedback={
                    "query": query,
                    "helped": helped,
                    "user_accepted": user_accepted,
                    "hallucination_risk": hallucination_risk,
                },
                created_at=utcnow(),
            )
            s.add(action_out)

            fail_rec = FailureRecord(
                id=new_id("fail"),
                # 归属（票 61）：出生即回填——principal 与被反馈记忆同行
                # （ensure_can_delete 已校验 principal 有权反馈该记忆），
                # 反馈人是失败记录的天然属主。principal=None（worker/CLI）
                # 留 NULL 系统态——与 _stamp_owner 内部调用口径一致。
                tenant_id=getattr(principal, "tenant_id", None) if principal else None,
                user_id=((getattr(principal, "user_id", None) or "default") if principal else None),
                task=query[:100] or "retrieval_task",
                action="recall_memory",
                expected="helpful and truthful recall",
                actual=f"Rejected by user or hallucination risk {hallucination_risk:.2f}",
                cause=f"Memory {mem.id} provided insufficient or conflicting facts",
                lesson=f"Review and verify memory [{mem.key or mem.id}]: {mem.content[:80]}",
                severity=max(0.4, hallucination_risk),
                recurrence_count=1,
                source_ids=[mem.id, fb.id, act_id],
                created_at=utcnow(),
            )
            s.add(fail_rec)

        s.commit()
        return {"ok": True, "importance": mem.importance}


# ── 反思/蒸馏（spec: docs/plans/reflection-module-spec.md）─────────────
from datetime import UTC, timedelta

from sqlmodel import func, select

from lantai.core.logger import logger
from lantai.core.scheduler import record_run
from lantai.core.settings import settings
from lantai.llm.client import chat_json
from lantai.llm.prompts import REFLECT_CURATOR_SYS, REFLECT_REJECTER_SYS
from lantai.models.enums import ProposalStatus
from lantai.models.tables import ConflictEvent, MemoryEdge, MemoryProposal
from lantai.services.prompt_service import get_prompt

_VALID_TYPES = {"add", "update", "merge", "deprecate"}


def _as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _cand(mem: MemoryItem, signal: str, extra: dict | None = None) -> dict:
    c = {
        "memory_id": mem.id,
        "key": mem.key,
        "content": mem.content,
        "lane": mem.lane,
        "importance": mem.importance,
        "signal": signal,
    }
    if extra:
        c.update(extra)
    return c


def _reflect_scope(principal):
    """反思扫描的归属条件（票 .scratch/readside-gaps/14；None 口径见票
    `.scratch/mcp-identity-gaps/06`）。

    非 admin：`user_id == viewer OR IS NULL`，口径与票 12 的
    `_consolidation_scope` / `_kaogong_scope` 逐字一致。

    NULL 口径同票 03/04/06/09/10：真实库 615 行 `user_id IS NULL` 的
    memoryitem，判「不可见」会让单人部署下的反思整体空转。NULL 是
    「未记录」不是「属于所有人」。

    **`principal=None` 收敛到 `"default"`，不再返回 None**（票 06）：
    旧 docstring 声称 None 是"scheduler 定时任务保持全表"，但 MCP 入口的
    None 语义是「宿主没透传身份」——`handle_reflect_run`
    （`mcp.py:795`）正是这么调的，于是无身份调用把全库记忆正文扫进候选集、
    拼进 curator prompt 发往外部 LLM（探针实测：`principal=None` 时
    `batch_total=1` 且候选带 B 的正文，`principal=user-A` 时 0）。

    定时反思**确有** worker 调用方（`scheduler.py:233,326` 与
    `worker_operation_service.py:25`，与票 04/05 不同），所以不能简单砍掉
    全表口径——改为显式系统身份：`acl.SYSTEM_VIEWER`（`"__system__"`）。
    """
    from lantai.core.acl import SYSTEM_VIEWER
    from lantai.services.work_item_service import _viewer_of

    if bool(getattr(principal, "is_admin", False)):
        return None
    viewer = _viewer_of(principal)
    if viewer == SYSTEM_VIEWER:
        return None
    return (MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None))


def _reflect_owns(mem, principal) -> bool:
    """行级归属判定（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）。

    口径同 `memory_service._owns`：`session.get` 按主键直读，**绕开一切 SQL
    层 scope**（票 14 的 rejecter 就是这么漏的）——所以 `propose_from_reflection`
    的 evidence 走了 `id.in_` + scope，这里 target 仍要单独判一次。

    NULL 属主判「不可见」会让单人部署下的反思整体空转，故放行；
    admin / `principal=None` 全权。
    """
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return True
    from lantai.services.work_item_service import _viewer_of

    return (mem.user_id or None) in (None, _viewer_of(principal))


def health_scan(session, principal=None) -> dict:
    """健康扫描：问题驱动反思输入（零 LLM，纯 SQL）。

    归属（票 .scratch/readside-gaps/14）：此前三处扫描全表、一个身份都
    不取——A 触发一次反思，B 的记忆正文就被拼进 `_curate` 的 user prompt
    发往外部 LLM。`wrap_as_data` 的围栏只防注入不防归属，所以这里必须
    收窄候选集本身。

    规则 R1-R3 默认开（superseded 残留 / 过期时间窗 / open 冲突账本），
    R4/R5 受 REFLECT_STALE_SCAN_ENABLED 控制（低帮助率 / 低价值陈旧）。
    返回 {"snapshot": {...}, "candidates": [...]}（候选截断到 REFLECT_MAX_BATCH）。
    """
    now = utcnow()
    superseded_by: dict[str, str] = {}
    for e in session.exec(select(MemoryEdge).where(MemoryEdge.relation == "supersedes")).all():
        superseded_by.setdefault(e.target_memory_id, e.source_memory_id)

    scope = _reflect_scope(principal)
    from lantai.services.work_item_service import _viewer_of

    viewer = None if scope is None else _viewer_of(principal)
    q = select(MemoryItem).where(MemoryItem.status == "active")
    if scope is not None:
        q = q.where(scope)
    candidates: list[dict] = []
    for m in session.exec(q).all():
        if m.id in superseded_by:
            candidates.append(_cand(m, "superseded", {"superseded_by": superseded_by[m.id]}))
            continue
        vt = _as_utc(m.valid_to)
        if vt is not None and vt < now and m.decay_class != "procedural":
            candidates.append(_cand(m, "expired"))
            continue
        if settings.REFLECT_STALE_SCAN_ENABLED:
            if (
                m.use_count >= settings.REFLECT_MIN_USE_COUNT
                and m.helpful_count / m.use_count <= settings.REFLECT_LOW_HELPFUL_RATIO
            ):
                candidates.append(_cand(m, "low_helpful"))
                continue
            last = _as_utc(m.last_used_at or m.created_at)
            age_days = max(0.0, (now - last).total_seconds() / 86400.0)
            if (
                age_days >= settings.REFLECT_STALE_AGE_DAYS
                and m.use_count == 0
                and m.importance < settings.REFLECT_STALE_IMPORTANCE
                and m.decay_class != "procedural"
            ):
                candidates.append(_cand(m, "stale_low_value"))

    for ev in session.exec(select(ConflictEvent).where(ConflictEvent.status == "open")).all():
        m = session.get(MemoryItem, ev.memory_id)
        # `session.get` 走主键直读，绕开上面的 scope——open 冲突账本会
        # 指向任何人的记忆，这里必须补一次归属判定（宁 miss 不脏写）。
        # scope 非 None 时 viewer 一定已算出（`_reflect_scope` 的两条
        # 早退路径都返回 None），故这里不必重复判 admin。
        if (
            m
            and m.status == "active"
            and (scope is None or m.user_id == viewer or m.user_id is None)
        ):
            candidates.append(
                _cand(m, "open_conflict", {"conflict_event_id": ev.id, "detail": ev.detail})
            )

    seen: set[str] = set()
    batch: list[dict] = []
    for cand in candidates:
        if cand["memory_id"] in seen:
            continue
        seen.add(cand["memory_id"])
        batch.append(cand)
        if len(batch) >= settings.REFLECT_MAX_BATCH:
            break

    def _count(signal: str) -> int:
        return sum(1 for c in candidates if c["signal"] == signal)

    snapshot = {
        "superseded_active": _count("superseded"),
        "expired_active": _count("expired"),
        "open_conflicts": _count("open_conflict"),
        "low_helpful": _count("low_helpful"),
        "stale_low_value": _count("stale_low_value"),
        "batch_total": len(batch),
    }
    return {"snapshot": snapshot, "candidates": batch}


def _importance_waterline(session, principal=None) -> float:
    """近窗口新增记忆 importance 累加（水位触发；无持久化时间戳，近似实现）。

    SQL 聚合下推（票 `.scratch/review-fixes-2026-10/07`）：SUM + 窗口过滤在库端
    一行完成，不再全表物化 ORM 行。口径与旧逐行实现逐字一致——不筛 status
    （旧实现就不过滤）、`created_at IS NULL` 行不计（NULL 比较不为真）；
    写法同 digest_worker 的水位查询（`func.coalesce(func.sum(...), 0.0)`）。
    """
    now = utcnow()
    start = now - timedelta(days=settings.REFLECT_IMPORTANCE_WINDOW_DAYS)
    q = select(func.coalesce(func.sum(MemoryItem.importance), 0.0)).where(
        MemoryItem.created_at >= start
    )
    scope = _reflect_scope(principal)
    if scope is not None:
        q = q.where(scope)
    return float(session.exec(q).one())


def _curate(candidates: list[dict], related_texts: str) -> dict:
    """阶段 1：curator 蒸馏提案（strict JSON；异常降级为空，宁 miss）。"""
    if not candidates:
        return {"proposals": []}
    from lantai.llm.fence import wrap_as_data

    batch_text = "\n".join(
        f"- [{c['memory_id']}] lane={c['lane']} importance={c['importance']:.2f} "
        f"signal={c['signal']} {c['key']}: "
        f"{wrap_as_data(str(c['content'])[:200], item_id=c['memory_id'])}"
        for c in candidates
    )
    user = (
        f"FLAGGED MEMORIES:\n{batch_text}\n\n"
        f"RELATED EXISTING MEMORIES:\n"
        f"{wrap_as_data(related_texts) if related_texts else '(none)'}"
    )
    try:
        return chat_json(get_prompt("REFLECT_CURATOR_SYS", REFLECT_CURATOR_SYS), user)
    except Exception:
        return {"proposals": [], "curate_failed": True}


def _reject(prop: MemoryProposal, evidence_texts: str) -> dict:
    """阶段 2：rejecter 复核（防幻觉蒸馏；异常按不通过处理，宁 miss）。"""
    if not evidence_texts.strip():
        return {"accept": False, "risk": "high", "reason": "no evidence text"}
    from lantai.llm.fence import wrap_as_data

    patch = prop.proposed_patch or {}
    user = (
        f"PROPOSAL:\ntype={prop.proposal_type} "
        f"target={prop.target_memory_id}\n"
        f"content={wrap_as_data(str(patch.get('content', '')))}\n"
        f"reason={prop.reason}\n\nEVIDENCE:\n{wrap_as_data(evidence_texts)}"
    )
    try:
        return chat_json(get_prompt("REFLECT_REJECTER_SYS", REFLECT_REJECTER_SYS), user)
    except Exception:
        return {
            "accept": False,
            "risk": "high",
            "reason": "rejecter unavailable",
            "unavailable": True,
        }


def propose_from_reflection(
    session, candidates: list[dict], curated: dict, principal=None
) -> list[MemoryProposal]:
    """curator 输出 → MemoryProposal（证据存在性校验 + 置信过滤）。

    证据校验：evidence_ids 必须指向库中真实存在的 MemoryItem（防编造 id）；
    update/merge/deprecate 必须携带证据（宁 miss）；add 允许无证据。
    返回已 refresh 的提案列表（脱离 session 后可安全读取）。

    归属（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）：「存在」不等于
    「属于当前主体」。curator 的 evidence_ids 与 target_memory_id 都是
    **LLM 输出即不可信输入**，回一个别人的记忆 id，这条 id 就进了提案的
    evidence_ids——apply 时它会被归档 + 从 FTS 与向量库除名（无 undo）。
    故存在性校验同时校验归属：别人的 id 一律不取进提案（宁 miss 不脏写，
    不改成指向别处）。口径同票 12 的 `_reflect_scope`（admin / None 不过滤）。
    """
    props: list[MemoryProposal] = []
    for p in curated.get("proposals", []):
        ptype = p.get("proposal_type", "")
        if ptype not in _VALID_TYPES:
            continue
        conf = float(p.get("confidence", 0.0))
        if conf < settings.REFLECT_MIN_CONFIDENCE:
            continue
        # 归属过滤：一次 SQL 查全部 evidence，别人的 id 不进提案。
        # 用 `id.in_(...)` + scope 而不是逐条 `session.get` 后判——后者正是
        # 票 14 踩过两次的盲区（主键直读绕开 SQL 层 scope）。
        evidence = []
        raw_evidence = [e for e in (p.get("evidence_ids") or []) if e]
        if raw_evidence:
            eq = select(MemoryItem).where(MemoryItem.id.in_(raw_evidence))
            scope = _reflect_scope(principal)
            if scope is not None:
                eq = eq.where(scope)
            evidence = [m.id for m in session.exec(eq).all()]
        if ptype != "add" and not evidence:
            continue
        target = p.get("target_memory_id") or ""
        target_mem = None
        if ptype in ("update", "merge", "deprecate"):
            if not target:
                continue
            target_mem = session.get(MemoryItem, target)
            if not target_mem or target_mem.status != "active":
                continue
            # 归属：target 指向别人的记忆即整条丢弃（宁 miss 不脏写）。
            # add 分支的 target 不寻址，故不判（其 evidence 已在上方过滤）。
            if ptype != "add" and not _reflect_owns(target_mem, principal):
                continue
            target = target_mem.id
        content = p.get("new_content", "")
        prop = MemoryProposal(
            id=new_id("prop"),
            proposal_type=ptype,
            target_memory_id=target or None,
            candidate_id=None,
            evidence_ids=evidence,
            reason=p.get("reason", ""),
            proposed_patch={
                "memory_type": p.get("memory_type", "semantic"),
                "key": (target_mem.key if target_mem else content[:60]),
                "content": content,
                "lane": p.get("lane")
                or (candidates[0]["lane"] if candidates else settings.DEFAULT_LANE),
            },
            confidence=conf,
            conflict_ids=[],
            status=ProposalStatus.PENDING,
            # 唯一来源标识（ADR/校准口径）：digest 反思统计按 decided_by='reflect'
            # 过滤；evolve 自动路径为 'auto'、autodream 为 'autodream'（勿混）
            decided_by="reflect",
        )
        session.add(prop)
        props.append(prop)
    session.commit()
    for p in props:
        session.refresh(p)
    return props


_REFLECT_RUN_SOURCES = frozenset({"scheduled", "manual", "unknown"})


def _record_reflect_run(run_at=None, **fields) -> None:
    """反思运行结论落库（reflect_run 表；失败不阻断运行，宁 miss 不静默）。"""
    try:
        from lantai.models.tables import ReflectRun

        with db.get_session() as s:
            s.add(ReflectRun(id=new_id("run"), run_at=run_at or utcnow(), **fields))
            s.commit()
    except Exception as exc:
        logger.warning("reflect_run 落库失败（审计留痕不静默）: %s", exc, exc_info=True)


def _safe_waterline(principal=None) -> float:
    """异常路径尽力补水位（读取失败不阻断留痕，宁 miss 不静默）。"""
    try:
        with db.get_session() as s:
            return round(_importance_waterline(s, principal=principal), 2)
    except Exception:
        return 0.0


def run_reflect_once(source: str = "unknown", principal=None) -> dict:
    """反思主入口（异常留痕后原样抛出，供调度器日志/下轮重试）。

    归属（票 .scratch/readside-gaps/14）：`principal` 是**可选**形参——
    scheduler / worker 不传（保持全表，见 `_reflect_scope` 口径注释），
    REST / MCP 入口传（按 `user_id` 收窄）。默认 None 保证所有既有内部
    调用方行为逐字不变。
    """
    if source not in _REFLECT_RUN_SOURCES:
        raise ValueError(f"invalid reflect run source: {source}")
    try:
        return _run_reflect_once(source=source, principal=principal)
    except Exception as exc:
        _record_reflect_run(
            source=source,
            waterline=_safe_waterline(principal=principal),
            error=str(exc),
        )
        raise


def _run_reflect_once(source: str, principal=None) -> dict:
    """反思主入口：健康扫描 →（水位触发新记忆蒸馏）→ curator → 提案 → 裁决。

    自动应用（需 REFLECT_AUTO_APPLY=True，默认 False）：confidence >=
    REFLECT_AUTO_APPLY_CONF 且 rejecter risk=low；开关关闭时一律 pending。
    risk=medium 强制 pending；accept=false / risk=high 丢弃（宁 miss）。
    ADR-0050 决策 7a：默认关——后台合成产物不自动生效，人工闸门不被绕过。
    返回统计 + 健康快照前后对比（自证）。

    归属（票 .scratch/readside-gaps/14）：**四处**扫描（候选集 / related /
    theme 触发 / rejecter 的 evidence_ids）必须同批过 scope。只收窄候选集
    是不够的——后三处都是独立路径，漏一处 B 的正文仍会经它们进提示词。
    其中 evidence_ids 来自 LLM 输出、是**攻击者可控字段**，curator 回一个
    别人的记忆 id 就能把那条正文送出去，故改成 `id.in_(...)` + scope 查询，
    不再按主键 `session.get` 直读（那是归属盲区）。
    """
    with db.get_session() as s:
        scan = health_scan(s, principal=principal)
        waterline = _importance_waterline(s, principal=principal)
        # 票 `.scratch/review-fixes-2026-10/07`：related 只为拼 prompt 前 20 条，
        # limit 下推免全表加载（scope 条件先于 limit 生效，越权行不会因截断混入；
        # 无 ORDER BY 的自然序与旧版 `related[:20]` 一致，prompt 逐字不变）。
        q = select(MemoryItem).where(MemoryItem.status == "active").limit(20)
        scope = _reflect_scope(principal)
        if scope is not None:
            q = q.where(scope)
        related = s.exec(q).all()
        related_texts = "\n".join(f"- ({m.memory_type}) {m.key}: {m.content}" for m in related)

    candidates = scan["candidates"]
    theme_triggered = waterline >= settings.REFLECT_IMPORTANCE_POOL
    if not candidates and not theme_triggered:
        record_run("reflect")
        _record_reflect_run(source=source, waterline=round(waterline, 2), skipped="idle")
        return {
            "ok": True,
            "skipped": "idle",
            "health": scan["snapshot"],
            "waterline": round(waterline, 2),
        }

    if theme_triggered:
        start = utcnow() - timedelta(days=settings.REFLECT_IMPORTANCE_WINDOW_DAYS)
        with db.get_session() as s:
            # 窗口下推 SQL（2026-11-24 优化）：修前无条件全表物化再在 Python 里
            # 判 `created_at < start`——「窗口内新增」的查询只要窗口内的行。
            # NULL `created_at` 两版都排除（SQL 比较对 NULL 不为真），口径不变。
            tq = select(MemoryItem).where(MemoryItem.created_at >= start)
            if scope is not None:
                tq = tq.where(scope)
            # 成员判定改用集合：修前对每行扫一遍候选列表（O(N×batch)）。
            seen_ids = {c["memory_id"] for c in candidates}
            for m in s.exec(tq).all():
                if m.id in seen_ids:
                    continue
                candidates.append(_cand(m, "new_theme"))
                seen_ids.add(m.id)
                if len(candidates) >= settings.REFLECT_MAX_BATCH:
                    break

    curated = _curate(candidates, related_texts)
    with db.get_session() as s:
        props = propose_from_reflection(s, candidates, curated, principal=principal)

    cand_by_id = {c["memory_id"]: c for c in candidates}
    auto_applied = pending = discarded = rejecter_failed = 0
    for prop in props:
        with db.get_session() as s:
            # 归属（票 14，第四条扫描路径）：`prop.evidence_ids` 来自 LLM 输出，
            # 是**攻击者可控字段**——curator 只要回一个别人的记忆 id，这条正文
            # 就被拼进 rejecter 的提示词送出去。候选集收窄管不到这里，
            # 必须同样过 scope（宁 miss 不脏写：越权证据直接不取，
            # rejecter 拿到空文本会按 no evidence text 判 high 风险丢弃）。
            eq = select(MemoryItem).where(MemoryItem.id.in_(prop.evidence_ids))
            if scope is not None:
                eq = eq.where(scope)
            evidence_texts = "\n".join(m.content for m in s.exec(eq).all())
        verdict = _reject(prop, evidence_texts)
        if verdict.get("unavailable"):
            rejecter_failed += 1
        if not verdict.get("accept") or verdict.get("risk") == "high":
            with db.get_session() as s:
                p = s.get(MemoryProposal, prop.id)
                p.status = ProposalStatus.REJECTED
                p.decision_reason = str(verdict.get("reason", ""))
                s.add(p)
                s.commit()
            discarded += 1
            continue
        if (
            settings.REFLECT_AUTO_APPLY
            and prop.confidence >= settings.REFLECT_AUTO_APPLY_CONF
            and verdict.get("risk") == "low"
        ):
            from lantai.evolution.promoter import apply_proposal

            res = apply_proposal(prop.id, principal=principal)
            if res.get("ok"):
                auto_applied += 1
                src = cand_by_id.get(prop.target_memory_id)
                if src and src.get("conflict_event_id"):
                    try:
                        from lantai.services.conflict_service import resolve_conflict_event

                        resolve_conflict_event(
                            src["conflict_event_id"], "resolved", "reflection proposal applied"
                        )
                    except Exception:
                        pass
        else:
            pending += 1  # 保持 pending，进 /proposals 待审

    with db.get_session() as s:
        scan_after = health_scan(s, principal=principal)

    record_run("reflect")
    _record_reflect_run(
        source=source,
        waterline=round(waterline, 2),
        health_before=scan["snapshot"],
        health_after=scan_after["snapshot"],
        proposals_created=len(props),
        auto_applied=auto_applied,
        pending=pending,
        discarded=discarded,
        curate_failed=bool(curated.get("curate_failed")),
        rejecter_failed=rejecter_failed,
    )
    return {
        "ok": True,
        "skipped": False,
        "health_before": scan["snapshot"],
        "health_after": scan_after["snapshot"],
        "proposals_created": len(props),
        "auto_applied": auto_applied,
        "pending": pending,
        "discarded": discarded,
        "rejecter_failed": rejecter_failed,
        "waterline": round(waterline, 2),
    }
