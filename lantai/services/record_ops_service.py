"""笔削——撤回/删除四分法核心操作（ADR-0047）。

四分语义单一真源：纠错 correct / 撤回 retract / 归档 archive / 删除 delete
（unretract / unarchive 为可逆侧；admin 限定在路由层判定）。约束：

- 同步失败不静默：FTS/向量同步结果如实进返回值（fts_* / vector_* / warnings）；
  SQL `status` 是检索权威过滤面（hybrid 既有谓词），索引纵深失败不阻断主语义
  （宁 miss 不脏写——响应可见，不假装干净）。
- 审计不含正文：MemoryAuditEvent 只记 hash 与长度，永不存 content。
- 不复活：本模块不提供任何把 retracted 自动翻回 active 的后台路径。
"""

import hashlib
import logging
from datetime import datetime

from sqlmodel import Session, select

from lantai.core.ids import new_id
from lantai.core.time import iso_utc, utcnow
from lantai.llm.client import embed
from lantai.models.tables import MemoryAuditEvent, MemoryItem
from lantai.storage import db
from lantai.storage.cas import atomic_update
from lantai.storage.fts import sync_fts

logger = logging.getLogger(__name__)

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"
STATUS_RETRACTED = "retracted"
STATUS_CONSOLIDATED = "consolidated"

AUDIT_ACTIONS = (
    "correct",
    "retract",
    "unretract",
    "archive",
    "unarchive",
    "delete",
    # 起复（ADR-0052）：巩固撤销面两操作——碎片起复 / 主记忆撤销全簇
    "revive",
    "unconsolidate",
    # 稽古（ADR-0048）：事实原子迟到更正
    "supersede",
)

_NOT_FOUND = {"ok": False, "error": "memory not found"}


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def is_candidate_origin(session: Session, item: MemoryItem) -> bool:
    """A former candidate is not knowledge merely because it was archived/folded.

    Review receipts are also copied onto the *new* knowledge record: compare the
    candidate id rather than blocking all records carrying the review audit.
    Checkpoints remain authoritative if a later content edit removed provenance.
    """
    from lantai.models.tables import MemoryCheckpoint

    provenance = item.provenance or {}
    review = provenance.get("knowledge_candidate_review") or {}
    receipt = review.get("receipt") or {}
    is_candidate = (
        item.status == "candidate"
        or "candidate_reconciliation" in provenance
        or (bool(review) and receipt.get("candidate_id", item.id) == item.id)
    )
    if not is_candidate:
        checkpoints = session.exec(
            select(MemoryCheckpoint).where(MemoryCheckpoint.memory_id == item.id)
        ).all()
        is_candidate = any(
            checkpoint.before.get("status") == "candidate"
            or checkpoint.after.get("status") == "candidate"
            for checkpoint in checkpoints
        )
    return is_candidate


def _candidate_restore_refusal(session: Session, item: MemoryItem) -> dict | None:
    if not is_candidate_origin(session, item):
        return None
    return {
        "ok": False,
        "code": "candidate_review_required",
        "error": "former candidate cannot be restored as active knowledge; use the candidate review workflow",
    }


def audit_event(
    session: Session,
    *,
    memory_id: str,
    action: str,
    actor: str = "",
    reason: str = "",
    content: str = "",
    version_at: int = 0,
) -> None:
    """写一条笔削审计（不含正文，只记 hash/长度）；action 必须在枚举内。"""
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"unknown audit action: {action}")
    session.add(
        MemoryAuditEvent(
            id=new_id("aud"),
            memory_id=memory_id,
            action=action,
            actor=actor or "",
            reason=reason or "",
            content_hash=_content_hash(content) if content else "",
            content_len=len(content),
            version_at=version_at,
        )
    )


def sync_vector_has(memory_id: str) -> bool | None:
    """向量条目在场核查（复原路径三层自查用）；异常返回 None=核查不可用。

    与 sync_vector_upsert/delete 同族 best-effort 原语：核查结果 True/False
    如实回报，核查本身失败按「无法确认在场」处理——调用方走缺层补漏路径
    （补同步是更直接的二次信号，见复原票裁决 3）。
    """
    try:
        from lantai.retrieval.hybrid import has_memory_item

        return has_memory_item(memory_id)
    except Exception:
        logger.exception("vector presence check failed (reported, not silent)")
        return None


def _fts_row_present(s: Session, memory_id: str) -> bool:
    """FTS 行在场核查；异常按缺层处理（补同步是更直接的二次信号）。"""
    try:
        from lantai.storage.fts import fts_has_row

        return fts_has_row(s, memory_id)
    except Exception:
        logger.exception("fts presence check failed (treated as absent)")
        return False


def sync_vector_delete(memory_id: str) -> bool:
    """向量库删除（best-effort）；失败返回 False 由调用方如实上报。"""
    try:
        from lantai.retrieval.hybrid import delete_memory_item

        delete_memory_item(memory_id)
        return True
    except Exception:
        logger.exception("vector delete failed (reported, not silent)")
        return False


def sync_vector_upsert(memory_id: str, item: MemoryItem) -> bool:
    """向量库重同步（upsert 语义）；失败返回 False 由调用方如实上报。

    metadata 契约：与 memory_service 等 8 键对齐（hybrid 按 user_id/tenant_id 等
    做 Chroma where 过滤——缺键会让重同步后的记忆在属主过滤检索中永久不可见）。
    """
    try:
        from lantai.retrieval.hybrid import index_memory_item

        index_memory_item(
            memory_id,
            embed([item.content])[0],
            {
                "key": item.key or "",
                "memory_type": item.memory_type,
                "lane": item.lane or "general",
                "domain": getattr(item, "domain", "user") or "user",
                "federation_id": getattr(item, "federation_id", "") or "",
                "tenant_id": getattr(item, "tenant_id", "") or "",
                "user_id": getattr(item, "user_id", "") or "",
                "session_id": getattr(item, "session_id", "") or "",
                "agent_id": getattr(item, "agent_id", "") or "",
            },
        )
        return True
    except Exception:
        logger.exception("vector upsert failed (reported, not silent)")
        return False


def _sync_fts(s: Session, memory_id: str, content: str | None) -> tuple[bool, list[str]]:
    """同事务 FTS 同步（content=None=删行）；失败如实回报不静默。"""
    try:
        sync_fts(s, memory_id, content)
        return True, []
    except Exception:
        logger.exception("fts sync failed (reported, not silent)")
        return False, ["fts sync failed; SQL status filter remains authoritative"]


def retract_memory(
    memory_id: str, *, reason: str, actor: str = "", session: Session | None = None
) -> dict:
    """撤回（削）：主张停止使用，全检索面禁用；行保留供审计；不可自动复活。幂等。"""

    def _run(s: Session) -> dict:
        warnings: list[str] = []
        try:
            from lantai.models.tables import FactAtomic, FactEntity

            item = s.get(MemoryItem, memory_id)
            if item is None:
                return dict(_NOT_FOUND)
            already_retracted = item.status == STATUS_RETRACTED
            candidate_before = item.model_dump(mode="json") if item.status == "candidate" else None
            now = utcnow()
            if not already_retracted:
                item.status = STATUS_RETRACTED
                item.updated_at = now
                if candidate_before is not None:
                    # Retain candidate origin so unretract cannot manufacture knowledge.
                    from lantai.models.tables import MemoryCheckpoint

                    item.version += 1
                    s.add(
                        MemoryCheckpoint(
                            id=new_id("ckpt"),
                            memory_id=item.id,
                            version=item.version,
                            before=candidate_before,
                            after=item.model_dump(mode="json"),
                            trigger="candidate_retract",
                        )
                    )

            # Re-entry repairs older partial cascades, including zero-confidence
            # facts whose entity projections were never removed.
            linked_facts = s.exec(
                select(FactAtomic).where(FactAtomic.source_memory_id == memory_id)
            ).all()
            for lf in linked_facts:
                ents = s.exec(select(FactEntity).where(FactEntity.fact_id == lf.id)).all()
                if lf.confidence > 0.0 or lf.valid_to is None or ents:
                    for e in ents:
                        s.delete(e)
                    lf.confidence = 0.0
                    lf.valid_to = iso_utc(now)
                    s.add(lf)
                    audit_event(
                        s,
                        memory_id=memory_id,
                        action="retract",
                        actor=actor,
                        reason=f"wanbi:cascade_retract_from_memory:{reason}",
                        content=lf.statement,
                    )

            if not already_retracted:
                audit_event(
                    s,
                    memory_id=memory_id,
                    action="retract",
                    actor=actor,
                    reason=reason,
                    content=item.content,
                    version_at=item.version,
                )
            fts_removed, fts_warn = _sync_fts(s, memory_id, None)
            warnings.extend(fts_warn)
            s.commit()
        except Exception:
            s.rollback()
            logger.exception("memory retraction rolled back; retry is safe")
            return {
                "ok": False,
                "error": "memory retraction failed; retry the operation",
                "retryable": True,
            }

        # External storage cannot roll back with SQL. Only remove its entry once
        # the authoritative state and every SQL cascade have committed.
        vector_removed = sync_vector_delete(memory_id)
        if not vector_removed:
            warnings.append("vector delete failed; SQL status filter remains authoritative")
        result = {
            "ok": True,
            "fts_removed": fts_removed,
            "vector_removed": vector_removed,
            "warnings": warnings,
        }
        if already_retracted:
            result["already_retracted"] = True
        return result

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def unretract_memory(
    memory_id: str, *, actor: str = "", reason: str = "", session: Session | None = None
) -> dict:
    """撤销撤回（仅 admin，路由层判定）：status→active 并重同步索引；同步失败如实回报。"""

    def _run(s: Session) -> dict:
        item = s.get(MemoryItem, memory_id)
        if item is None:
            return dict(_NOT_FOUND)
        if item.status != STATUS_RETRACTED:
            return {"ok": False, "error": f"memory is not retracted (status={item.status})"}
        if refusal := _candidate_restore_refusal(s, item):
            return refusal
        warnings: list[str] = []
        fts_synced, fts_warn = _sync_fts(s, memory_id, item.content)
        warnings.extend(fts_warn)
        vector_synced = sync_vector_upsert(memory_id, item)
        if not vector_synced:
            if fts_synced:
                warnings.append("vector resync failed; memory searchable via FTS only")
            else:
                warnings.append(
                    "vector resync failed; memory active but not searchable until resync"
                )
        item.status = STATUS_ACTIVE
        item.updated_at = utcnow()
        audit_event(
            s,
            memory_id=memory_id,
            action="unretract",
            actor=actor,
            reason=reason,
            content=item.content,
            version_at=item.version,
        )
        s.commit()
        return {
            "ok": True,
            "fts_synced": fts_synced,
            "vector_synced": vector_synced,
            "warnings": warnings,
        }

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def archive_memory(
    memory_id: str, *, actor: str = "", reason: str = "", session: Session | None = None
) -> dict:
    """归档（藏）：可逆退出常规检索；FTS/Chroma 保留（复原零成本），靠 SQL 过滤。幂等。"""

    def _run(s: Session) -> dict:
        item = s.get(MemoryItem, memory_id)
        if item is None:
            return dict(_NOT_FOUND)
        if item.status == STATUS_ARCHIVED:
            return {"ok": True, "already_archived": True}
        if item.status != STATUS_ACTIVE:
            # 仅 active 可归档：candidate 绕晋升闸门、retracted 降级均拒
            return {
                "ok": False,
                "error": f"only active memories can be archived (status={item.status})",
            }
        item.status = STATUS_ARCHIVED
        item.updated_at = utcnow()
        audit_event(
            s,
            memory_id=memory_id,
            action="archive",
            actor=actor,
            reason=reason,
            content=item.content,
            version_at=item.version,
        )
        s.commit()
        return {"ok": True}

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def unarchive_memory(
    memory_id: str, *, actor: str = "", reason: str = "", session: Session | None = None
) -> dict:
    """恢复归档：archived→active；仅归档态可恢复。

    归档不动索引（复原零成本），但「保留」是归档侧的承诺——若归档前索引
    同步本就失败过，复原后该记忆会静默只剩单层可搜（上游 f0.3 restore
    漏向量层事故的兰台变体）。故复原时核查两层在场：缺了补同步并如实进
    回执（fts_present/vector_present=层状态，fts_resynced/vector_resynced=
    本次是否补了缺层），补同步失败不阻断主语义（SQL status 权威过滤面约法）。
    """

    def _run(s: Session) -> dict:
        item = s.get(MemoryItem, memory_id)
        if item is None:
            return dict(_NOT_FOUND)
        if item.status != STATUS_ARCHIVED:
            return {"ok": False, "error": f"memory is not archived (status={item.status})"}
        if refusal := _candidate_restore_refusal(s, item):
            return refusal
        warnings: list[str] = []
        fts_present = _fts_row_present(s, memory_id)
        fts_resynced = False
        if not fts_present:
            fts_resynced = True
            fts_present, fts_warn = _sync_fts(s, memory_id, item.content)
            warnings.extend(fts_warn)
        vector_present = sync_vector_has(memory_id) is True
        vector_resynced = False
        if not vector_present:
            vector_resynced = True
            vector_present = sync_vector_upsert(memory_id, item)
            if not vector_present:
                warnings.append(
                    "vector resync failed; memory active but not searchable until resync"
                )
        item.status = STATUS_ACTIVE
        item.updated_at = utcnow()
        audit_event(
            s,
            memory_id=memory_id,
            action="unarchive",
            actor=actor,
            reason=reason,
            content=item.content,
            version_at=item.version,
        )
        s.commit()
        return {
            "ok": True,
            "fts_present": fts_present,
            "fts_resynced": fts_resynced,
            "vector_present": vector_present,
            "vector_resynced": vector_resynced,
            "warnings": warnings,
        }

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def correct_memory(
    memory_id: str,
    *,
    new_content: str,
    reason: str = "",
    actor: str = "",
    session: Session | None = None,
    event_time=None,
    event_time_precision: str | None = None,
) -> dict:
    """纠错（笔）：就地改文并保留版本历史（旧文进 provenance.corrections）。"""

    def _run(s: Session) -> dict:
        text = (new_content or "").strip()
        if not text:
            return {"ok": False, "error": "content is required"}
        # 獬豸（票据 .scratch/xiezhi-injection-guard/01）：纠错是内容改写面，
        # 新文会覆盖原正文进 FTS+向量——同族同闸（text 恒定，闸外置循环）
        from lantai.security.injection_guard import assert_no_prompt_injection

        try:
            assert_no_prompt_injection(text)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        # 票 23：版本前置 CAS——「读快照 → 拼 corrections → 整列写回」在并发
        # 纠错下会吃掉对方的 correction 历史、version 双双写同一号（红测 S8）。
        # 改为认领该行的下一版本号（`WHERE version=扫描值`，写阶段第一条 DML
        # 对最新已提交状态求值），败方回滚后重读重拼（有界重试、无 jitter：
        # SQLite 单写者，重读即见对方提交）；逐尝试重验 unchanged/retracted。
        for _attempt in range(3):
            item = s.get(MemoryItem, memory_id)
            if item is None:
                return dict(_NOT_FOUND)
            if text == item.content:
                return {"ok": False, "error": "content unchanged"}
            if item.status == STATUS_RETRACTED:
                return {"ok": False, "error": "retracted memory cannot be corrected"}
            warnings: list[str] = []
            prov = dict(item.provenance or {})
            corrections = list(prov.get("corrections") or [])
            corrections.append(
                {
                    "old_content": item.content,
                    "reason": reason,
                    "actor": actor,
                    "at": iso_utc(utcnow()),
                    "from_version": item.version,
                }
            )
            # 更漏（票 08）：纠错可更正事件时间——I1 校验，旧值随 corrections 留痕
            if event_time is not None or event_time_precision is not None:
                from lantai.core.time_precision import validate_event_time_pair

                new_etp = (
                    event_time_precision
                    if event_time_precision is not None
                    else item.event_time_precision
                )
                parsed_et = event_time
                if isinstance(parsed_et, str):
                    from lantai.core.time import parse_iso_utc

                    try:
                        parsed_et = parse_iso_utc(parsed_et)
                    except ValueError:
                        return {"ok": False, "error": "invalid event_time format"}
                if not validate_event_time_pair(parsed_et, new_etp):
                    return {"ok": False, "error": "invalid event_time pair (I1)"}
                corrections[-1]["old_event_time"] = iso_utc(item.event_time) or None
                corrections[-1]["old_event_time_precision"] = item.event_time_precision
                item.event_time = parsed_et
                item.event_time_precision = new_etp
            prov["corrections"] = corrections
            old_content = item.content
            old_version = item.version or 1
            claimed = atomic_update(
                s,
                MemoryItem,
                memory_id,
                {"version": old_version + 1},
                MemoryItem.version == old_version,
            )
            if not claimed:
                s.rollback()
                continue
            item.provenance = prov
            item.version = old_version + 1
            item.content = text
            item.updated_at = utcnow()
            # FTS 同事务强一致（ADR-0008）：改文若索引失同步会留下可命中旧文的脏索引，
            # 属「脏写」——直接抛出随事务回滚，不静默降级（与 PATCH 更新路由同策略）
            sync_fts(s, memory_id, text)
            vector_synced = sync_vector_upsert(memory_id, item)
            if not vector_synced:
                warnings.append("vector resync failed; content updated in SQL/FTS only")
            audit_event(
                s,
                memory_id=memory_id,
                action="correct",
                actor=actor,
                reason=reason,
                content=old_content,
                version_at=old_version,
            )
            s.commit()
            return {
                "ok": True,
                "version": item.version,
                "vector_synced": vector_synced,
                "warnings": warnings,
            }
        return {"ok": False, "error": "concurrent modification; retry"}

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def revive_consolidated(
    memory_id: str,
    *,
    reason: str = "",
    actor: str = "",
    session: Session | None = None,
    principal=None,
) -> dict:
    """起复（ADR-0052）：巩固撤销面——碎片恢复 active，或主记忆撤销全簇。

    归属校验（票 `.scratch/mcp-identity-gaps/01b`）：HTTP 侧
    `revive_consolidated_route`（routes_terminal.py:495）自己在路由层调
    `_check_ownership`，service 层一个身份都不取。MCP 没有路由层——
    `handle_revive_consolidated` 直接调本函数，于是**宿主传不传
    user_id 都能起复别人的记忆**。把校验下沉到 service：HTTP 侧顺带
    受益（少一处可能漏调的路由级校验），MCP 侧也不必另写一份判据。

    口径复用 `acl.ensure_can_delete` 单一真源（同票 02）：admin/system
    全权；非 admin 只能动自己记忆；NULL 属主老行只受 lane 约束。
    `principal=None` 仅限内部调用（worker/CLI），不校验——硬造校验会把
    无人值守的巡检流程修废。

    403 必须发生在任何 `s.commit()` 之前：不允许"拒绝了但已经落库"
    （同 `decide_crystal` / `resolve_probe_response` 口径）。

    输入二义性按形态判别（宁 miss 不脏写，不猜用户意图）：
      - **主记忆**（`source_ids` 非空，promoter 巩固 apply 的落库标记，
        `promoter.py:190`）→ 撤销全簇：主记忆 retracted + 全部 consolidated 碎片
        恢复 active + 删除 supersedes 边，一个事务。已 retracted 的主记忆同样受理
        ——**补完**没收尾的撤销（ADR-0050 决策 5 原欠账正是「只能 retract 主记忆、
        碎片恢复只剩手改 DB」）；
      - **碎片**（`status == "consolidated"`）→ 恢复 active + FTS/向量重同步 +
        checkpoint（`trigger="revive"`）+ audit（`action="revive"`）；
      - **两者皆非** → `{"ok": False, "error": "invalid target ..."}`（路由层 409）。

    幂等（同 `retract_memory` 先例，只认状态不假设首次同步结果）：
      - 簇已撤销（主记忆 retracted 且边清零、无 consolidated 碎片）→ `already_revoked`；
      - 碎片已 active 且带 `trigger="revive"` checkpoint（起复留下的精确标记，
        区别于普通 active 记忆与晚更正 supersedes 旧值）→ `already_active`。
    """

    def _revive_one(s: Session, item: MemoryItem, warnings: list[str]) -> tuple[bool, bool] | None:
        """单条 consolidated → active：重同步索引 + checkpoint + 审计。

        返回 (fts_synced, vector_synced) 供碎片形态回执（与 unretract 同族）；
        **None = 并发败方跳过**（票 78 自审补笔：调用方消费返回值区分三态——
        胜方但索引双败也是 (False, False)，与败方不可混淆）。簇形态多碎片失败
        明细已在 warnings，聚合布尔说不清谁败（宁缺不糊），不取。

        票 78：认领式条件 UPDATE（`WHERE version=扫描值 AND status='consolidated'`）
        ——裸 ORM 写在并发 correct_memory 交错下两迁移重号、checkpoint 链断。
        rowcount=0 即并发败方：跳过该碎片（revive 幂等语义天然兼容），warnings
        如实记。胜方 refresh 对齐 ORM 后再落 checkpoint/审计。
        """
        from lantai.evolution.promoter import _make_checkpoint

        # before 快照在 CAS 之前采集（认领前状态语义：before=consolidated 现状，
        # after=refresh 后的 active——票 78 测试实锚的契约顺序）
        before = item.model_dump(mode="json")
        scan_status = item.status
        scan_version = item.version or 1
        claimed = atomic_update(
            s,
            MemoryItem,
            item.id,
            {"status": STATUS_ACTIVE, "version": scan_version + 1, "updated_at": utcnow()},
            MemoryItem.version == scan_version,
            MemoryItem.status == scan_status,
        )
        if not claimed:
            warnings.append(
                f"fragment {item.id} changed concurrently (version={scan_version}); revive skipped"
            )
            return None

        s.refresh(item)
        fts_synced, fts_warn = _sync_fts(s, item.id, item.content)
        if not fts_synced:
            warnings.extend(fts_warn)
        vector_synced = sync_vector_upsert(item.id, item)
        if not vector_synced:
            warnings.append(
                "vector resync failed; memory searchable via FTS only"
                if fts_synced
                else "vector resync failed; memory active but not searchable until resync"
            )
        _make_checkpoint(s, item, before, proposal_id="", trigger="revive")
        audit_event(
            s,
            memory_id=item.id,
            action="revive",
            actor=actor,
            reason=reason,
            content=item.content,
            version_at=item.version,
        )
        return fts_synced, vector_synced

    def _run(s: Session) -> dict:
        from sqlmodel import select

        from lantai.evolution.promoter import _make_checkpoint
        from lantai.models.tables import MemoryCheckpoint, MemoryEdge

        item = s.get(MemoryItem, memory_id)
        if item is None:
            return dict(_NOT_FOUND)

        # 归属校验在任何写操作之前（票 .scratch/mcp-identity-gaps/01b）：
        # 403 不能伴随落库。主记忆形态会改写**整簇**（全部 consolidated
        # 碎片恢复 active + 删 supersedes 边），所以按主记忆的归属判——
        # 碎片从主记忆来，判据不该分叉。
        if principal is not None:
            from lantai.core.acl import ensure_can_delete

            ensure_can_delete(
                principal,
                resource_user_id=item.user_id,
                resource_tenant_id=item.tenant_id,
                lane=item.lane,
            )

        if refusal := _candidate_restore_refusal(s, item):
            return refusal

        # ① 主记忆形态：source_ids 非空即巩固产物（apply 时 promoter 落库的标记，
        #    不依赖边是否还在——边可能已被部分清理）
        if item.source_ids:
            edges = s.exec(
                select(MemoryEdge).where(
                    MemoryEdge.source_memory_id == memory_id,
                    MemoryEdge.relation == "supersedes",
                )
            ).all()
            # Inspect every restoration target before retracting the master or
            # touching indexes. A mixed cluster must fail without partial revival.
            restoration_ids = set(item.source_ids) | {edge.target_memory_id for edge in edges}
            for fragment_id in restoration_ids:
                fragment = s.get(MemoryItem, fragment_id)
                if fragment is not None and fragment.status == STATUS_CONSOLIDATED:
                    if refusal := _candidate_restore_refusal(s, fragment):
                        return refusal
            # 幂等：主记忆已撤回且无残留（边清零、无 consolidated 碎片）＝簇已撤销
            if (
                item.status == STATUS_RETRACTED
                and not edges
                and not any(
                    (frag := s.get(MemoryItem, fid)) is not None
                    and frag.status == STATUS_CONSOLIDATED
                    for fid in item.source_ids
                )
            ):
                return {"ok": True, "already_revoked": True, "warnings": []}

            warnings: list[str] = []
            if item.status == STATUS_RETRACTED:
                # 已被普通撤回（retract_memory 只置状态、不动碎片/边）：索引清理已做过，
                # 但那次若同步失败会有残留——不假设干净，重做一次清理并如实回报
                fts_removed, fts_warn = _sync_fts(s, memory_id, None)
                if not fts_removed:
                    warnings.extend(fts_warn)
                vector_removed = sync_vector_delete(memory_id)
                if not vector_removed:
                    warnings.append("vector delete failed; SQL status filter remains authoritative")
                warnings.append("master was already retracted; cluster cleanup completed")
            else:
                # 票 78 自审补笔：认领先行（cas.py 方案 A——sync_vector_delete
                # 是外部非事务副作用，rollback 撤不回；必须 CAS 胜方后才动
                # FTS/向量，败方零副作用）。此前向量删除在 CAS 之前执行，败方
                # rollback 后 active 主记忆静默丢向量索引、回执 vector_removed
                # 硬编码 False 失实（红测 BUG-B 实锚）。
                master_before = item.model_dump(mode="json")
                scan_status = item.status
                scan_version = item.version or 1
                claimed = atomic_update(
                    s,
                    MemoryItem,
                    memory_id,
                    {
                        "status": STATUS_RETRACTED,
                        "version": scan_version + 1,
                        "updated_at": utcnow(),
                    },
                    MemoryItem.version == scan_version,
                    MemoryItem.status == scan_status,
                )
                if not claimed:
                    s.rollback()
                    warnings.append(
                        f"master {memory_id} changed concurrently; retrans not reapplied"
                    )
                    return {
                        "ok": True,
                        "scope": "cluster",
                        "master_id": memory_id,
                        "fragments_revived": 0,
                        "edges_removed": 0,
                        "fts_removed": False,
                        "vector_removed": None,
                        "warnings": warnings,
                    }
                s.refresh(item)
                # 胜方才动副作用（与 retract_memory 既有顺序同构：先清索引再落状态，
                # 此处状态已认领，顺序反转无害且语义等价）
                fts_removed, fts_warn = _sync_fts(s, memory_id, None)
                if not fts_removed:
                    warnings.extend(fts_warn)
                vector_removed = sync_vector_delete(memory_id)
                if not vector_removed:
                    warnings.append("vector delete failed; SQL status filter remains authoritative")
                _make_checkpoint(s, item, master_before, proposal_id="", trigger="unconsolidate")
            audit_event(
                s,
                memory_id=memory_id,
                action="unconsolidate",
                actor=actor,
                reason=reason,
                content=item.content,
                version_at=item.version,
            )
            revived = 0
            for edge in edges:
                frag = s.get(MemoryItem, edge.target_memory_id)
                if frag is None:
                    continue
                s.delete(edge)
                if frag.status == STATUS_CONSOLIDATED:
                    # 票 78 自审补笔：None=败方跳过，不进 fragments_revived
                    # （回执如实性——虚报的起复数会让调用方误判簇已完整恢复）
                    if _revive_one(s, frag, warnings) is not None:
                        revived += 1
            s.commit()
            return {
                "ok": True,
                "scope": "cluster",
                "master_id": memory_id,
                "fragments_revived": revived,
                "edges_removed": len(edges),
                "fts_removed": fts_removed,
                "vector_removed": vector_removed,
                "warnings": warnings,
            }

        # ② 碎片形态：consolidated → active
        if item.status == STATUS_CONSOLIDATED:
            warnings = []
            revived_pair = _revive_one(s, item, warnings)
            if revived_pair is None:
                # 票 78 自审补笔：败方（并发修改认领落空）——不动库、如实失败
                # （不冒充 already_active：那要求 trigger="revive" checkpoint 在场，
                # 并发修改过行的起复历史不可假设）
                s.rollback()
                return {
                    "ok": False,
                    "error": "memory changed concurrently; revive skipped",
                    "warnings": warnings,
                }
            fts_synced, vector_synced = revived_pair
            s.commit()
            return {
                "ok": True,
                "scope": "fragment",
                "memory_id": memory_id,
                "fts_synced": fts_synced,
                "vector_synced": vector_synced,
                "warnings": warnings,
            }

        # ③ 幂等：曾被本函数起复过的碎片（trigger="revive" checkpoint 是精确标记，
        #    普通 active 记忆与晚更正 supersedes 旧值都不带此标记）
        if (
            item.status == STATUS_ACTIVE
            and s.exec(
                select(MemoryCheckpoint).where(
                    MemoryCheckpoint.memory_id == memory_id,
                    MemoryCheckpoint.trigger == "revive",
                )
            ).first()
        ):
            return {"ok": True, "already_active": True, "warnings": []}

        # ④ 两者皆非：拒绝（宁 miss 不脏写，不猜用户意图）
        return {
            "ok": False,
            "error": ("invalid target (not consolidated fragment nor consolidation master)"),
        }

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def purge_facts_for_memory(s: Session, memory_id: str) -> int:
    """完璧级联（X-01）：删除来源为 memory_id 的全部 FactAtomic 及其 FactEntity 投影。

    所有物理删除 MemoryItem 的路径都必须在**同一个 session、删记忆之前**调用本函数，
    并与记忆删除一起 commit。本函数**不 commit、不吞异常**：失败直接抛出，由调用方
    rollback，保证「事实删不掉 -> 记忆也不删」，不留孤儿事实。

    FactEntity 显式删除：SQLite 未开 PRAGMA foreign_keys，schema 上的
    ON DELETE CASCADE 不生效。返回删除的事实条数。
    """
    from sqlmodel import col, delete

    from lantai.models.tables import FactAtomic, FactEntity

    fact_ids = list(
        s.exec(select(FactAtomic.id).where(FactAtomic.source_memory_id == memory_id)).all()
    )
    if not fact_ids:
        return 0
    s.exec(delete(FactEntity).where(col(FactEntity.fact_id).in_(fact_ids)))
    s.exec(delete(FactAtomic).where(col(FactAtomic.id).in_(fact_ids)))
    return len(fact_ids)


def repoint_facts(s: Session, from_memory_id: str, to_memory_id: str) -> int:
    """合并场景：把 from 记忆的事实血统改挂到 to 记忆（不 commit、不吞异常）。"""
    from sqlmodel import update

    from lantai.models.tables import FactAtomic

    res = s.exec(
        update(FactAtomic)
        .where(FactAtomic.source_memory_id == from_memory_id)
        .values(source_memory_id=to_memory_id)
    )
    return int(getattr(res, "rowcount", 0) or 0)


def retract_fact_atomic(
    fact_id: str, *, reason: str, actor: str = "", session: Session | None = None
) -> dict:
    """完璧（ADR-0057）：撤回事实原子（削）。

    1. 级联软下线：清空其实体投影，确保后续检索与图谱二度扩散中 0 命中；
    2. 事实主表保留供审计，置信度置 0.0 并记录失效时间；
    3. 幂等支持。
    """
    from lantai.models.tables import FactAtomic, FactEntity

    def _run(s: Session) -> dict:
        fact = s.get(FactAtomic, fact_id)
        if fact is None:
            return {"ok": False, "error": "fact not found"}

        # 幂等：若置信度已置 0.0 且实体投影已被清空
        ents = s.exec(select(FactEntity).where(FactEntity.fact_id == fact_id)).all()
        if fact.confidence <= 0.0 and not ents:
            return {"ok": True, "already_retracted": True}

        # 1. 软下线：清空投影实体，阻断基于实体/图谱的所有召回
        for e in ents:
            s.delete(e)

        # 2. 事实主表置失效
        fact.confidence = 0.0
        fact.valid_to = iso_utc(utcnow())
        s.add(fact)

        audit_event(
            s,
            memory_id=fact.source_memory_id or fact.id,
            action="retract",
            actor=actor,
            reason=f"wanbi:retract_fact_atomic:{reason}",
            content=fact.statement,
        )
        s.commit()
        return {"ok": True, "fact_id": fact_id, "entities_cleared": len(ents)}

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def delete_fact_atomic(
    fact_id: str, *, actor: str = "", reason: str = "", session: Session | None = None
) -> dict:
    """完璧（ADR-0057）：物理删除事实原子（削）。

    物理删除事实原子记录，触发 FactEntity 级联删除，彻底移出系统。
    """
    from lantai.models.tables import FactAtomic, FactEntity

    def _run(s: Session) -> dict:
        fact = s.get(FactAtomic, fact_id)
        if fact is None:
            return {"ok": False, "error": "fact not found"}

        stmt_text = fact.statement
        src_id = fact.source_memory_id or fact.id
        # 显式清空实体投影（票 05 续28）：fact_entity 的 FK ondelete=CASCADE 在 SQLite
        # 里**每连接默认关闭**，生产 engine（db.py:25）从不设 PRAGMA foreign_keys，
        # 单删主表会留下孤儿投影行——实体反查索引会命中已删除的事实。这里与
        # retract_fact_atomic / purge_facts_for_memory 同口径，在同一事务里显式删投影，
        # 兑现本函数 docstring 承诺的「触发 FactEntity 级联删除」。
        for ent in s.exec(select(FactEntity).where(FactEntity.fact_id == fact_id)).all():
            s.delete(ent)
        s.delete(fact)

        audit_event(
            s,
            memory_id=src_id,
            action="delete",
            actor=actor,
            reason=f"wanbi:delete_fact_atomic:{reason}",
            content=stmt_text,
        )
        s.commit()
        return {"ok": True, "fact_id": fact_id}

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def correct_fact_atomic(
    fact_id: str,
    *,
    new_statement: str,
    entities: list[tuple[str, str]] | None = None,
    actor: str = "",
    reason: str = "",
    session: Session | None = None,
) -> dict:
    """完璧（ADR-0057）：纠错事实原子（笔）。

    就地更新 FactAtomic.statement 与（可选）关联 FactEntity 投影集，并记录笔削审计留痕。
    """
    from lantai.models.tables import FactAtomic, FactEntity

    def _run(s: Session) -> dict:
        fact = s.get(FactAtomic, fact_id)
        if fact is None:
            return {"ok": False, "error": "fact not found"}

        text = (new_statement or "").strip()
        if not text:
            return {"ok": False, "error": "statement is required"}
        if fact.confidence <= 0.0:
            return {"ok": False, "error": "retracted fact cannot be corrected"}
        if text == fact.statement and entities is None:
            return {"ok": False, "error": "statement unchanged"}

        old_stmt = fact.statement
        fact.statement = text
        s.add(fact)

        # 若提供了实体列表，则全量替换投影表（保证主表权威、投影可重建）
        if entities is not None:
            old_ents = s.exec(select(FactEntity).where(FactEntity.fact_id == fact_id)).all()
            for oe in old_ents:
                s.delete(oe)
            for ename, erole in entities:
                s.add(FactEntity(fact_id=fact_id, entity_name=ename, role=erole))

        audit_event(
            s,
            memory_id=fact.source_memory_id or fact.id,
            action="correct",
            actor=actor,
            reason=f"wanbi:correct_fact_atomic:{reason}",
            content=old_stmt,
        )
        s.commit()
        return {"ok": True, "fact_id": fact_id, "statement": text}

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)


def supersede_fact_atomic(
    old_fact_id: str,
    new_fact_id: str,
    *,
    anchor: str | datetime,
    actor: str = "",
    reason: str = "",
    session: Session | None = None,
) -> dict:
    """更漏（ADR-0048 / 票 02）：原子事实迟到更正（supersede）。

    1. 将旧事实 old_fact.valid_to 锚定至更正时间点 anchor；
       - 若 anchor < old_fact.valid_from，遵循 I3 钳制至 valid_from（防倒挂脏写）；
    2. 将新事实 new_fact.valid_from 锚定至更正时间点 anchor；
    3. 写入审计事件（action="supersede"）；
    4. 保证在 historical as_of 检索切片中前后时段认知严格隔离，防未来知识渗透。
    """
    from lantai.models.tables import FactAtomic
    from lantai.retrieval.temporal import _ensure_utc

    def _run(s: Session) -> dict:
        f_old = s.get(FactAtomic, old_fact_id)
        if f_old is None:
            return {"ok": False, "error": f"old fact not found: {old_fact_id}"}
        f_new = s.get(FactAtomic, new_fact_id)
        if f_new is None:
            return {"ok": False, "error": f"new fact not found: {new_fact_id}"}

        dt_anchor = _ensure_utc(anchor)
        # I3 时态防倒挂校验与钳制
        if f_old.valid_from:
            dt_vf = _ensure_utc(f_old.valid_from)
            if dt_anchor < dt_vf:
                dt_anchor = dt_vf

        anchor_iso = iso_utc(dt_anchor)
        f_old.valid_to = anchor_iso
        f_new.valid_from = anchor_iso
        s.add_all([f_old, f_new])

        audit_event(
            s,
            memory_id=f_old.source_memory_id or f_old.id,
            action="supersede",
            actor=actor,
            reason=f"genglou:supersede_fact_atomic:{reason}",
            content=f"{f_old.statement} -> {f_new.statement} @ {anchor_iso}",
        )
        s.commit()
        return {
            "ok": True,
            "old_fact_id": old_fact_id,
            "new_fact_id": new_fact_id,
            "anchor": anchor_iso,
        }

    if session is not None:
        return _run(session)
    with db.get_session() as s:
        return _run(s)
