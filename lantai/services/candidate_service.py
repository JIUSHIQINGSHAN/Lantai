"""候选可见队列 service 层（Ticket 02）

语义：被闸门拒绝的候选不再静默丢弃——进待审队列（pending_review），
由用户 list/review 裁决；超龄（CANDIDATE_TTL_DAYS）自动归档为 rejected。
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlmodel import select

from lantai.core.settings import settings
from lantai.core.time import iso_utc, utcnow
from lantai.models.tables import MemoryCandidate
from lantai.observability.ingest_events import record_ingest_outcome
from lantai.storage import db
from lantai.storage.cas import atomic_update, cas_update


def enqueue_rejected(candidate_id: str) -> None:
    """reject 候选入待审队列：pending_review + review_due_at = now + TTL。

    幂等：已 pending_review / 已归档 / 不存在时不重复操作。
    """
    with db.get_session() as s:
        c = s.get(MemoryCandidate, candidate_id)
        if not enqueue_rejected_in_session(s, c):
            return
        s.commit()


def enqueue_rejected_in_session(
    session, candidate: MemoryCandidate | None, *, event_ids: list[str] | None = None
) -> bool:
    """Move one candidate to pending review without leaving the caller's transaction."""
    if not candidate or candidate.status in ("pending_review", "rejected", "gated"):
        return False
    candidate.status = "pending_review"
    candidate.review_due_at = utcnow() + timedelta(days=settings.CANDIDATE_TTL_DAYS)
    session.add(candidate)
    record_ingest_outcome(
        session,
        event_ids=event_ids,
        candidate_id=candidate.id,
        outcome="pending",
        reason_code="candidate_pending",
    )
    return True


def _viewer_of(principal) -> str:
    """读侧收敛到的 user_id（票 .scratch/readside-gaps/02）。

    口径同 `memory_service.get_core_memory` / `work_item_service._viewer_of`：
    `principal=None`（内部 CLI/worker/MCP）与空 user_id 都收敛到
    `"default"`，与 `auth.py` DEV MODE 同值，不新造「默认属主」概念。
    """
    return (
        (getattr(principal, "user_id", None) or "default") if principal is not None else "default"
    )


def _owner_scope(principal):
    """归属过滤条件：非 admin 只见自己的候选；admin/system 全权（返回 None）。

    同 `work_item_service._owner_scope` 口径。**NULL 属主老行一律不可见**：
    真实库 37 行 memorycandidate 全部 user_id='default'（实测），若把 NULL
    当"人人可读"，历史候选会漏给任意登录用户。
    """
    if principal is not None and bool(getattr(principal, "is_admin", False)):
        return None
    return MemoryCandidate.user_id == _viewer_of(principal)


def _ensure_can_adjudicate(principal, candidate: MemoryCandidate) -> None:
    """裁决类操作的归属校验（票 .scratch/readside-gaps/02）。

    **裁决 = 破坏性操作**，同票 ownership-gaps/05 口径，复用
    `acl.ensure_can_delete` 单一真源（不新造判据）。此前 A 能对 B 的候选
    review/defer/refine——「宁 miss 不脏写」被击穿：低置信度候选本该由
    属主裁决，A 一条 `approve:false` 就永久驳回，B 不会收到任何通知。

    principal=None 仅限内部调用（CLI/worker/MCP），不校验——同前两票口径，
    硬造校验只会把内部流程修废。
    """
    if principal is None:
        return
    from lantai.core.acl import ensure_can_delete

    ensure_can_delete(
        principal,
        resource_user_id=candidate.user_id,
        resource_tenant_id=candidate.tenant_id,
        lane=candidate.lane,
    )


def list_pending_candidates(limit: int = 50, *, principal=None) -> dict:
    """待审候选列表：按 review_due_at 升序（最紧迫在前）。

    归属收窄（票 .scratch/readside-gaps/02）：此前全表捞，`/candidates/pending`
    把任何用户的待审正文吐给任何持有 API key 的人——而这个端点正是
    AGENTS.md「宁 miss 不脏写」的裁决入口。
    """
    with db.get_session() as s:
        stmt = select(MemoryCandidate).where(
            MemoryCandidate.status == "pending_review",
            *([_owner_scope(principal)] if _owner_scope(principal) is not None else []),
        )
        rows = s.exec(stmt.order_by(MemoryCandidate.review_due_at.asc()).limit(limit)).all()
        return {"candidates": [r.model_dump(mode="json") for r in rows]}


class CandidateStateConflict(ValueError):
    """候选已被其他入口修改，调用方必须刷新后重试。"""


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _same_time(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return left is right
    return abs((_aware(left) - _aware(right)).total_seconds()) < 0.001


def _clear_defer_state(candidate: MemoryCandidate) -> None:
    candidate.review_due_at = None
    candidate.deferred_at = None
    candidate.previous_review_due_at = None
    candidate.defer_reason = ""


def review_candidate(candidate_id: str, approve: bool, reason: str = "", *, principal=None) -> dict:
    """人工审核候选。

    approve：用户已裁决，只创建 pending 提案（不再重复走 gate）；
             最终写入必须再次批准提案。
    reject：标记归档（rejected），清空 review_due_at。

    归属校验（票 .scratch/readside-gaps/02）：A 不能替 B 裁决。校验放在
    **service 层**而非路由——`terminal/merge`、worker 等内部路径也会走到
    裁决，放路由只堵一个入口（同票 ownership-gaps/02/05 的既定决定）。
    """
    with db.get_session() as s:
        c = s.get(MemoryCandidate, candidate_id)
        if not c:
            raise ValueError("candidate not found")
        if c.status != "pending_review":
            raise ValueError(f"candidate not pending (status={c.status})")
        _ensure_can_adjudicate(principal, c)

    if not approve:
        if not (reason or "").strip():
            raise ValueError("reject reason is required")
        with db.get_session() as s:
            claimed = cas_update(
                s,
                MemoryCandidate,
                candidate_id,
                {"status": "pending_review"},
                {
                    "status": "rejected",
                    "review_due_at": None,
                    "deferred_at": None,
                    "previous_review_due_at": None,
                    "defer_reason": "",
                },
            )
            if not claimed:
                s.rollback()
                raise CandidateStateConflict("candidate state changed; refresh and retry")
            record_ingest_outcome(
                s, candidate_id=candidate_id, outcome="rejected", reason_code="candidate_rejected"
            )
            s.commit()
            return {"ok": True, "candidate_status": "rejected", "reason": reason.strip()}

    from lantai.evolution.proposer import propose_from_candidate

    gate_result = {
        "decision": "working_only",
        "novelty": 1.0,
        "conflicts": [],
        "reason": reason or "approved by user review",
    }
    # principal 必须传下去（2026-11-24 修复）：proposer 的 EXISTING 取数与
    # `target_key` 寻址都只在**拿到 principal** 时才按归属收窄。漏传时
    # `principal=None` 等于「worker 全表」口径：A 的候选审批会把 B 的记忆正文
    # 拼进外部 LLM 的提示词，LLM 给出的 target_key 也能解析到 B 的记忆 id
    # （随后在 apply 被 `_ensure_targets_owned` 拒掉，A 得到一条注定失败的提案）。
    # 同口径见本文件 `review_candidate` 的归属校验与 `readside-gaps` 系列。
    # 回归锁：tests/test_opt_candidate_flow_smoke.py。
    prop = propose_from_candidate(candidate_id, gate_result, principal=principal)
    if prop is None:
        # 目标不可寻址（update/merge/deprecate 的 target_key 解析不到唯一 active
        # 记忆）：proposer 已留痕丢弃。如实回报，不伪造 proposal_id，
        # 不降级为 add（那会新建平行记忆）。
        return {
            "ok": False,
            "error": "proposal discarded: target memory not uniquely resolvable",
            "candidate_status": "gated",
        }
    return {
        "ok": True,
        "proposal_id": prop.id,
        "proposal_status": "pending",
        "applied": False,
        "candidate_status": "gated",
    }


def defer_candidate(
    candidate_id: str,
    days: int,
    reason: str = "",
    expected_review_due_at: datetime | None = None,
    *,
    principal=None,
) -> dict:
    """延期 3/7 天；最长不超过首次创建后 30 天，保留一次撤销所需旧值。

    归属校验（票 .scratch/readside-gaps/02）：A 不能改 B 候选的到期日。
    """
    if days not in (3, 7):
        raise ValueError("days must be 3 or 7")
    with db.get_session() as s:
        c = s.get(MemoryCandidate, candidate_id)
        if not c:
            raise ValueError("candidate not found")
        if c.status != "pending_review":
            raise CandidateStateConflict("candidate state changed; refresh and retry")
        _ensure_can_adjudicate(principal, c)
        if expected_review_due_at is not None and not _same_time(
            c.review_due_at, expected_review_due_at
        ):
            raise CandidateStateConflict("candidate due date changed; refresh and retry")
        now = utcnow()
        next_due = now + timedelta(days=days)
        max_due = _aware(c.created_at) + timedelta(days=30)
        if next_due > max_due:
            raise ValueError("candidate cannot be deferred beyond 30 days from creation")
        scanned_due = c.review_due_at
        # 票 23：延期改条件 UPDATE（WHERE status + 扫描期 due 写时重验）——
        # defer_count 库端自增，两路并发各 +1 都落账；due 已被并发方推进时
        # 败方如实冲突（红测 F4a），不再按旧快照整行覆写。
        claimed = atomic_update(
            s,
            MemoryCandidate,
            candidate_id,
            {
                "previous_review_due_at": scanned_due,
                "review_due_at": next_due,
                "deferred_at": now,
                "defer_count": func.coalesce(MemoryCandidate.defer_count, 0) + 1,
                "defer_reason": (reason or "").strip()[:500],
            },
            MemoryCandidate.status == "pending_review",
            MemoryCandidate.review_due_at == scanned_due,
        )
        if not claimed:
            s.rollback()
            raise CandidateStateConflict("candidate due date changed; refresh and retry")
        s.commit()
        s.refresh(c)
        return {
            "ok": True,
            "candidate_id": candidate_id,
            "review_due_at": iso_utc(next_due),
            "previous_review_due_at": (iso_utc(c.previous_review_due_at) or None),
            "defer_count": c.defer_count,
        }


def undo_candidate_defer(
    candidate_id: str,
    expected_review_due_at: datetime | None = None,
    *,
    principal=None,
) -> dict:
    """撤销最近一次延期；状态或截止时间变化时拒绝覆盖。

    归属校验（票 .scratch/readside-gaps/02）：同 defer。
    """
    with db.get_session() as s:
        c = s.get(MemoryCandidate, candidate_id)
        if not c:
            raise ValueError("candidate not found")
        if c.status != "pending_review":
            raise CandidateStateConflict("candidate state changed; refresh and retry")
        _ensure_can_adjudicate(principal, c)
        if expected_review_due_at is not None and not _same_time(
            c.review_due_at, expected_review_due_at
        ):
            raise CandidateStateConflict("candidate due date changed; refresh and retry")
        if c.previous_review_due_at is None or c.deferred_at is None:
            raise ValueError("candidate has no defer action to undo")
        restored = c.previous_review_due_at
        scanned_due = c.review_due_at
        # 票 23：撤销延期同 defer——条件 UPDATE 写时重验扫描期 due 与「有可撤销
        # 项」，并发新延期落在扫描与提交之间时败方如实冲突（红测 F4b），
        # 不把 B 的延期审计四字段按旧快照抹掉。
        claimed = atomic_update(
            s,
            MemoryCandidate,
            candidate_id,
            {
                "review_due_at": restored,
                "previous_review_due_at": None,
                "deferred_at": None,
                "defer_count": func.max(0, func.coalesce(MemoryCandidate.defer_count, 0) - 1),
                "defer_reason": "",
            },
            MemoryCandidate.status == "pending_review",
            MemoryCandidate.review_due_at == scanned_due,
            MemoryCandidate.previous_review_due_at.is_not(None),
        )
        if not claimed:
            s.rollback()
            raise CandidateStateConflict("candidate due date changed; refresh and retry")
        s.commit()
        s.refresh(c)
        return {
            "ok": True,
            "candidate_id": candidate_id,
            "review_due_at": iso_utc(restored),
        }


def run_candidate_ttl_once() -> dict:
    """TTL 任务：超龄（review_due_at < now）的 pending_review 自动归档。"""
    archived = 0
    with db.get_session() as s:
        now = utcnow()
        # 到期判定下推 SQL（2026-11-24 优化）：修前把**全部** pending_review 行
        # 物化进内存再逐行比时间，未到期的绝大多数行白读一遍；本任务由
        # digest_worker 的每次盘点触发，库随运行时长增长。谓词与下方 CAS 的
        # 写时重验逐字一致（同一列、同一 now），语义零变——CAS 仍逐行认领，
        # 并发 defer/裁决的跳过口径不变。
        rows = s.exec(
            select(MemoryCandidate)
            .where(MemoryCandidate.status == "pending_review")
            .where(MemoryCandidate.review_due_at.is_not(None))
            .where(MemoryCandidate.review_due_at <= now)
        ).all()
        for c in rows:
            due = c.review_due_at
            if due is None:
                continue
            if due.tzinfo is None:
                due = due.replace(tzinfo=UTC)
            if due <= now:
                # 票 22 S5：归档认领——条件 UPDATE 在写时对最新已提交行重验截止
                # 时刻。此前扫描快照判超龄后无条件改写 + _clear_defer_state：扫描
                # 与提交之间用户 defer 提交，延期与 defer 审计四字段被整体抹掉。
                # rowcount=0 = 该候选已被并发 defer / 裁决，跳过不覆盖（宁 miss
                # 不脏写）；归档与 defer 清空在同一语句原子完成（语义同
                # _clear_defer_state，仅对真超龄生效）。
                changed = cas_update(
                    s,
                    MemoryCandidate,
                    c.id,
                    {"status": "pending_review"},
                    {
                        "status": "rejected",
                        "review_due_at": None,
                        "deferred_at": None,
                        "previous_review_due_at": None,
                        "defer_reason": "",
                    },
                    MemoryCandidate.review_due_at.is_not(None),
                    MemoryCandidate.review_due_at <= now,
                )
                if changed:
                    archived += changed
                    record_ingest_outcome(
                        s, candidate_id=c.id, outcome="rejected", reason_code="candidate_expired"
                    )
        s.commit()
        return {"ok": True, "archived": archived}
