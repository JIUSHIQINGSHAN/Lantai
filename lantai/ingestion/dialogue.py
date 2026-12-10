"""对话写通道（Ticket 01）——让记忆从对话中自动长出来

复用现有 rawdocument → memorycandidate 链，不新建存储、
不改 fastpath / gate 语义：

1. fastpath 白名单直通（"记住：X" / 自我声明 / 偏好表达）——绕过 LLM 提取
2. 闲聊（过短 / 纯社交结束语）——直接 rejected（沙汰，ADR-0026，不进待审队列）
3. 其余文本——LLM 提取建候选（status=new，走现有 gate 分层）；
   低置信度 / 提取失败（上游 502）→ 候选进待审队列，不丢数据
"""

import contextlib
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from lantai.core.attribution import Attribution, resolve_attribution
from lantai.core.ids import new_id
from lantai.core.provenance import (
    PROVENANCE_PROMPT_DIALOGUE_CHITCHAT,
    PROVENANCE_PROMPT_DIALOGUE_FASTPATH,
    PROVENANCE_PROMPT_DIALOGUE_IMPORT,
    PROVENANCE_PROMPT_EXTRACT,
    make_provenance,
)
from lantai.core.settings import settings
from lantai.core.text import truncate_codepoints
from lantai.core.time import ensure_aware, iso_utc, utcnow
from lantai.gate.prefilter import NO_MEMORY_PATTERNS
from lantai.models.tables import MemoryCandidate, RawDocument
from lantai.observability.ingest_events import (
    candidate_outcome,
    ingest_attempt,
    record_ingest_outcome,
    start_ingest_event,
)
from lantai.parsing.extractor import extract_candidate
from lantai.parsing.fastpath import fastpath_check
from lantai.storage import db

logger = logging.getLogger("lantai.ingestion")


class DialogueDisabledError(ValueError):
    """对话通道被 `DIALOGUE_ENABLED=false` 整体关闭（票 43：接线死开关）。

    继承 ValueError：MCP 分发器与导入的逐条计数（宁 miss 不脏写）经既有
    异常面自动获得；REST 侧在路由层按更具体类型译 409（服务端配置拒绝，
    非调用方输入问题，不得落 422 滥用口径）。
    """


def assert_dialogue_enabled() -> None:
    """通道开关单一真源：四个入口（REST/MCP/潜移/导入）统一经此 guard，
    禁止各入口散写判据（票 43）。关闭时留痕后拒绝——防「静默不跑」新病灶
    （口径同票 34 跳过留痕）。"""
    if settings.DIALOGUE_ENABLED:
        return
    logger.warning("对话摄取被 DIALOGUE_ENABLED=false 阻断（通道整体关闭，票 43）")
    raise DialogueDisabledError("dialogue channel disabled (DIALOGUE_ENABLED=false)")


# 对话入口的 lane 预判（宽松 search；fastpath 整段 match 语义保持不变）
_PREFERENCE_RE = re.compile(r"我.{0,8}?(?:喜欢|不喜欢|讨厌|偏爱|偏好)")
_FACT_RE = re.compile(r"^我是|^我叫|我的(?:名字|生日|年龄|地址|电话|邮箱)|我住在|我来自")


def _guess_lane(text: str) -> str:
    """对话文本 lane 启发式：偏好 / 事实 / 默认 general。"""
    if _PREFERENCE_RE.search(text):
        return "preference"
    if _FACT_RE.search(text):
        return "fact"
    return "general"


def _is_chitchat(text: str) -> bool:
    """闲聊判断：过短或纯社交结束语 → 不进记忆库。"""
    t = text.strip()
    if len(t) < settings.DIALOGUE_MIN_CHARS:
        return True
    return bool(NO_MEMORY_PATTERNS.match(t))


def ingest_dialogue(
    text: str,
    *,
    user_id: str = "default",
    source: str = "dialogue",
    created_at=None,
    session_id: str = "",
    turn: int | None = None,
    attribution: dict | Attribution | None = None,
    tenant_id: str | None = None,
    agent_id: str | None = None,
    federation_id: str | None = None,
    _ingest_event_id: str | None = None,
) -> dict:
    """Receive one logical dialogue and keep its event through all later stages.

    缺表自愈（v0.70 起扩到本层，票 90 延伸）：真实库可能滞后于代码 schema，
    首次写入即 ``no such table``。此前只有 stdio 钩子内联处理这件事，HTTP
    的 ``/dialogue`` / ``/dialogue/async`` 直接 500。自愈收敛到
    ``lantai.storage.schema_guard`` 后，本函数在缺表时补跑一次 ``init_db``
    再重试一次；非缺表错误原样上抛（调用方决定 422/409/5xx 或 ``ok=False``）。
    重试只发生在「事务整体未提交」的缺表错误上，不会重复落已提交的候选。
    """
    try:
        return _ingest_dialogue_entry(
            text,
            user_id=user_id,
            source=source,
            created_at=created_at,
            session_id=session_id,
            turn=turn,
            attribution=attribution,
            tenant_id=tenant_id,
            agent_id=agent_id,
            federation_id=federation_id,
            _ingest_event_id=_ingest_event_id,
        )
    except OperationalError as exc:
        from lantai.storage.schema_guard import heal_missing_schema, is_missing_table_error

        if not is_missing_table_error(exc):
            raise
        logger.warning("对话摄取命中缺失表，补跑 init_db 后重试一次: %s", exc)
        # 修复自身失败不在这里吞掉：随后重试会原样再撞缺表，由调用方如实上报。
        with contextlib.suppress(Exception):
            heal_missing_schema()
        return _ingest_dialogue_entry(
            text,
            user_id=user_id,
            source=source,
            created_at=created_at,
            session_id=session_id,
            turn=turn,
            attribution=attribution,
            tenant_id=tenant_id,
            agent_id=agent_id,
            federation_id=federation_id,
            _ingest_event_id=_ingest_event_id,
        )


def _ingest_dialogue_entry(
    text: str,
    *,
    user_id: str = "default",
    source: str = "dialogue",
    created_at=None,
    session_id: str = "",
    turn: int | None = None,
    attribution: dict | Attribution | None = None,
    tenant_id: str | None = None,
    agent_id: str | None = None,
    federation_id: str | None = None,
    _ingest_event_id: str | None = None,
) -> dict:
    context = resolve_attribution(session_id, attribution)
    event_id = start_ingest_event(
        channel="dialogue",
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        session_id=session_id,
        attribution=attribution,
        event_id=_ingest_event_id,
    )
    with ingest_attempt([event_id]):
        result = _ingest_dialogue(
            text,
            user_id=user_id,
            source=source,
            created_at=created_at,
            session_id=context["session_id"] or "",
            turn=turn,
            ingest_event_ids=[event_id],
            tenant_id=tenant_id,
            agent_id=agent_id,
            federation_id=federation_id,
        )
    return {**result, "ingest_event_id": event_id}


def _ingest_dialogue(
    text: str,
    *,
    user_id: str = "default",
    source: str = "dialogue",
    created_at=None,
    session_id: str = "",
    turn: int | None = None,
    ingest_event_ids: list[str] | None = None,
    tenant_id: str | None = None,
    agent_id: str | None = None,
    federation_id: str | None = None,
) -> dict:
    """对话文本 → 现有提取链。

    created_at：冷启动导入时传原始消息时间戳——无偏移按 UTC 解释、带偏移
    归一 UTC；RawDocument/MemoryCandidate 用该时刻，provenance.prompt=
    dialogue-session-import，随演化链继承到 MemoryItem（时间线不压平）。

    session_id / turn：来源链显式透传（v022 票据 01，上游 aiduMEI v21.2
    教训：隐式通道靠不住，出身必须由写入方显式落列）——落
    MemoryCandidate.session_id 列与 provenance.origin_*，随
    proposal → MemoryItem 全链继承；不传则如实留空（NULL），不猜测。

    返回 {"ingested", "candidate_id", "fastpath", "lane", "status"}
    status：fastpath（直通）/ new（待 evolve gate 分层）/
    pending_review（低置信度 / 提取失败兜底；闲聊直接 rejected）
    """
    prepared = prepare_dialogue(
        text,
        source=source,
        created_at=created_at,
        session_id=session_id,
        turn=turn,
    )
    with db.get_session() as session:
        result = persist_prepared_dialogue(
            session,
            prepared,
            user_id=user_id,
            source=source,
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id=agent_id,
            federation_id=federation_id,
            ingest_event_ids=ingest_event_ids,
        )
        session.commit()
        return result


@dataclass(frozen=True, slots=True)
class PreparedDialogue:
    text: str
    created_at: datetime | None
    lane: str
    fp_data: dict | None
    initial_status: str
    secret_hits: list[str]
    origin_extra: dict


def prepare_dialogue(
    text: str,
    *,
    source: str = "dialogue",
    created_at=None,
    session_id: str = "",
    turn: int | None = None,
    prompt_overrides: dict[str, str] | None = None,
) -> PreparedDialogue:
    """Run all non-database dialogue gates and extraction before persistence."""
    assert_dialogue_enabled()
    text = (text or "").strip()
    if not text:
        raise ValueError("empty dialogue text")
    if len(text) > 50000:
        raise ValueError("dialogue text too long (max 50000)")
    from lantai.security.injection_guard import assert_no_prompt_injection

    assert_no_prompt_injection(text)
    from lantai.security.secret_guard import detect_secret_shapes, redact_secret_text

    secret_hits = detect_secret_shapes(text)
    text = redact_secret_text(text)
    fp_data = fastpath_check(text)
    if fp_data:
        lane, initial_status = fp_data["lane"], "fastpath"
    elif _is_chitchat(text):
        lane, initial_status = "general", "rejected"
    else:
        from lantai.llm.prompts import (
            DIALOGUE_EXTRACT_SYS,
            DIALOGUE_EXTRACT_USER_TEMPLATE,
            DIALOGUE_PRIVACY_POLICY,
        )
        from lantai.services.prompt_service import get_prompt

        prompts = (
            dict(prompt_overrides)
            if prompt_overrides is not None
            else {
                "EXTRACT_SYS": get_prompt("EXTRACT_SYS", DIALOGUE_EXTRACT_SYS),
                "EXTRACT_USER_TEMPLATE": get_prompt(
                    "EXTRACT_USER_TEMPLATE", DIALOGUE_EXTRACT_USER_TEMPLATE
                ),
            }
        )
        prompts["EXTRACT_SYS"] = (
            prompts.get("EXTRACT_SYS", DIALOGUE_EXTRACT_SYS) + "\n" + DIALOGUE_PRIVACY_POLICY
        )
        prompts.setdefault("EXTRACT_USER_TEMPLATE", DIALOGUE_EXTRACT_USER_TEMPLATE)
        fp_data = extract_candidate(text[:40], text, prompt_overrides=prompts)
        lane, initial_status = _guess_lane(text), "new"

    # Keep the original aware timestamp separate from database normalization:
    # a naive/default database time is not evidence of a message's local day.
    message_time = created_at
    created_at = ensure_aware(created_at)
    origin_extra: dict = {}
    try:
        from lantai.core.time_precision import extract_message_event_time

        event_time, precision, relative = extract_message_event_time(
            text, message_time=message_time, source=source
        )
        if relative:
            origin_extra["relative_event_time"] = relative
        if event_time is not None:
            origin_extra["event_time"] = iso_utc(event_time)
            origin_extra["event_time_precision"] = precision
        else:
            origin_extra["event_time_extract_failed"] = True
    except Exception:
        origin_extra["event_time_extract_failed"] = True
        logger.warning("event_time 提取异常（dialogue），已标记 failed", exc_info=True)
    if (session_id or "").strip():
        origin_extra["origin_session_id"] = session_id.strip()
    if turn is not None:
        origin_extra["origin_turn"] = int(turn)
    if origin_extra:
        origin_extra["origin_source"] = source
    return PreparedDialogue(
        text=text,
        created_at=created_at,
        lane=lane,
        fp_data=fp_data,
        initial_status=initial_status,
        secret_hits=secret_hits,
        origin_extra=origin_extra,
    )


def persist_prepared_dialogue(
    session: Session,
    prepared: PreparedDialogue,
    *,
    user_id: str = "default",
    source: str = "dialogue",
    session_id: str = "",
    tenant_id: str | None = None,
    agent_id: str | None = None,
    federation_id: str | None = None,
    ingest_event_ids: list[str] | None = None,
    provenance_extra: dict | None = None,
) -> dict:
    """Persist one prepared dialogue using only the caller-owned session."""
    status = prepared.initial_status
    reason_code = None

    text = prepared.text
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    doc = session.exec(select(RawDocument).where(RawDocument.content_hash == content_hash)).first()
    if doc is None:
        doc_kwargs = {
            "id": new_id("doc"),
            "user_id": user_id or "default",
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "source_type": "dialogue",
            "source_id": source,
            "url": "",
            "title": text[:40],
            "content": text,
            "content_hash": content_hash,
            "meta": {"user_id": user_id, "source": source},
        }
        if prepared.created_at is not None:
            doc_kwargs["fetched_at"] = prepared.created_at
        doc = RawDocument(**doc_kwargs)
        session.add(doc)
        session.flush()

    provenance_prompt = {
        "fastpath": PROVENANCE_PROMPT_DIALOGUE_FASTPATH,
        "rejected": PROVENANCE_PROMPT_DIALOGUE_CHITCHAT,
    }.get(prepared.initial_status, PROVENANCE_PROMPT_EXTRACT)
    if prepared.created_at is not None:
        provenance_prompt = PROVENANCE_PROMPT_DIALOGUE_IMPORT
    origin_extra = {**prepared.origin_extra, **(provenance_extra or {})}
    if (session_id or "").strip():
        origin_extra.setdefault("origin_session_id", session_id.strip())
    if origin_extra:
        origin_extra.setdefault("origin_source", source)
    candidate = MemoryCandidate(
        id=new_id("cand"),
        user_id=user_id or "default",
        tenant_id=tenant_id,
        federation_id=federation_id,
        agent_id=agent_id,
        session_id=(session_id or "").strip() or None,
        document_id=doc.id,
        topic=prepared.fp_data.get("topic", []) if prepared.fp_data else [],
        summary=(prepared.fp_data.get("summary") if prepared.fp_data else None)
        or truncate_codepoints(text, 400, "..."),
        claims=prepared.fp_data.get("claims", []) if prepared.fp_data else [],
        methods=prepared.fp_data.get("methods", []) if prepared.fp_data else [],
        constraints=prepared.fp_data.get("constraints", []) if prepared.fp_data else [],
        actions=prepared.fp_data.get("actions", []) if prepared.fp_data else [],
        extractor_confidence=(
            prepared.fp_data.get("extractor_confidence", 0.0) if prepared.fp_data else 0.0
        ),
        provenance=make_provenance(provenance_prompt, extra=origin_extra or None),
        lane=prepared.lane,
        status=status,
    )
    if prepared.created_at is not None:
        candidate.created_at = prepared.created_at
    session.add(candidate)
    secret_routed = False
    if prepared.initial_status in ("new", "fastpath"):
        routed = _secret_guard_route(
            {
                "candidate_id": candidate.id,
                "status": candidate.status,
                "_candidate": candidate,
                "_session": session,
                "_event_ids": ingest_event_ids,
            },
            prepared.secret_hits,
        )
        status = routed["status"]
        secret_routed = status == "pending_review"

    if not secret_routed and prepared.initial_status == "new":
        confidence = prepared.fp_data["extractor_confidence"]
        if confidence < settings.DIALOGUE_MIN_EXTRACTOR_CONF:
            if confidence < settings.CANDIDATE_MIN_CONFIDENCE:
                status, reason_code = "rejected", "candidate_rejected"
            else:
                status, reason_code = "pending_review", "candidate_pending"
    candidate.status = status
    if status == "pending_review" and not secret_routed:
        candidate.review_due_at = utcnow() + timedelta(days=settings.CANDIDATE_TTL_DAYS)
    session.add(candidate)
    if not secret_routed:
        record_ingest_outcome(
            session,
            event_ids=ingest_event_ids,
            candidate_id=candidate.id,
            outcome=candidate_outcome(candidate.status),
            reason_code=reason_code,
        )
    return {
        "ingested": True,
        "candidate_id": candidate.id,
        "fastpath": prepared.initial_status == "fastpath",
        "lane": prepared.lane,
        "status": candidate.status,
    }


def _secret_guard_route(result: dict, secret_hits: list[str]) -> dict:
    """Keep dialogue on the shared secret-guard router without leaving its session."""
    from lantai.security.secret_guard import route_secret_hits

    return route_secret_hits(result, secret_hits)
