import math
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import or_
from sqlmodel import delete, select

from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.core.provenance import PROVENANCE_PROMPT_DIALOGUE_IMPORT
from lantai.core.settings import settings
from lantai.core.time import parse_iso_utc, utcnow
from lantai.llm.client import embed
from lantai.memory.decay_class import infer_decay_class
from lantai.models.enums import MemoryTier, ProposalStatus
from lantai.models.tables import (
    Evidence,
    MemoryCandidate,
    MemoryCheckpoint,
    MemoryEdge,
    MemoryItem,
    MemoryProposal,
)
from lantai.observability.ingest_events import record_ingest_outcome
from lantai.retrieval.hybrid import delete_memory_item, index_memory_item
from lantai.security.injection_guard import check_prompt_injection
from lantai.storage import db
from lantai.storage.cas import atomic_update, cas_update
from lantai.storage.fts import sync_fts

# 提案类型白名单（票据 `.scratch/proposal-type-whitelist/`）：
# apply_proposal 的末行兜底 `elif proposal_type == "add" or not existing:`
# 会吞掉任何未知类型——新建记忆 + trigger 记 gate + 多出 supports 边，
# 而提案本想做的事一件没做。故类型必须显式枚举，不认识的即拒绝。
# consolidation 由 consolidation_service 直写产生，必须含；
# 与 reflector._VALID_TYPES 的差异（后者无 consolidation）是两者产出面不同。
VALID_PROPOSAL_TYPES = {"add", "update", "merge", "deprecate", "consolidation"}

# 獬豸二阶闸的适用类型：这四类的 apply 都把 proposed_patch.content 写成记忆
# 正文（第二手 LLM 文本，可能携带从对话里引渡的载荷）。deprecate 只归档不写
# 正文，闸它只会误伤（patch.content 字段对 deprecate 无写入意义）。
_XIEZHI_CONTENT_TYPES = ("add", "update", "merge", "consolidation")


def _xiezhi_reject_if_injection(prop: MemoryProposal, text: str) -> dict | None:
    """獬豸二阶闸（v0.68 票 14）：patch 正文命中注入 → 提案落终态 REJECTED。

    命中**不抛出**：run_evolve_once / run_pending_proposals 的批循环没有逐条
    保护，异常会炸整批；转 REJECTED 终态与 stale 硬门同构（终态防 livelock），
    同批其它提案照常 apply。宁 miss 不脏写，不清洗不截断不改一字。
    """
    if not text or prop.proposal_type not in _XIEZHI_CONTENT_TYPES:
        return None
    if not settings.INJECTION_GUARD_ENABLED:
        return None
    hit, layer = check_prompt_injection(text)
    if not hit:
        return None
    reason = f"injection guard (layer={layer}): patch content rejected by xiezhi"
    logger.warning(
        "提案 %s apply 拒绝：%s（type=%s，宁 miss 不脏写）", prop.id, reason, prop.proposal_type
    )
    return _reject_proposal(prop, reason, {"layer": layer})


def _make_checkpoint(session, mem: MemoryItem, before: dict, proposal_id: str, trigger: str):
    session.add(
        MemoryCheckpoint(
            id=new_id("ckpt"),
            memory_id=mem.id,
            version=mem.version,
            before=before,
            after=mem.model_dump(mode="json"),
            proposal_id=proposal_id,
            trigger=trigger,
        )
    )


def _reject_proposal(prop: MemoryProposal, reason: str, detail: dict | None = None) -> dict:
    """提案落终态 REJECTED（含 decided_at 与 decision_reason）并提交，返回拒绝结果。

    口径同 ADR-0050 决策 3 的 stale 硬门：apply 若仅早退而不改状态，
    decide_proposal 先置的 APPROVED 将永留，evolve_worker.run_pending_proposals
    （专捞 APPROVED）每轮重试每次失败＝livelock。故拒绝必须是**终态落库**。
    decided_at（ADR-0053）：拒绝即系统裁决时刻，与人工 reject 同口径。
    """
    prop.status = ProposalStatus.REJECTED
    prop.decision_reason = reason
    prop.decided_at = utcnow()
    return {"ok": False, "reason": reason, "detail": detail or {}}


def _commit_rejection(session, prop: MemoryProposal) -> None:
    session.add(prop)
    record_ingest_outcome(
        session, proposal_id=prop.id, outcome="rejected", reason_code="proposal_rejected"
    )
    session.commit()


def _resolve_update_target(s, prop: MemoryProposal, key: str | None) -> tuple[object, str]:
    """为 update / merge / deprecate 解析**唯一** active 目标。

    返回 (existing_or_None, refusal_reason)。refusal_reason 非空即须拒绝。

    寻址口径（票据 `.scratch/proposal-target-gap/issues/02-*.md`，实证真实开发库
    72 条非 add 提案中 43% 目标寻址失败后静默落入 add 分支新建平行记忆、
    24% key 多义时任取其一）：
    1. `target_memory_id` 指向 active 记忆 → 用之（reflect 路径的正规来源）；
    2. 否则按 `key` 查 active 记忆：**恰好一条** → 用之，并回填
       `prop.target_memory_id`（留痕本次寻址，供审计追溯）；
    3. 零条 → 拒绝「目标不存在」。多义 → 拒绝并列全部候选 id 交人工裁决，
       **不任取其一**（`MemoryItem.key` 无 unique 约束，`.first()` 无 order_by
       取哪条由执行计划决定，属静默改错目标）。

    宁 miss 不脏写：猜不中就不写，绝不降级为 add 新建平行记忆。
    """
    if prop.target_memory_id:
        existing = s.get(MemoryItem, prop.target_memory_id)
        if existing is not None and existing.status == "active":
            return existing, ""
        return None, "target memory not active"

    if not key:
        return None, "no target: neither target_memory_id nor proposed_patch.key"

    candidates = s.exec(
        select(MemoryItem).where(MemoryItem.key == key, MemoryItem.status == "active")
    ).all()
    if len(candidates) == 1:
        # key 回退解析成功：回填 target 留痕（原字段为空即「未记录」的事实状态，
        # 此处是系统解析结果而非猜测，故如实补记）
        prop.target_memory_id = candidates[0].id
        s.add(prop)
        return candidates[0], ""
    if len(candidates) > 1:
        return None, f"ambiguous target: key {key!r} matches {len(candidates)} active memories"
    return None, f"target not found: no active memory with key {key!r}"


def _target_ids(prop: MemoryProposal) -> list[str]:
    """本提案要**写**的全部目标 id（寻址字段全来自 LLM 输出，见票 16）。

    三类寻址字段都要算进去，一个都不能漏：
    - `target_memory_id`：reflect/向量/寻址硬门的正规来源；
    - `evidence_ids`：merge 证据环与 consolidation 折叠的**删除对象**，
      add 分支则为它建 supports 边；
    - `proposed_patch["key"]`：`_resolve_update_target` 的 key 回退解析结果
      （`target_memory_id` 为空时它才是真正的目标，单看前者判不出问题）。

    去重保序：同一 id 既是 target 又是 evidence 是常见形状（merge 的自引用）。
    """
    ids: list[str] = []
    if prop.target_memory_id:
        ids.append(prop.target_memory_id)
    for eid in prop.evidence_ids or []:
        if eid and eid not in ids:
            ids.append(eid)
    key = (prop.proposed_patch or {}).get("key")
    if key and not prop.target_memory_id:
        # key 只在 target 为空时参与寻址（`_resolve_update_target` 的优先级）
        ids.append(f"__key__{key}")
    return ids


def _ensure_targets_owned(s, prop: MemoryProposal, principal) -> str:
    """apply 边界的归属硬门（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）。

    **为什么是一道门而不是逐个 `session.get` 后补判定**：merge / consolidation
    一次写多个目标。逐条补判定时，evidence 环那条照样能删别人的记忆（票 14 的
    rejecter 就是这么漏的），或者先把自己的应用了、再把别人的跳过了——半 apply
    比不 apply 更脏（A 的记忆已被折叠且没有 undo）。故在动手之前**一次性**解析
    全部目标 id 并统一校验，任一条不属于即整体拒绝。

    返回空串 = 全部通过；否则返回拒绝理由（调用方落 REJECTED + 留痕）。

    归属口径同前 14 票：admin / `principal=None` 全不过滤（worker/CLI/scheduler
    收窄成空转会让演化与遗忘整体停摆）；非 admin 要求 `user_id == viewer`
    或 `user_id IS NULL`（真实库 636/657 行是 NULL 属主，判不可见会让单人部署
    整体空转——NULL 是「未记录」不是「属于所有人」）。
    """
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return ""
    from lantai.core.acl import viewer_of

    viewer = viewer_of(principal)
    ids = _target_ids(prop)
    if not ids:
        return ""
    rows = s.exec(select(MemoryItem).where(MemoryItem.id.in_(ids))).all()
    by_id = {m.id: m for m in rows}
    # key 回退：按 key 查 active 记忆（与 _resolve_update_target 同口径）。
    # 必须在 SQL 层做，因为这条路径本来就没有 target_memory_id 可判。
    key_ids = [i[len("__key__") :] for i in ids if i.startswith("__key__")]
    if key_ids:
        for m in s.exec(
            select(MemoryItem).where(MemoryItem.key.in_(key_ids), MemoryItem.status == "active")
        ).all():
            by_id.setdefault(m.id, m)
    foreign = [mid for mid, m in by_id.items() if (m.user_id or None) not in (None, viewer)]
    if foreign:
        return (
            f"target not owned: {len(foreign)} of {len(ids)} target(s) belong to "
            f"another user (宁 miss 不脏写，不降级为 add)"
        )
    # 目标 id 一个都没解析到：不在这里拒绝——寻址硬门会按自己的口径报
    # 「target not found」/「ambiguous」（那两条的拒绝理由信息量更大）。
    return ""


def _is_datetime_column(name: str) -> bool:
    """MemoryItem 字段是否 datetime 型列（含 Optional[datetime]）。

    rollback 快照还原用：`prev.after` 是 `model_dump(mode="json")` 的 JSON
    形态（datetime→ISO 串），还原时只对该形态的字段做 parse_iso_utc。
    """
    info = MemoryItem.model_fields.get(name)
    if info is None:
        return False
    ann = info.annotation
    return ann is datetime or datetime in getattr(ann, "__args__", ())


# 票 36：rollback 还原循环排除的生命周期/治理字段——状态迁移只能走各自的门
# （retract/unretract admin-only/archive/知命状态机 ADR-0081），回滚是「内容
# 版本回滚」不是「生命周期倒带」（checkpoint 词汇表语义同此口径）。retract
# 不打 checkpoint、不 bump version，撤回后最新 checkpoint 的 after.status 恒
# 为撤回前的 "active"——不排除则撤回可被 rollback 复活，绕过 admin-only
# unretract 门（ADR-0047 笔削四分法：主张错误即全检索面禁用、不可自动复活）。
_LIFECYCLE_FIELDS = frozenset(
    {
        "status",
        "lifecycle_status",
        "superseded_by",
        "weakened_at",
        "superseded_at",
        "retired_at",
    }
)


def apply_proposal(proposal_id: str, principal=None, *, xiezhi_bypass: bool = False) -> dict:
    """应用提案。

    `principal`（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）：apply 是
    **写**不是读，而三个寻址字段（`target_memory_id` / `evidence_ids` /
    `proposed_patch["key"]`）全部来自 LLM 输出——curator 回一个别人的记忆 id，
    这里就按主键直读然后改写它（deprecate 归档、merge 证据环从 FTS 与向量库
    除名、consolidation 折叠），且都没有 undo 入口。故在动手之前一次性校验
    全部目标归属，任一条不属于即整体拒绝。口径同前 14 票：admin /
    `principal=None`（worker/CLI/scheduler）不过滤。

    `xiezhi_bypass`（v0.68 票 14）：跳过注入二阶闸。**仅供评测仪器存桩**
    ——staged_eval 的围栏逃逸探针必须以注入载荷形态入库才能度量下游
    `neutralize_fence_escapes` 的正确行为；生产调用方一律缺省 False，
    传 True 需在调用点留注释说明仪器语义。
    """
    with db.get_session() as s:
        prop = s.get(MemoryProposal, proposal_id)
        # 可应用状态：PENDING（evolve 自动路径）或 APPROVED（人工审批/补跑路径）
        if not prop or prop.status not in (ProposalStatus.PENDING, ProposalStatus.APPROVED):
            return {"ok": False, "reason": "not applicable"}

        # ── 归属硬门（先于一切分支，见 docstring）──────────────────────
        # 放在类型白名单之前：越权与「类型不合法」是两件事，但越权更严重，
        # 且此时一个字段都还没解析过，是全链唯一「还没写任何东西」的时刻。
        refusal = _ensure_targets_owned(s, prop, principal)
        if refusal:
            logger.warning(
                "提案 %s apply 拒绝：%s（type=%s，宁 miss 不脏写，不降级为 add）",
                prop.id,
                refusal,
                prop.proposal_type,
            )
            out = _reject_proposal(prop, refusal)
            _commit_rejection(s, prop)
            return out

        patch = prop.proposed_patch
        mem_type = patch.get("memory_type", "semantic")
        key = patch.get("key")
        content = patch.get("content", "")
        lane = patch.get("lane", settings.DEFAULT_LANE)

        # ── 类型白名单硬门 ──────────────────────────────────────────
        # 不认识的类型一律拒绝，**不落入下方 add 兜底分支**：那会新建一条
        # 平行记忆、trigger 记 gate、多出 supports 边与 Evidence，而提案
        # 本想做的事（折叠/拆分/关联……）一件没做——脏写且不可逆。
        # 与下方目标寻址硬门同构：显式 REJECTED + 留痕，宁 miss 不脏写。
        if prop.proposal_type not in VALID_PROPOSAL_TYPES:
            reason = f"unknown proposal_type: {prop.proposal_type!r}"
            logger.warning(
                "提案 %s apply 拒绝：%s（合法类型 %s，宁 miss 不脏写，不降级为 add）",
                prop.id,
                reason,
                sorted(VALID_PROPOSAL_TYPES),
            )
            out = _reject_proposal(prop, reason)
            _commit_rejection(s, prop)
            return out

        # ── 目标寻址硬门（update / merge / deprecate）──────────────────
        # add 本就不该有目标；consolidation 的主记忆是新建实体、碎片由 evidence_ids
        # 寻址，均不经此门。其余三类解析不到唯一 active 目标即显式拒绝，
        # 不落入下方 add 分支新建平行记忆（新旧矛盾并存即脏写）。
        needs_target = prop.proposal_type in ("update", "merge", "deprecate")
        existing = None
        if needs_target:
            existing, refusal = _resolve_update_target(s, prop, key)
            if refusal:
                detail = None
                if refusal.startswith("ambiguous target"):
                    cands = s.exec(
                        select(MemoryItem).where(
                            MemoryItem.key == key, MemoryItem.status == "active"
                        )
                    ).all()
                    detail = {"candidates": [m.id for m in cands]}
                logger.warning(
                    "提案 %s apply 拒绝：%s（type=%s，宁 miss 不脏写，不降级为 add）",
                    prop.id,
                    refusal,
                    prop.proposal_type,
                )
                out = _reject_proposal(prop, refusal, detail)
                _commit_rejection(s, prop)
                return out
        else:
            # add / consolidation 保持原有寻址（target 命中或 key 回退，取首个）
            if prop.target_memory_id:
                existing = s.get(MemoryItem, prop.target_memory_id)
                if existing and existing.status != "active":
                    existing = None
            if existing is None and key:
                existing = s.exec(
                    select(MemoryItem).where(MemoryItem.key == key, MemoryItem.status == "active")
                ).first()
            if existing is not None and prop.proposal_type == "add":
                out = _reject_proposal(
                    prop,
                    "add 的 key 已有 active 记忆,待人工复核(宁 miss 不脏写,不新建平行记忆)",
                    {"existing_id": existing.id},
                )
                _commit_rejection(s, prop)
                return out

        relative_update = None
        if (
            existing
            and prop.proposal_type in ("update", "merge")
            and (content or prop.proposal_type == "update")
        ):
            relative = (prop.provenance or {}).get("relative_event_time")
            old_relative = (existing.provenance or {}).get("relative_event_time")
            if relative or old_relative:
                if not content:
                    out = _reject_proposal(prop, "empty relative event update")
                    _commit_rejection(s, prop)
                    return out
                from lantai.core.time_precision import validate_event_time_pair

                # Replaced content must never inherit a previous relative date/anchor.
                provenance = {**(existing.provenance or {}), **(prop.provenance or {})}
                provenance.pop("relative_event_time", None)
                event, precision = patch.get("event_time"), patch.get("event_time_precision", "")
                try:
                    event = parse_iso_utc(event) if isinstance(event, str) else event
                    valid = (
                        event is None or isinstance(event, datetime)
                    ) and validate_event_time_pair(event, precision)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    valid = False
                if not valid:
                    out = _reject_proposal(prop, "invalid event_time pair (I1)")
                    _commit_rejection(s, prop)
                    return out
                if relative:
                    from lantai.core.time_precision import extract_relative_event_time

                    try:
                        extracted, extracted_precision, source = extract_relative_event_time(
                            content,
                            message_time=datetime.fromisoformat(relative["anchor"]),
                            source=relative["anchor_source"],
                        )
                        valid = (
                            source
                            and extracted == event
                            and extracted_precision == precision
                            and source == relative
                        )
                    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                        valid = False
                    if not valid:
                        out = _reject_proposal(prop, "invalid relative event source")
                        _commit_rejection(s, prop)
                        return out
                    provenance["relative_event_time"] = source
                relative_update = (event, precision, provenance)

        # ── 獬豸二阶闸（v0.68 票 14）────────────────────────────────
        # 四个写内容分支（update/merge/consolidation/add）的正文都取自
        # proposed_patch——LLM 二手文本。闸位在 embed 之前、任何写库之前：
        # 命中即 REJECTED 终态（不抛出，批循环不炸），同批其它提案照常。
        # xiezhi_bypass 仅供评测仪器（lantai/eval/staged.py 存桩对抗样本、
        # 度量下游围栏中性化）显式传 True——生产调用方禁用。
        out = None if xiezhi_bypass else _xiezhi_reject_if_injection(prop, content)
        if out is not None:
            _commit_rejection(s, prop)
            return out

        # 只有真会把 content 写进向量库的分支才算 embedding（2026-11-24 优化）：
        # deprecate 只归档不写正文（下面 deprecate 分支连 `emb` 都不引用），
        # merge 用的是既有正文的 `emb2`——此前无条件 embed 让这两类提案白跑
        # 一次外部网络往返（还带 tenacity 3 次重试的可能），且发生在下方 CAS
        # 认领**之前**，正是票 22 S3 想缩短的「评估→认领」竞态窗。
        # 回归锁：tests/test_opt_candidate_flow_smoke.py（含 add 反向保险）。
        emb: list = []
        if content and prop.proposal_type != "deprecate":
            emb = embed([content])[0]
        # 票 22 S3：apply 认领——「pending|approved → applied」条件 UPDATE 作为
        # 本事务第一条 DML。此前状态门检查后隔 embed 网络往返才提交 APPLIED，
        # REST decide 内联 × run_pending_proposals 定时逐条 × evolve/reflect
        # 自动应用并发双跑各自落库（add 双平行记忆 / update checkpoint 重号 /
        # consolidation 双主记忆——stale 硬门查的是自己 session 的快照，挡不住
        # 并发另一路）。认领放在 embed 之后（方案 A：先无事务评估、后短事务
        # 条件提交——网络调用不持写锁），rowcount=0 即并发败方：不写任何内容
        # 直接让路；胜方回滚（含异常路径）认领一并撤销，无中间态残留。
        claimed = cas_update(
            s,
            MemoryProposal,
            prop.id,
            {"status": [ProposalStatus.PENDING, ProposalStatus.APPROVED]},
            {"status": ProposalStatus.APPLIED, "applied_at": utcnow()},
        )
        if claimed != 1:
            logger.warning(
                "提案 %s apply 认领失败：状态已被并发改写，跳过（并发胜方已落库）", prop.id
            )
            return {"ok": False, "reason": "not applicable"}
        # 分支附加返回（ADR-0050：evidence 三分缺口记入 apply 返回与日志）；其余分支为空
        apply_extra: dict = {}

        # 反思模块（spec: docs/plans/reflection-module-spec.md）：deprecate / merge 分支。
        # add/update 语义保持不动（门面铁律）；deprecate/merge 都走 checkpoint + supersedes 边。
        # 沉潜过审（ADR-0050）：consolidation 分支见下方显式 elif（必须先于 add 捕获分支）。
        if prop.proposal_type == "deprecate" and existing:
            before = existing.model_dump(mode="json")
            existing.valid_to = utcnow()
            existing.status = "archived"
            existing.version += 1
            existing.updated_at = utcnow()
            s.add(existing)
            s.flush()
            _make_checkpoint(s, existing, before, prop.id, trigger="reflect")
            if prop.evidence_ids:
                # 票 40：successor 存在性校验——evidence_ids[0] 是 LLM curator
                # 输出，幽灵 id 直接落边即脏写（同文件 consolidation 分支对照
                # 口径：「src is None → 不建边」）；幽灵边会进 reflector R1 的
                # superseded_by 映射，目标被 unarchive 复原后即被误标。
                # 提案照常留痕（deprecate 主语义不受影响），缺口留日志。
                successor = s.get(MemoryItem, prop.evidence_ids[0])
                if successor is None:
                    logger.info(
                        "deprecate %s：evidence_ids[0]=%r 不存在，跳过 supersedes 边"
                        "（宁 miss 不脏写，票 40 对齐 consolidation 口径）",
                        existing.id,
                        prop.evidence_ids[0],
                    )
                else:
                    dup = s.exec(
                        select(MemoryEdge).where(
                            MemoryEdge.relation == "supersedes",
                            MemoryEdge.source_memory_id == prop.evidence_ids[0],
                            MemoryEdge.target_memory_id == existing.id,
                        )
                    ).first()
                    if dup is None:
                        s.add(
                            MemoryEdge(
                                id=new_id("edge"),
                                source_memory_id=prop.evidence_ids[0],
                                target_memory_id=existing.id,
                                relation="supersedes",
                                confidence=prop.confidence,
                            )
                        )
            sync_fts(s, existing.id, None)
            delete_memory_item(existing.id)
        elif prop.proposal_type == "merge" and existing:
            before = existing.model_dump(mode="json")
            existing.content = content or existing.content
            if relative_update is not None:
                existing.event_time, existing.event_time_precision, existing.provenance = (
                    relative_update
                )
            existing.version += 1
            existing.updated_at = utcnow()
            existing.source_ids = list(set(existing.source_ids + prop.evidence_ids))
            s.add(existing)
            s.flush()
            _make_checkpoint(s, existing, before, prop.id, trigger="reflect")
            emb2 = embed([existing.content])[0]
            index_memory_item(
                existing.id,
                emb2,
                {
                    "key": existing.key,
                    "memory_type": existing.memory_type,
                    "lane": getattr(existing, "lane", "general") or "general",
                    "domain": getattr(existing, "domain", "user") or "user",
                    "federation_id": getattr(existing, "federation_id", "") or "",
                    "tenant_id": getattr(existing, "tenant_id", "") or "",
                    "user_id": getattr(existing, "user_id", "") or "",
                    "session_id": getattr(existing, "session_id", "") or "",
                    "agent_id": getattr(existing, "agent_id", "") or "",
                },
            )
            sync_fts(s, existing.id, existing.content)
            for eid in prop.evidence_ids:
                if eid == existing.id:
                    continue
                src = s.get(MemoryItem, eid)
                if not src or src.status != "active":
                    continue
                s.add(
                    MemoryEdge(
                        id=new_id("edge"),
                        source_memory_id=existing.id,
                        target_memory_id=src.id,
                        relation="supersedes",
                        confidence=prop.confidence,
                    )
                )
                src_before = src.model_dump(mode="json")
                src.status = "archived"
                src.version += 1
                src.updated_at = utcnow()
                s.add(src)
                _make_checkpoint(s, src, src_before, prop.id, trigger="reflect")
                sync_fts(s, src.id, None)
                delete_memory_item(src.id)
        elif prop.proposal_type == "consolidation":
            # 沉潜过审（ADR-0050/票 07）：巩固提案 apply——一个事务内主记忆落库＋碎片折叠
            # ＋supersedes 边＋逐条真实 id checkpoint＋索引同步。本分支必须显式插在 add
            # 捕获分支之前：add 分支会吞掉任何未知 proposal_type（落主记忆但不折叠碎片、
            # checkpoint 变 gate、多出 supports 边与 Evidence）。
            evidence_ids = list(dict.fromkeys(prop.evidence_ids or []))
            # stale 硬门（ADR-0050 决策 3）：任一 evidence 已 consolidated 即拒绝——
            # consolidated 只能由一次折叠产生，出现即意味存在 off 期直写产物或先行
            # apply 的重叠提案，继续执行将产出双主记忆重复召回（宁 miss 不脏写）。
            stale_hits = []
            for eid in evidence_ids:
                src = s.get(MemoryItem, eid)
                if src is not None and src.status == "consolidated":
                    stale_hits.append(eid)
            if stale_hits:
                logger.warning(
                    "巩固提案 %s apply 拒绝：evidence 已 consolidated（stale 硬门）%s",
                    prop.id,
                    stale_hits,
                )
                # 落终态 REJECTED（ADR-0050 决策 3「拒绝该提案」的终态语义）：apply 若仅
                # 早退而不改状态，decide_proposal 先置的 APPROVED 将永留，evolve_worker
                # .run_pending_proposals（专捞 APPROVED）每轮重试每次失败＝livelock。
                # 拒绝理由与命中的 evidence 一并留痕（宁 miss 不脏写、不静默）。
                prop.status = ProposalStatus.REJECTED
                prop.decision_reason = (
                    f"stale: evidence already consolidated {stale_hits}"
                    "（ADR-0050 决策 3 硬门：consolidated 只能由一次折叠产生，"
                    "继续执行将产出双主记忆重复召回）"
                )
                # decided_at（ADR-0053）：stale 硬门即系统裁决时刻，与人工 reject 同口径落值
                prop.decided_at = utcnow()
                _commit_rejection(s, prop)
                return {
                    "ok": False,
                    "reason": "stale: evidence already consolidated",
                    "detail": {"consolidated_evidence_ids": stale_hits},
                }
            patch_full = prop.proposed_patch
            raw_importance = float(patch_full.get("importance", 0.5))
            if not math.isfinite(raw_importance):
                # 票 35：生成面立法前的存量 patch 可能携带 NaN/inf——NaN 经 max/min
                # 习语会洗成 1.0（脏写），直落 SQLite 又被绑成 NULL 炸 NOT NULL。
                # 落 REJECTED 终态（同 stale 硬门口径：仅早退会把 APPROVED 永留，
                # evolve_worker 每轮重试＝livelock）。
                logger.warning(
                    "提案 %s apply 拒绝：patch importance=%r 非有限值（票 35）",
                    prop.id,
                    raw_importance,
                )
                out = _reject_proposal(
                    prop, "importance_not_finite", {"importance": raw_importance}
                )
                _commit_rejection(s, prop)
                return out
            importance = max(0.0, min(1.0, raw_importance))
            if importance != raw_importance:
                logger.warning(
                    "提案 %s patch importance=%s 越界，钳入 [0,1]（票 35）", prop.id, raw_importance
                )
            # 主记忆构造取 proposed_patch 不重推断（生成侧 _master_patch 平移现状构造：
            # decay_class 恒 semantic、decay_score=1.0、不设四元组——行为零漂移）
            master = MemoryItem(
                id=new_id("mem"),
                content=patch_full.get("content", ""),
                domain=patch_full.get("domain", "user"),
                lane=patch_full.get("lane", settings.DEFAULT_LANE),
                source_ids=list(patch_full.get("source_ids") or evidence_ids),
                confidence=float(patch_full.get("confidence", prop.confidence)),
                importance=importance,
                decay_score=1.0,
                decay_class=patch_full.get("decay_class", "semantic"),
                status="active",
                valid_from=utcnow(),  # 主张自落库起生效（票 08：写入点显式声明）
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            s.add(master)
            s.flush()
            # 主记忆为新建实体：before={} 空 dict（仿 add 分支先例），checkpoint 带真实 id
            _make_checkpoint(s, master, {}, prop.id, trigger="consolidation")
            index_memory_item(
                master.id,
                emb,
                {
                    "key": master.key,
                    "memory_type": master.memory_type,
                    "lane": getattr(master, "lane", "general") or "general",
                    "domain": getattr(master, "domain", "user") or "user",
                    "federation_id": getattr(master, "federation_id", "") or "",
                    "tenant_id": getattr(master, "tenant_id", "") or "",
                    "user_id": getattr(master, "user_id", "") or "",
                    "session_id": getattr(master, "session_id", "") or "",
                    "agent_id": getattr(master, "agent_id", "") or "",
                },
            )
            sync_fts(s, master.id, master.content)
            # 碎片现状三分（pending 期碎片并非零变更：遗忘/同周期 prune/笔削/晚更正均可
            # 变更或移除；TrustMem 不重跑，提纯基线过时风险由裁决者凭 evidence 现状判断）
            folded = edge_only = missing = 0
            for eid in evidence_ids:
                src = s.get(MemoryItem, eid)
                if src is None:
                    # 行已删除：不建边（边指向幽灵碎片即脏写），缺口留日志与返回
                    missing += 1
                    continue
                # supersedes 边（主记忆→碎片，方向同 merge 分支）；巩固不是新证据入树，
                # 不复用 add 分支的 supports 边与 Evidence
                s.add(
                    MemoryEdge(
                        id=new_id("edge"),
                        source_memory_id=master.id,
                        target_memory_id=src.id,
                        relation="supersedes",
                        confidence=prop.confidence,
                    )
                )
                if src.status == "active":
                    # 仍 active：折叠＋checkpoint（before＝apply 时刻实际现状，
                    # 非「巩固前现场」——生成时刻基线由提案 proposed_patch/provenance 承载）
                    src_before = src.model_dump(mode="json")
                    src.status = "consolidated"
                    src.version += 1
                    src.updated_at = utcnow()
                    s.add(src)
                    _make_checkpoint(s, src, src_before, prop.id, trigger="consolidation")
                    sync_fts(s, src.id, None)
                    delete_memory_item(src.id)
                    folded += 1
                else:
                    # 已 archived（或 retracted 等其他非 active 态）：仅补 supersedes 边
                    # 血缘补记，不改状态、无 checkpoint
                    edge_only += 1
            if missing or edge_only:
                logger.info(
                    "巩固提案 %s apply：主记忆 %s 落库，折叠 %d 条碎片，"
                    "%d 条已非 active 仅补血缘边，%d 条已删除不建边",
                    prop.id,
                    master.id,
                    folded,
                    edge_only,
                    missing,
                )
            else:
                logger.info(
                    "巩固提案 %s apply：主记忆 %s 落库，折叠 %d 条碎片",
                    prop.id,
                    master.id,
                    folded,
                )
            apply_extra = {
                "master_id": master.id,
                "folded": folded,
                "edge_only": edge_only,
                "evidence_missing": missing,
            }
        elif prop.proposal_type == "add" or not existing:
            source_ids = list(set(prop.evidence_ids))
            tier = (
                MemoryTier.LONG_TERM
                if len(source_ids) >= settings.PROMOTE_SEMANTIC_MIN_SOURCES
                else MemoryTier.WORKING
            )
            structure = patch.get("structure") or {}
            mem_kwargs = dict(
                id=new_id("mem"),
                memory_type=mem_type,
                key=key or content[:60],
                content=content,
                tier=tier,
                source_ids=source_ids,
                confidence=prop.confidence,
                importance=0.5,
                lane=lane,
                structure=structure,
                provenance=prop.provenance or {},
                # 不信任 proposal 携带的 metadata 覆盖 decay_class（不可信来源）；
                # 仅按内容关键词推断，显式调级走 service 层 set_decay_class（带 checkpoint）
                decay_class=infer_decay_class(key or "", content),
                # 主张自落库起生效（票 08：模型层默认 None，写入点显式声明——
                # 迁移 v21 口径「vf 必填，以 created_at 近似」的服务层对应物）
                valid_from=utcnow(),
            )
            # 冷启动导入（dialogue-session-import）：候选原始时间戳继承到
            # MemoryItem.created_at——历史会话时间线不压平到导入时刻
            src_cand = s.get(MemoryCandidate, prop.candidate_id) if prop.candidate_id else None
            if prop.provenance.get("prompt") == PROVENANCE_PROMPT_DIALOGUE_IMPORT:
                if src_cand and src_cand.created_at:
                    mem_kwargs["created_at"] = src_cand.created_at
            # 来源链继承（v022 票据 01）：出身由写入方显式声明，随
            # candidate → proposal → MemoryItem 落值；空则如实 NULL
            if src_cand is not None:
                if src_cand.session_id:
                    mem_kwargs["session_id"] = src_cand.session_id
                if src_cand.user_id:
                    mem_kwargs["user_id"] = src_cand.user_id
                if src_cand.tenant_id:
                    mem_kwargs["tenant_id"] = src_cand.tenant_id
                if getattr(src_cand, "federation_id", None):
                    mem_kwargs["federation_id"] = src_cand.federation_id
                if getattr(src_cand, "agent_id", None):
                    mem_kwargs["agent_id"] = src_cand.agent_id
                if getattr(src_cand, "shared_scope", None):
                    mem_kwargs["shared_scope"] = src_cand.shared_scope
            # 更漏（ADR-0048/票 08）：提案携带显式事件时间 → I1 校验后落列；
            # 违例拒写留痕（宁 miss 不脏写，不静默修正）
            et = patch.get("event_time")
            etp = patch.get("event_time_precision", "")
            if et is not None or etp:
                from lantai.core.time_precision import validate_event_time_pair

                if isinstance(et, str):
                    try:
                        et = parse_iso_utc(et)
                    except ValueError:
                        # 落终态 REJECTED（票 .scratch/proposal-livelock/01）：与 stale
                        # 硬门同口径。只早退不改状态的话，decide_proposal 先置的
                        # APPROVED 将永留，evolve_worker.run_pending_proposals（专捞
                        # APPROVED）每轮重试每次失败＝livelock。
                        # 宁 miss 不脏写：坏配对不静默修正，显式拒绝 + 留痕。
                        out = _reject_proposal(
                            prop,
                            "invalid event_time pair (I1)",
                            {"event_time": et, "event_time_precision": etp},
                        )
                        _commit_rejection(s, prop)
                        return out
                if not validate_event_time_pair(et, etp):
                    out = _reject_proposal(
                        prop,
                        "invalid event_time pair (I1)",
                        {"event_time": str(et), "event_time_precision": etp},
                    )
                    _commit_rejection(s, prop)
                    return out
                mem_kwargs["event_time"] = et
                mem_kwargs["event_time_precision"] = etp
            mem = MemoryItem(**mem_kwargs)
            # Skill 资产化：提案携带步骤结构 → 视为技能（procedural 永不衰减）
            if structure.get("steps"):
                mem.decay_class = "procedural"
            s.add(mem)
            s.flush()
            _make_checkpoint(s, mem, {}, prop.id, trigger="gate")
            index_memory_item(
                mem.id,
                emb,
                {
                    "key": mem.key,
                    "memory_type": mem.memory_type,
                    "lane": getattr(mem, "lane", "general") or "general",
                    "domain": getattr(mem, "domain", "user") or "user",
                    "shared_scope": getattr(mem, "shared_scope", "private") or "private",
                    "federation_id": getattr(mem, "federation_id", "") or "",
                    "tenant_id": getattr(mem, "tenant_id", "") or "",
                    "user_id": getattr(mem, "user_id", "") or "",
                    "session_id": getattr(mem, "session_id", "") or "",
                    "agent_id": getattr(mem, "agent_id", "") or "",
                },
            )
            sync_fts(s, mem.id, mem.content)
            # 自动创建关系边——用外层 session 同事务写入（独立 session 会触发 SQLite 自锁）
            for evidence_id in prop.evidence_ids:
                s.add(
                    MemoryEdge(
                        id=new_id("edge"),
                        source_memory_id=evidence_id,
                        target_memory_id=mem.id,
                        relation="supports",
                        confidence=prop.confidence,
                    )
                )
            # 闭环：新写入 MemoryItem 时为其创建对应的根证据 Evidence
            s.add(
                Evidence(
                    id=new_id("ev"),
                    tenant_id=mem.tenant_id,
                    user_id=mem.user_id,
                    agent_id=mem.agent_id,
                    session_id=mem.session_id,
                    evidence_type="proposal_applied",
                    source_memory_id=mem.id,
                    content=mem.content,
                    reliability=max(0.6, prop.confidence),
                    independence=1.0,
                    provenance=prop.provenance or {},
                    created_at=utcnow(),
                )
            )
        else:
            before = existing.model_dump(mode="json")
            existing.content = content
            if relative_update is not None:
                existing.event_time, existing.event_time_precision, existing.provenance = (
                    relative_update
                )
            existing.version += 1
            existing.updated_at = utcnow()
            existing.source_ids = list(set(existing.source_ids + prop.evidence_ids))
            existing.confidence = max(existing.confidence, prop.confidence)
            s.add(existing)
            s.flush()
            _make_checkpoint(s, existing, before, prop.id, trigger="evolve")
            index_memory_item(
                existing.id,
                emb,
                {
                    "key": existing.key,
                    "memory_type": existing.memory_type,
                    "lane": getattr(existing, "lane", "general") or "general",
                    "domain": getattr(existing, "domain", "user") or "user",
                    "federation_id": getattr(existing, "federation_id", "") or "",
                    "tenant_id": getattr(existing, "tenant_id", "") or "",
                    "user_id": getattr(existing, "user_id", "") or "",
                    "session_id": getattr(existing, "session_id", "") or "",
                    "agent_id": getattr(existing, "agent_id", "") or "",
                },
            )
            sync_fts(s, existing.id, existing.content)

        prop.status = ProposalStatus.APPLIED
        prop.applied_at = utcnow()
        s.add(prop)
        if prop.proposal_type == "consolidation":
            memory_id, outcome = master.id, "created"
        elif prop.proposal_type == "add":
            memory_id, outcome = mem.id, "created"
        else:
            memory_id = existing.id
            outcome = {"merge": "merged", "update": "updated", "deprecate": "deprecated"}[
                prop.proposal_type
            ]
        record_ingest_outcome(
            s,
            proposal_id=prop.id,
            memory_id=memory_id,
            outcome=outcome,
            reason_code="proposal_applied",
        )
        result = {"ok": True, "proposal_id": prop.id, "memory_id": memory_id, **apply_extra}
        s.commit()
        return result


def rollback(memory_id: str, principal=None) -> dict:
    """回滚记忆到上一版本（Checkpoint 快照）。

    归属（票 .scratch/readside-gaps/13）：此前只按 id 取行、一个身份都不取——
    `prev.after` 逐字段 `setattr` 覆盖，**能把别人的正文整条换成历史任意版本**，
    且没有 undo 入口。三个入口（REST / MCP / worker）共用此处，只修一处不够。
    校验复用 `acl.ensure_can_delete` 单一真源（同票 04/06/11 写侧范式）。

    `principal=None`（worker/CLI/scheduler）保持全表，与已修各票逐字一致。
    """
    with db.get_session() as s:
        ckpts = s.exec(
            select(MemoryCheckpoint)
            .where(MemoryCheckpoint.memory_id == memory_id)
            .order_by(
                MemoryCheckpoint.version.desc(),
                MemoryCheckpoint.created_at.desc(),
                MemoryCheckpoint.id.desc(),
            )
            # 只用当前版与上一版（`ckpts[1]`）——每条 checkpoint 是整条记忆的
            # `model_dump` JSON，热门记忆回滚时全量物化纯属浪费。`limit(2)`
            # 后 `len(ckpts) < 2` 的判定语义不变（排序已定，前两条即所需）。
            .limit(2)
        ).all()
        if len(ckpts) >= 2:
            previous_snapshot = ckpts[1].after
        elif (
            ckpts
            and ckpts[0].trigger == "proactive_probe_resolved"
            and ckpts[0].before.get("version") == ckpts[0].version - 1
        ):
            # 首次探颐写入已带 before；没有初始 checkpoint 也可按既有快照还原。
            previous_snapshot = ckpts[0].before
        else:
            return {"ok": False, "reason": "no previous version"}
        mem = s.get(MemoryItem, memory_id)
        if not mem:
            return {"ok": False, "reason": "memory missing"}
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
        # 票 36：撤回态守卫（同 correct_memory「retracted memory cannot be
        # corrected」同款护栏）——撤回的复活唯一合法入口是 admin-only 的
        # unretract（ADR-0047 笔削四分法）。守卫先于 CAS 认领：被拒时不写
        # 任何一行、不追加 checkpoint（不留半写）。
        from lantai.services.record_ops_service import STATUS_RETRACTED

        if mem.status == STATUS_RETRACTED:
            return {"ok": False, "reason": "retracted"}
        # 票 23：整行写回前先做入口版本 CAS（写阶段第一条 DML，对最新已提交
        # 状态求值）——checkpoint 选取与写回之间该行被并发纠错/合并推进时，
        # 陈旧快照会把对方正文整行抹掉、版本倒退重号（红测 rollback）。败方
        # 如实拒绝（宁 miss 不脏写），重试即按最新版本重新选 prev。
        entry_version = mem.version or 1
        claimed = atomic_update(
            s,
            MemoryItem,
            memory_id,
            {"version": entry_version + 1},
            MemoryItem.version == entry_version,
        )
        if not claimed:
            return {"ok": False, "reason": "memory changed since checkpoint read; retry"}
        before = mem.model_dump(mode="json")
        # 快照类型还原（票 .scratch/review-fixes-2026-10/issues/04 测试实证的另一根因）：
        # `prev.after` 是 `model_dump(mode="json")` 的 JSON 形态——datetime 字段是
        # ISO 字符串。直接 setattr 回 datetime 列会在 commit 时被 UTCDateTime
        # 绑定处理器拒写（str 非 datetime 实例），使全字段快照的回滚整笔失败。
        # 旧版本快照的无偏移字符串按项目 UTC 约定解释，带偏移字符串换算到
        # 同一 UTC 时刻；先经 `parse_iso_utc`
        # （lantai.core.time 为「时间字符串写回 datetime 列」场景的既定入口）还原；
        # 非法时间戳拒绝回滚、一个字段都不写（宁 miss 不脏写）。
        try:
            restored = {
                k: (parse_iso_utc(v) if isinstance(v, str) and _is_datetime_column(k) else v)
                for k, v in previous_snapshot.items()
            }
        except ValueError as e:
            logger.warning(
                "回滚 %s 拒绝：checkpoint 快照时间戳非法（宁 miss 不脏写）：%s", memory_id, e
            )
            return {"ok": False, "reason": f"corrupt checkpoint snapshot: {e}"}
        for k, v in restored.items():
            # version 不随快照回写：版本号由上面的入口 CAS 认领（entry+1），
            # ORM 属性须显式对齐，否则旧值搭 commit 顺车把认领号覆掉（票 23）
            if hasattr(mem, k) and k != "id" and k != "version" and k not in _LIFECYCLE_FIELDS:
                # 票 36：生命周期/治理字段同样不随快照回写（见 _LIFECYCLE_FIELDS）
                setattr(mem, k, v)
        mem.version = entry_version + 1
        mem.updated_at = utcnow()
        s.add(mem)
        _make_checkpoint(s, mem, before, proposal_id="", trigger="rollback")
        # 票 36：仅 active 行重建索引——retract「撤回即清索引」的既有语义下，
        # 复活半程不得为非 active 行重写 FTS/向量（工单修正：search_fts 无
        # status 过滤兜底，禁用在终闸——索引必须写侧守住）。archived 行索引
        # 本就保留（archive「复原零成本」），内容陈旧由 unarchive 出闸时的
        # 重同步收口（unarchive 既有 sync_fts/sync_vector_upsert）。
        index_skipped_reason = None
        vector_synced = False
        from lantai.services.record_ops_service import STATUS_RETRACTED as _RETRACTED

        if mem.status == _RETRACTED:
            # 防御臂 b 层：撤回行即便走到此处（守卫放开后）也绝不重建索引——
            # 「撤回即清索引」是写侧语义（search_fts 无 status 过滤兜底，禁用
            # 在终闸）。收口轮自审修正：跳过只限撤回行——archived 行的 archive
            # 语义是「FTS/Chroma 保留（复原零成本）」，必须随回滚内容重同步
            # （unarchive 出闸只补缺失层、不校验陈旧，跳过会让 SQL/索引错位
            # 永久残留）。
            index_skipped_reason = "retracted"
        else:
            sync_fts(s, mem.id, mem.content)
            # 向量重建（票 .scratch/review-fixes-2026-10/issues/04）：此前回滚只还原
            # SQL 与 FTS，Chroma 里仍是回滚前正文的 embedding——同文件 add/update/
            # merge/consolidation 分支均有 index_memory_item，唯 rollback 没有，回滚
            # 后语义召回错位。复用 `record_ops_service.sync_vector_upsert`（既有等价
            # 惯例：同款 index_memory_item + 8 键 metadata 契约）；失败降级留痕不静默
            # （exception 日志 + vector_synced=False 如实回报，不阻断回滚主语义，
            # 口径同笔削四分法 record_ops_service 的降级面）。延迟 import：record_ops_
            # service 亦延迟引用本模块，避免顶层循环。
            from lantai.services.record_ops_service import sync_vector_upsert

            vector_synced = sync_vector_upsert(mem.id, mem)
        s.commit()
        if not vector_synced and index_skipped_reason is None:
            logger.warning(
                "回滚 %s：向量重建失败，向量库仍为回滚前正文（SQL/FTS 已回滚，留痕不静默）",
                mem.id,
            )
        receipt = {"ok": True, "vector_synced": vector_synced}
        if index_skipped_reason is not None:
            # 契约 dict 只增键、不改形状（票 36 D 口径）
            receipt["index_skipped"] = index_skipped_reason
        return receipt


def delete_memory(memory_id: str, principal=None) -> dict:
    """删除记忆（从 SQLite + 向量存储）

    归属（票 `.scratch/readside-gaps/18`）：此前无 principal，`s.get` 取到就删。
    这是全代码库最具破坏性的操作，而调用方 `source_service.delete_document`
    会把它用在**级联目标**上——文档属于 A，不等于它指向的记忆属于 A
    （票 17 修前 `MemoryEdge` 无归属过滤，票 16 的无归属 apply 也造这种边）。
    取到行后过 `ensure_can_delete`，同票 04/06/11/13 写侧范式。

    `ok: False` 而非抛异常：service 契约是 dict（被 worker/eval/MCP 多处消费，
    形状不能动），403 语义在路由边界由 `_ok_or_raise` 翻译（同 `rollback`）。
    """
    with db.get_session() as s:
        try:
            s.connection().exec_driver_sql("BEGIN IMMEDIATE")
            mem = s.get(MemoryItem, memory_id)
            if not mem:
                return {"ok": False, "reason": "memory missing"}
            if principal is not None:
                from fastapi import HTTPException

                from lantai.core.acl import ensure_can_delete

                try:
                    ensure_can_delete(
                        principal,
                        resource_user_id=mem.user_id,
                        resource_tenant_id=mem.tenant_id,
                        lane=mem.lane,
                    )
                except HTTPException as exc:
                    return {"ok": False, "reason": f"forbidden: {exc.detail}"}
            # 完璧级联（X-01）：事实与记忆同一事务删除；任何一步失败整体回滚，记忆不删
            from lantai.services.record_ops_service import (
                audit_event,
                purge_facts_for_memory,
                sync_vector_delete,
            )
            from lantai.storage.memory_copies import (
                invalidate_deleted_source_proposal,
                memory_copy_rows,
            )

            copies = memory_copy_rows(s, {memory_id})
            for row in [*copies["evidence"], *copies["proposal"]]:
                if not row.user_id or any(
                    (getattr(row, key, None) or "") != (getattr(mem, key, None) or "")
                    for key in ("user_id", "tenant_id", "agent_id")
                ):
                    raise ValueError("linked copy owner is unknown or does not match")
            purge_facts_for_memory(s, memory_id)
            for kind, rows in copies.items():
                for row in rows:
                    if kind == "proposal":
                        invalidate_deleted_source_proposal(
                            s,
                            row,
                            source_id=memory_id,
                            actor=getattr(principal, "user_id", None) or "",
                        )
                    else:
                        s.delete(row)
            s.exec(delete(MemoryCheckpoint).where(MemoryCheckpoint.memory_id == memory_id))
            # 票 38：该记忆为任一端的全部 MemoryEdge 同事务清理——边表无外键
            # 约束（tables.py:311-325），清理靠应用层；悬空边对 admin/内部读面
            # （MCP list_edges/CLI/worker）永久可见且是边数统计噪声。双端范式
            # 照抄 eval/forgetting_quality.py（边+行+FTS 同事务删）。
            s.exec(
                delete(MemoryEdge).where(
                    or_(
                        MemoryEdge.source_memory_id == memory_id,
                        MemoryEdge.target_memory_id == memory_id,
                    )
                )
            )
            audit_event(
                s,
                memory_id=memory_id,
                action="delete",
                actor=getattr(principal, "user_id", None) or "",
                reason="internal_memory_deletion",
                content=mem.content,
                version_at=mem.version,
            )
            s.delete(mem)
            sync_fts(s, memory_id, None)
            s.commit()
        except Exception as exc:
            s.rollback()
            logger.exception("delete_memory %s: 级联删除失败，已整体回滚", memory_id)
            return {"ok": False, "reason": f"cascade delete failed, rolled back: {exc}"}
    # 向量库在 SQL 提交成功后再删：SQL 回滚时向量仍在，三处保持一致
    vector_removed = sync_vector_delete(memory_id)
    if vector_removed:
        return {"ok": True}
    return {
        "ok": True,
        "vector_cleanup_pending": [memory_id],
        "warnings": ["vector cleanup incomplete; SQL status remains authoritative"],
    }
