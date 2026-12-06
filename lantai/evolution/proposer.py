from sqlmodel import select

from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.evolution.promoter import VALID_PROPOSAL_TYPES
from lantai.llm.client import chat_json
from lantai.llm.fence import wrap_as_data
from lantai.llm.prompts import PROPOSAL_SYS
from lantai.models.enums import ProposalStatus
from lantai.models.tables import IngestEvent, MemoryCandidate, MemoryItem, MemoryProposal
from lantai.observability.ingest_events import record_ingest_outcome
from lantai.services.prompt_service import get_prompt
from lantai.storage import db
from lantai.storage.cas import cas_update

# 提案类型白名单：单一来源在 promoter.VALID_PROPOSAL_TYPES（apply 侧是最终
# 执行者，类型合法性由它定义）。此处复用而非另立一份，避免两处漂移。


def _resolve_target_id(session, target_key: str, principal=None) -> str:
    """把 LLM 返回的 target_key 解析为**唯一** active MemoryItem 的 id。

    空 / 解析不到 / 多义（`MemoryItem.key` 无 unique 约束）一律返回 ""，
    由调用方整条丢弃提案——不在这一层猜（猜即脏写）。

    归属（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）：LLM 输出是
    **不可信输入**，与 HTTP 参数同级对待。库里只有 B 的一条用这个 key 时，
    解析结果就是 B 的记忆 id——提案的 `target_memory_id` 钉在别人的记忆上，
    将来 apply 即越权写。故按归属收窄（口径同票 12 的 `_kaogong_scope`：
    `user_id == viewer OR IS NULL`，NULL 老行放行，admin / None 不过滤）。
    """
    if not target_key:
        return ""
    q = select(MemoryItem).where(MemoryItem.key == target_key, MemoryItem.status == "active")
    if principal is not None and not bool(getattr(principal, "is_admin", False)):
        from lantai.services.work_item_service import _viewer_of

        viewer = _viewer_of(principal)
        q = q.where((MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None)))
    matches = session.exec(q).all()
    return matches[0].id if len(matches) == 1 else ""


def propose_from_candidate(
    candidate_id: str, gate_result: dict, principal=None
) -> MemoryProposal | None:
    """候选 → 提案（LLM 产出 + 目标寻址 + 落库）。

    返回 `None` 表示**整条丢弃**：update/merge/deprecate 提案的 `target_key`
    解析不到唯一 active 记忆（空/无匹配/多义）。调用方须判空——
    宁 miss 不脏写，不降级为 add（那会新建平行记忆）。
    详见 `.scratch/proposal-target-gap/issues/01-*.md`。

    `principal`（票 `.scratch/proposal-apply-gaps/issues/16-*.md`）：目标
    寻址的归属边界。LLM 的 `target_key` 是不可信输入——它指向别人的记忆时
    必须整条丢弃，而不是生成一条越权提案。admin / `principal=None`
    （worker/CLI/scheduler）不过滤。
    """
    with db.get_session() as s:
        cand = s.get(MemoryCandidate, candidate_id)
        # 票 `.scratch/review-fixes-2026-10/07`：EXISTING 只拼前 20 条，全表加载
        # 是 run_evolve_once 每候选一次的 N+1 根源。limit 下推取到的就是同一批
        # 前 20 行（无 ORDER BY 的自然序两者一致），prompt 逐字不变。
        related_q = select(MemoryItem).where(MemoryItem.status == "active").limit(20)
        if principal is not None and not bool(getattr(principal, "is_admin", False)):
            from lantai.services.work_item_service import _viewer_of

            viewer = _viewer_of(principal)
            related_q = related_q.where(
                (MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None))
            )
        related = s.exec(related_q).all()
        # 票 55：候选三段与 EXISTING 行都是不可信文本直入 LLM 提示——
        # proposal_type 裁决可被正文语义级说辞操纵，全部走樊篱数据位
        # （snippet 行整行包裹：type/key/content 同属记忆派生数据）；
        # GATE 段是本服务结构化输出，不在包裹面（Answer 登记二次注入残余）。
        existing_snippets = "\n".join(
            f"- {wrap_as_data(f'({m.memory_type}) {m.key}: {m.content}')}" for m in related
        )
        user = (
            f"CANDIDATE SUMMARY:\n{wrap_as_data(cand.summary)}\n"
            f"CLAIMS:\n{wrap_as_data(cand.claims)}\nACTIONS:\n{wrap_as_data(cand.actions)}\n\n"
            f"EXISTING:\n{existing_snippets or '(none)'}\n\n"
            f"GATE:\n{gate_result}"
        )
        try:
            data = chat_json(get_prompt("PROPOSAL_SYS", PROPOSAL_SYS), user)
        except Exception:
            logger.warning(
                "候选 %s 的提案生成失败(LLM 不可用),转待审队列(宁 miss 不脏写,不伪造提案)",
                candidate_id,
                exc_info=True,
            )
            from datetime import timedelta

            from lantai.core.settings import settings
            from lantai.core.time import utcnow

            changed = cas_update(
                s,
                MemoryCandidate,
                candidate_id,
                {"status": ["new", "fastpath", "pending_review"]},
                {
                    "status": "pending_review",
                    "review_due_at": utcnow() + timedelta(days=settings.CANDIDATE_TTL_DAYS),
                },
            )
            if changed:
                record_ingest_outcome(
                    s,
                    candidate_id=candidate_id,
                    outcome="pending",
                    reason_code="proposal_unavailable",
                )
            s.commit()
            return None

        # 票 22 S1：裁决认领锁——「new|fastpath|pending_review → gated」条件
        # UPDATE 作为本流程写阶段第一条 DML（CAS 认领）。可认领集 = 三处调用方
        # 的合法前置态（worker 演化的 new/fastpath + 待审队列的 pending_review）；
        # gated/rejected 不在其中——此前 chat_json（秒级 LLM 往返）期间零隔离，
        # 并发 reject 提交后这里无条件置 gated：拒绝决定被推翻（复活），且为已
        # 拒候选生成 pending 提案。认领在 LLM 之后（方案 A：先无事务评估、后短
        # 事务条件提交），rowcount=0 即并发败方：LLM 结果弃用、不落提案、不复活；
        # 胜方回滚（含异常路径）认领一并撤销，无中间态残留。
        from lantai.services.candidate_service import CandidateStateConflict

        claimed = cas_update(
            s,
            MemoryCandidate,
            candidate_id,
            {"status": ["new", "fastpath", "pending_review"]},
            {"status": "gated"},
        )
        if claimed != 1:
            logger.warning(
                "候选 %s 提案认领失败：状态已被并发裁决改写，放弃生成提案（宁 miss 不脏写）",
                candidate_id,
            )
            raise CandidateStateConflict("candidate state changed; refresh and retry")

        # Skill 资产化：提取的 actions（步骤）沉淀为 structure，随提案落库
        # （proposer → promoter 全链路保留，否则步骤在提案应用后丢失）
        structure = {}
        if cand.actions:
            structure = {
                "name": (data.get("target_key") or cand.summary[:40]),
                "description": (cand.summary or "")[:200],
                "steps": cand.actions,
            }

        ptype = data.get("proposal_type", "add")
        # 类型白名单（票据 `.scratch/proposal-type-whitelist/`）：LLM 自由文本
        # 不构成约束——模型输出 split/link/大小写变体时，apply 侧兜底分支会把
        # 它当 add 执行（新建平行记忆 + 多出 supports 边，而本意一件没做）。
        # 对齐 reflector.propose_from_reflection 的 `_VALID_TYPES` + continue 范式。
        if ptype not in VALID_PROPOSAL_TYPES:
            logger.warning(
                "候选 %s 的提案丢弃：proposal_type %r 不在白名单 %s"
                "（宁 miss 不脏写，不降级为 add）",
                candidate_id,
                ptype,
                sorted(VALID_PROPOSAL_TYPES),
            )
            cand.status = "gated"
            s.add(cand)
            record_ingest_outcome(
                s, candidate_id=candidate_id, outcome="rejected", reason_code="proposal_discarded"
            )
            s.commit()
            return None
        # 目标寻址（票据 `.scratch/proposal-target-gap/issues/01-*.md`）：LLM 按
        # PROPOSAL_SYS 返回的是 target_key，而 MemoryProposal 寻址读的是
        # target_memory_id——不在此处解析则非 add 提案的 target 恒为 NULL，
        # 下游 promoter 只能拿 key 字符串猜（实证真实库 72 条非 add 提案中 51 条
        # 无 target，43% 因此新建平行记忆）。
        target_id = ""
        if ptype in ("update", "merge", "deprecate"):
            target_id = _resolve_target_id(s, data.get("target_key") or "", principal)
            if not target_id:
                # 解析不到唯一 active 目标 → 整条不生成（对齐 reflector.
                # propose_from_reflection 的 continue 范式，宁 miss 不脏写）。
                # **不降级为 add**：那正是平行记忆脏写的成因。
                logger.warning(
                    "候选 %s 的 %s 提案丢弃：target_key %r 解析不到唯一 active 记忆"
                    "（宁 miss 不脏写，不降级为 add）",
                    candidate_id,
                    ptype,
                    data.get("target_key") or "",
                )
                cand.status = "gated"
                s.add(cand)
                record_ingest_outcome(
                    s,
                    candidate_id=candidate_id,
                    outcome="rejected",
                    reason_code="proposal_discarded",
                )
                s.commit()
                return None
        prop = MemoryProposal(
            id=new_id("prop"),
            proposal_type=ptype,
            target_memory_id=target_id or None,
            candidate_id=candidate_id,
            evidence_ids=(
                list(dict.fromkeys(cand.provenance["source_ids"]))
                if isinstance(cand.provenance, dict)
                and isinstance(cand.provenance.get("source_ids"), list)
                and all(isinstance(item, str) for item in cand.provenance["source_ids"])
                and cand.provenance["source_ids"]
                else [cand.document_id]
            ),
            # 来源链继承（v022 票据 01）：出身随候选显式流动，不靠隐式通道
            user_id=getattr(cand, "user_id", None),
            tenant_id=getattr(cand, "tenant_id", None),
            agent_id=getattr(cand, "agent_id", None),
            session_id=getattr(cand, "session_id", None),
            reason=data.get("reason", ""),
            proposed_patch={
                "memory_type": data.get("memory_type", "semantic"),
                "key": data.get("target_key") or cand.summary[:60],
                "content": data.get("new_content", cand.summary),
                "lane": cand.lane,
                "structure": structure,
                # 更漏（ADR-0048/票 08）：候选 provenance 的显式事件时间随链透传
                # （低置信不猜——提取侧已保证只在确定性格式命中时写入）
                **(
                    {
                        "event_time": cand.provenance["event_time"],
                        "event_time_precision": cand.provenance["event_time_precision"],
                    }
                    if isinstance(cand.provenance, dict) and cand.provenance.get("event_time")
                    else {}
                ),
            },
            confidence=float(data.get("confidence", 0.5)),
            conflict_ids=[c["memory_id"] for c in gate_result.get("conflicts", [])],
            status=ProposalStatus.PENDING,
            provenance=cand.provenance or {},
        )
        s.add(prop)
        cand.status = "gated"
        s.add(cand)
        event_ids = list(
            s.exec(select(IngestEvent.id).where(IngestEvent.candidate_id == candidate_id)).all()
        )
        record_ingest_outcome(
            s,
            event_ids=event_ids,
            candidate_id=candidate_id,
            proposal_id=prop.id,
            outcome="pending",
            reason_code="proposal_pending",
        )
        s.commit()
        s.refresh(prop)
        return prop
