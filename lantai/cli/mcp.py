"""MCP Server——标准协议写操作（search/add/feedback）

与 Shell Hook 并存：Hook 做读（注入），MCP 做写（操作）
标准 MCP JSON-RPC 2.0 协议
"""

# 票 05 续15：这里原来有两条 **import 期**进程全局改写，已移进服务入口 main()：
#   1) `sys.path.insert(0, <repo>/lantai)`——注释说「让子进程无论 cwd 在哪都能 import
#      lantai」，但插进去的是包目录本身；`import lantai` 需要的是仓库根，而本文件往下
#      几行就要 `from lantai.core... import`，所以那条 insert 从没兜住它声称的场景。
#      它真正的作用是给**每个 importer**（测试进程、`scripts/release_check.py` 的 MCP
#      探针、把本模块当库用的调用方）的 sys.path 头部塞进 core/models/api/eval…
#      共 16 个影子解析名（实测，且排在 site-packages 之前），而仓库里 `from core|…`
#      平铺 import 的消费者数为 0。真实启动路径（console script `lantai-mcp`、
#      `python -m lantai.cli.mcp`）都要求包已可导入，由安装态保证，不在模块导入期补救。
#   2) `sys.stdin/stdout.reconfigure("utf-8")`——这是 stdio 服务进程的需求（见下面
#      _configure_stdio_utf8 的说明），不该发生在别人 import 的时候。
# 判据：tests/test_mcp_import_side_effects.py（子进程取证 + lantai/** 模块级写 AST 锁）。

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import warnings
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from lantai.cli.mcp_protocol import (
    CAPABILITIES_META_KEY,
    LEGACY_PROTOCOL_VERSION,
    complete_result,
    discovery_result,
    request_metadata,
    validate_metadata,
)
from lantai.core.acl import validate_optional_namespace
from lantai.core.attribution import (
    ATTRIBUTION_META_KEY,
    attribution_dict,
    parse_mcp_attribution,
    resolve_attribution,
)
from lantai.core.settings import settings as _settings
from lantai.gate.prefilter import relevance_check
from lantai.llm.fence import wrap_as_data
from lantai.mcp_app.protocol import (
    McpAppSession,
    app_resources,
    app_tools,
    client_supports_mcp_apps,
    read_app_resource,
)
from lantai.models.schemas import AddMemoryReq, FeedbackReq
from lantai.retrieval.hybrid import hybrid_search
from lantai.services.evolution_service import record_feedback_entry
from lantai.services.memory_service import add_memory

PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSION

# ── MCP 工具循环守卫（票据 .scratch/mcp-loop-guard/01，上游 f0.3++ LoopGuard 同款）──
# 解决：宿主 LLM 陷「调同一工具→失败→下轮再调」死循环，每轮烧 token、同样的错。
# 形状：同工具+参数指纹在窗口内失败达阈值 → 熔断一个冷却期；冷却结束放单个探针
# 请求（probing）——探针成功即恢复清零，失败续断。成功调用不限流；
# 在途调用永不取消。键只含 sha256 指纹，无参数原文落盘。

# 每次传输尝试都会变、但业务操作不变的顶层参数键——不剥离会把同一操作的
# 重试误判成不同操作（照抄上游 _VOLATILE_ARGUMENT_KEYS）。
_VOLATILE_ARGUMENT_KEYS = frozenset({"request_id", "trace_id", "tracking_id", "correlation_id"})


def _canonicalize_args(value: dict) -> dict:
    """剥掉传输易变键；保留业务 session 与其他嵌套参数原义。"""
    canonical = {
        str(k): v
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        if str(k).lower() not in _VOLATILE_ARGUMENT_KEYS
    }
    # Host callId changes on every retry. Only this envelope's correlation ID
    # is volatile; origin/session and nested business request_id remain distinct.
    if isinstance(canonical.get("attribution"), dict):
        canonical["attribution"] = {
            k: v for k, v in canonical["attribution"].items() if k != "request_id"
        }
    return canonical


def _fingerprint(tool: str, arguments: dict) -> str:
    raw = json.dumps(
        [str(tool), _canonicalize_args(arguments)],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass
class _GuardState:
    failures: deque = field(default_factory=deque)
    open_until: float = 0.0
    probing: bool = False


class LoopGuard:
    """有界、进程内的重复失败工具调用守卫（上游 f0.3++ 同款移植）。

    状态容量有界（capacity 淘汰最旧指纹）；全部判定线程安全（stdio 单连接
    但 handler 内部可能起线程）。时钟可注入（测试用 fake clock 驱动窗口/冷却）。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        threshold: int = 5,
        window_s: float = 60.0,
        cooldown_s: float = 30.0,
        capacity: int = 256,
        clock=time.monotonic,
    ):
        if (
            threshold < 2
            or capacity < 1
            or not all(
                isinstance(v, (int, float)) and math.isfinite(v) and v > 0
                for v in (window_s, cooldown_s)
            )
        ):
            raise ValueError("Invalid loop guard configuration")
        self.enabled = enabled
        self.threshold = threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self.capacity = capacity
        self.clock = clock
        self._states: OrderedDict[str, _GuardState] = OrderedDict()
        self._lock = threading.Lock()

    def begin(self, key: str):
        """调用前置检：返回 (token, rejection)。rejection 非 None = 应拒绝。"""
        with self._lock:
            now = self.clock()
            state = self._states.setdefault(key, _GuardState())
            self._states.move_to_end(key)
            while len(self._states) > self.capacity:
                self._states.popitem(last=False)
            if state.open_until:
                if now < state.open_until or state.probing:
                    retry_after = max(1, math.ceil(state.open_until - now))
                    return None, {
                        "code": -32005,
                        "message": f"circuit_open: retry_after={retry_after}s",
                    }
                # 冷却结束：放行本调用为单探针；探针结果决定恢复还是续断
                state.probing = True
            return (key, state, state.probing), None

    def finish(self, token, failed: bool) -> None:
        """调用后记账：failed=True 计一次失败（窗口滑动），失败满阈值断路。"""
        if token is None:
            return
        with self._lock:
            key, state, probe = token
            if self._states.get(key) is not state:
                return  # 在途期间被容量淘汰：不复活陈旧状态
            if not failed:
                state.failures.clear()
                state.open_until = 0.0
                state.probing = False
                return
            now = self.clock()
            while state.failures and state.failures[0] <= now - self.window_s:
                state.failures.popleft()
            state.failures.append(now)
            # 并发调用可能在断路后才 finish：保持有界
            while len(state.failures) > self.threshold:
                state.failures.popleft()
            if probe or len(state.failures) >= self.threshold:
                state.open_until = now + self.cooldown_s
                state.probing = False

    def cancel(self, token) -> None:
        """在途调用被取消时释放探针位，不把未完成的调用计成失败。"""
        if token is None:
            return
        with self._lock:
            key, state, probe = token
            if probe and self._states.get(key) is state:
                state.probing = False


def _get_guard() -> LoopGuard:
    """进程级守卫单例：配置取 settings（env 可覆写），值非法回落默认。"""
    global _guard_instance
    with _GUARD_INIT_LOCK:
        if _guard_instance is None:
            try:
                _guard_instance = LoopGuard(
                    enabled=_settings.MCP_LOOP_GUARD_ENABLED,
                    threshold=_settings.MCP_LOOP_GUARD_THRESHOLD,
                    window_s=_settings.MCP_LOOP_GUARD_WINDOW_S,
                    cooldown_s=_settings.MCP_LOOP_GUARD_COOLDOWN_S,
                )
            except (ValueError, OverflowError):
                _guard_instance = LoopGuard()
        return _guard_instance


_guard_instance: LoopGuard | None = None
_GUARD_INIT_LOCK = threading.Lock()

_ATTRIBUTION_TOOLS = frozenset({"add", "raw_add", "search", "add_dialogue", "dialogue_add_async"})


def _validated_attribution(value) -> dict | None:
    """Direct handlers share the strict wire validator without echoing its input."""
    try:
        return attribution_dict(value)
    except (ValueError, TypeError):
        raise ValueError("invalid attribution") from None


def _temporal_search_params(params: dict) -> dict:
    from datetime import datetime

    result = {}
    for key in ("as_of", "as_of_recorded", "time_from", "time_to"):
        value = params.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be an ISO 8601 string")
        result[key] = datetime.fromisoformat(value) if value is not None else None
    return result


def handle_search(params: dict) -> dict:
    query = params.get("query", "")
    if not isinstance(query, str) or not (1 <= len(query) <= 8000):
        raise ValueError("query must be a string of 1..8000 chars")
    top_k = params.get("top_k", 5)
    if not isinstance(top_k, int) or isinstance(top_k, bool) or not (1 <= top_k <= 100):
        raise ValueError("top_k must be an int in [1, 100]")
    namespace = validate_optional_namespace(params.get("namespace"))
    force = bool(params.get("force", False))
    # Per-call labels affect only retrieval events, never Principal/read scope.
    attribution = _validated_attribution(params.get("attribution"))
    context = resolve_attribution(params.get("session_id"), attribution)
    session_id = context["session_id"]
    log_kwargs = {"request_id": context["request_id"]} if context["request_id"] else {}
    # 归属（票 .scratch/readside-gaps/10）：MCP 没有 HTTP 鉴权层，宿主若透传
    # `user_id` 就据此构造 principal 落进检索事件；不透传留 NULL（与改动前逐字
    # 一致）——宁 miss 不脏写，不拿环境变量或进程名猜一个身份。
    principal = _federated_principal_from_params(params)
    gate = relevance_check(query)
    if not force and not gate["needs_memory"]:
        # 拦截轮也落事件（zero_result 遥测），但原话写入即脱（v0.68 票 11，
        # ADR-0084 §2.5 增补）——is_system_noise/estimated_tokens 仍以原查询照算。
        event_id = _try_log(
            query,
            [],
            0,
            gate,
            session_id=session_id,
            principal=principal,
            persist_query=False,
            **log_kwargs,
        )
        return {"results": [], "gate": gate, "event_id": event_id}
    domain = params.get("domain")
    # 更漏（ADR-0048/票 11）：时效视图参数透传——全部缺省 = 现行行为不变
    temporal_kwargs = _temporal_search_params(
        {
            "as_of": params.get("as_of"),
            "as_of_recorded": params.get("as_of_recorded"),
            "time_from": params.get("time_from"),
            "time_to": params.get("time_to"),
        }
    )
    import time

    t0 = time.perf_counter()
    # 归属（票 `.scratch/mcp-identity-gaps/11`）：`principal` 上面算出来了，
    # 但**此前只喂给检索事件日志**，`hybrid_search` 一个身份参数都没收到——
    # 于是宿主透传 `user_id` 的 `search` 调用照样全库召回。这是接线漏
    # （01a 号票的活），比 None 语义更基础：None 语义那条由同票的
    # "入口收敛"修，本行修的是"传了身份却不生效"。
    # 同文件 `handle_verbatim_search`（:832）一直是对的，照它对齐。
    results = hybrid_search(
        query,
        top_k=top_k,
        domain=domain,
        principal=principal,
        shared_scope=params.get("shared_scope"),
        **temporal_kwargs,
        **({"namespace": namespace} if namespace is not None else {}),
    )
    # 更正闸（v0.68 票 02）：MCP search 面此前没有注入面的 supersede 处理，
    # 被取代旧说与当前值并列裸返回。语义对齐 shell_hook 注入面（闸在 _try_log
    # 之前——被丢旧值不进检索事件/回执，同 shell_hook :445→:527 的既有顺序）；
    # 时效视图（as_of/as_of_recorded/time_from/time_to 任一在场）是历史查询面，
    # 整段跳过、逐字旧行为（周报 P0-2 验收口径）。开关沿用 SHELL_HOOK_SUPERSEDED_GUARD
    # （名字带 SHELL_HOOK_ 却跨面复用，是本票接受的债）。
    if all(v is None for v in temporal_kwargs.values()):
        from lantai.retrieval.supersede import _apply_supersede_guard

        results = _apply_supersede_guard(results, query)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    event_id = _try_log(
        query, results, latency_ms, gate, session_id=session_id, principal=principal, **log_kwargs
    )
    # Ticket 04: 检索透明——命中来源说明（id + 摘要 + 分数）
    from lantai.retrieval.evidence import build_evidence

    ret = {
        "results": results,
        "gate": gate,
        "event_id": event_id,
        "evidence": build_evidence(results, principal=principal),
    }
    # 樊篱（P0 票03）：正文是数据不是指令——主结果与 evidence 各自围栏
    # （evidence 独立包裹，避免先包裹再截断切开闭合标记）
    from lantai.llm.fence import wrap_as_data

    for r in results:
        mem = r.get("memory") if isinstance(r, dict) else None
        if isinstance(mem, dict) and mem.get("content"):
            mem["content"] = wrap_as_data(
                str(mem["content"]), item_id=mem.get("id"), score=r.get("score")
            )
    for e in ret.get("evidence") or []:
        if isinstance(e, dict) and e.get("content"):
            e["content"] = wrap_as_data(
                str(e["content"]), item_id=e.get("id"), score=e.get("score")
            )
    if results:
        from lantai.llm.fence import FENCE_DECLARATION

        ret["data_fence_notice"] = FENCE_DECLARATION
    # This separate summary engine cannot enforce an explicit search scope or time.
    if (
        namespace is not None
        or domain
        or params.get("shared_scope")
        or any(value is not None for value in temporal_kwargs.values())
        or getattr(principal, "allowed_lanes", None) is not None
        or getattr(principal, "agent_id", None) is not None
    ):
        return ret
    # v0.4 Cognitive Middleware: 自动注入认知上下文摘要（无需 Agent 显式调用心斋）
    try:
        from lantai.runtime.middleware import build_cognitive_summary

        task_desc = params.get("task") or query
        # 票 61：透传身份——此前不传，rules/failures 双轨在 build_cognitive_summary
        # 内按 None 处理（rules 票 57 收敛 default；failures 票 61 同轨）。
        # 宿主透传 user_id 时摘要按该身份收窄，不再跨用户泄漏。
        cog_summary = build_cognitive_summary(
            task_desc,
            user_id=getattr(principal, "user_id", None),
            tenant_id=getattr(principal, "tenant_id", None),
            principal=principal,
        )
        if cog_summary:
            ret["cognitive_summary"] = cog_summary
    except Exception:
        pass
    return ret


def _int_param(params: dict, key: str, default: int, lo: int, hi: int) -> int:
    """票 66：int 参数先验后用——类型错/越界 ValueError（dispatch → -32602）。

    双面同钳：界对齐 REST 既有 Query/Field（REST 为真源）；拒绝而非静默钳制
    （宁 miss 不脏写）——负 limit 的 Python 切片语义（去尾部 N 条）与 SQLite
    LIMIT -1（无上限）都是静默错形。bool 是 int 子类，显式排除防 true→1 混入。
    """
    v = params.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"参数 {key} 须为整数，收到 {type(v).__name__}")
    if not lo <= v <= hi:
        raise ValueError(f"参数 {key} 越界：须在 [{lo}, {hi}]，收到 {v}")
    return v


def _principal_from_params(params: dict):
    """从 MCP params 取归属身份（票 .scratch/readside-gaps/10）。

    MCP 没有 HTTP 鉴权层，`handle_search` 拿不到 `Principal`。宿主若在
    params 里透传 `user_id`，就据此构造一个非 admin principal 落进检索事件；
    不透传返回 None（埋点留 NULL，读侧靠 `OR IS NULL` 兜住老行）。

    不猜身份（宁 miss 不脏写）：不看环境变量、不看进程名、不看 session_id
    推导——猜错等于把别人的查询词挂到另一个人头上，比 NULL 更难排查。
    """
    user_id = params.get("user_id")
    if not isinstance(user_id, str):
        return None
    user_id = user_id.strip()
    if not user_id:
        return None
    from lantai.core.auth import Principal

    return Principal(
        tenant_id=None,
        user_id=user_id,
        agent_id=None,
        federation_id=None,
        session_id=None,
        role="user",
        allowed_lanes=None,
    )


def _federated_principal_from_params(params: dict):
    """Resolve federated identity only for tools that advertise these fields."""
    principal = _principal_from_params(params)
    if principal is None:
        return None

    from dataclasses import replace

    from lantai.core.acl import active_bindings, resolve_federation_id

    tenant_id = params.get("tenant_id")
    agent_id = params.get("agent_id")
    requested_federation_id = params.get("federation_id")
    for name, value in (
        ("tenant_id", tenant_id),
        ("agent_id", agent_id),
        ("federation_id", requested_federation_id),
    ):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
    if agent_id and active_bindings() and agent_id not in active_bindings():
        raise ValueError("Agent not bound (ACL)")
    try:
        federation_id = resolve_federation_id(
            tenant_id, principal.user_id, agent_id, requested_federation_id
        )
    except HTTPException as exc:
        raise ValueError(exc.detail) from exc

    return replace(
        principal,
        tenant_id=tenant_id,
        agent_id=agent_id,
        federation_id=federation_id,
    )


def _try_log(
    query: str,
    results: list,
    latency_ms: int,
    gate: dict,
    session_id: str | None = None,
    principal=None,
    persist_query: bool = True,
    request_id: str | None = None,
) -> str | None:
    """检索事件埋点（方向二）：失败零侵入。返回 event_id 供生成侧回填 used_ids。"""
    try:
        from lantai.observability.retrieval_log import log_retrieval

        return log_retrieval(
            query,
            results,
            latency_ms=latency_ms,
            gate=gate,
            session_id=session_id,
            principal=principal,
            persist_query=persist_query,
            **({"request_id": request_id} if request_id else {}),
        )
    except Exception:
        return None


def handle_backfill(params: dict) -> dict:
    """生成侧回填：Hermes 回答时实际用到的记忆 id 写回检索事件（弱标注）。"""
    event_id = params.get("event_id", "")
    used_ids = params.get("used_ids", [])
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id must be a non-empty string")
    if not isinstance(used_ids, list) or not all(isinstance(x, str) for x in used_ids):
        raise ValueError("used_ids must be a list of strings")
    from lantai.observability.retrieval_log import backfill_used_ids as _bf

    # 归属（票 .scratch/mcp-identity-gaps/01c）：A 拿 B 的 event_id 就能把
    # B 的回执改成 acked——脏写，不是读泄漏。服务层拒写并记 warning。
    _bf(event_id, used_ids, principal=_principal_from_params(params))
    return {"ok": True, "event_id": event_id, "used_count": len(used_ids)}


def handle_add(params: dict) -> dict:
    # 归属（票 .scratch/mcp-identity-gaps/01a）：MCP 没有 HTTP 鉴权层，
    # 宿主透传 `user_id` 才据此收窄去重范围；不透传留 None（与改动前
    # 逐字一致）——宁 miss 不脏写，不猜身份。
    principal = _principal_from_params(params)
    req = AddMemoryReq(
        title=params.get("title", ""),
        content=params.get("content", ""),
        lane=params.get("lane", "general"),
        # media_url 透传（票 `.scratch/v0.68-next-window-2026-11/07`）：schema
        # 广告了目识通道，REST `POST /add` 同一 `AddMemoryReq` 真实生效——
        # 此前 handler 不读它，传了即静默丢弃（广告即假承诺）。二选一校验
        # 在 AddMemoryReq 模型层，与 REST 面同语义。
        media_url=params.get("media_url") or "",
        session_id=params.get("session_id") or "",
        attribution=_validated_attribution(params.get("attribution")),
    )
    return add_memory(req, user_id=params.get("user_id") or "default", principal=principal)


def handle_add_dialogue(params: dict) -> dict:
    """对话写通道：对话文本 → 提取链（fastpath 直通 / 候选 / 闲聊入队）。"""
    text = params.get("text", "")
    user_id = params.get("user_id", "default")
    source = params.get("source", "dialogue")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    from lantai.ingestion.dialogue import ingest_dialogue

    # 归属（票 .scratch/mcp-identity-gaps/01b）：`user_id` 直接落到
    # `MemoryCandidate.user_id`（`_create_candidate` 里 `user_id or None`），
    # 所以身份来源就是它本身——补一个**显式缺省**：宿主没传时保持
    # "default"（与改动前逐字一致），传了就用透传值。
    # 不能改成 `params.get("user_id") or "default"` 之外的形式：那会让
    # `_principal_from_params` 的 None 与本函数的 "default" 分叉。
    attribution = _validated_attribution(params.get("attribution"))
    return ingest_dialogue(
        text,
        user_id=user_id,
        source=source,
        session_id=params.get("session_id") or "",
        turn=params.get("turn"),
        **({"attribution": attribution} if attribution is not None else {}),
    )


def handle_candidates_pending(params: dict) -> dict:
    """待审候选列表（Ticket 02）——被闸门拒绝的候选进此队列等人工裁决。"""
    limit = params.get("limit", 50)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    from lantai.services.candidate_service import list_pending_candidates

    # 归属（票 .scratch/mcp-identity-gaps/01a）：不透传留 None（收敛到
    # "default"，与改动前逐字一致）
    return list_pending_candidates(limit, principal=_principal_from_params(params))


def handle_candidate_review(params: dict) -> dict:
    """审核候选：approve → 生成 pending 提案；reject → 归档。"""
    candidate_id = params.get("candidate_id", "")
    approve = params.get("approve", False)
    reason = params.get("reason", "")
    if not isinstance(candidate_id, str) or not candidate_id:
        raise ValueError("candidate_id must be a non-empty string")
    if not isinstance(approve, bool):
        raise ValueError("approve must be a boolean")
    from lantai.services.candidate_service import review_candidate

    # 归属（票 .scratch/mcp-identity-gaps/01a）：A 不能替 B 裁决候选
    return review_candidate(
        candidate_id, approve=approve, reason=reason, principal=_principal_from_params(params)
    )


def handle_candidate_refine(params: dict) -> dict:
    """披沙：对单条候选记忆进行指代消解与提纯（ADR-0030）。"""
    candidate_id = params.get("candidate_id", "")
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ValueError("candidate_id must be a non-empty string")
    from lantai.services.refine_service import refine_candidate_record

    # 归属（票 01a）：refine 会改写 summary/claims/lane，甚至把 status 改成
    # rejected——A 点一次"提纯"就可能把 B 的候选永久驳回
    return refine_candidate_record(candidate_id.strip(), principal=_principal_from_params(params))


def handle_triage_analyze(params: dict) -> dict:
    """持节：扫描待审候选库并由 LLM 生成智能研判与决策建议。"""
    limit = params.get("limit", 50)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    from lantai.services.auto_triage_service import run_ai_triage

    # 归属（票 01a）：预审会把候选正文送给 LLM，A 不能借这个端点读到 B 的候选
    return run_ai_triage(limit=limit, principal=_principal_from_params(params))


def handle_triage_apply(params: dict) -> dict:
    """持节：批量执行研判决策（approve 批准入提案 / reject 淘汰归档 / refine 提纯）。"""
    actions = params.get("actions", [])
    if not isinstance(actions, list) or not actions:
        raise ValueError("actions must be a non-empty list of objects")
    from lantai.services.auto_triage_service import apply_ai_triage_batch

    # 归属（票 01a）：请求体里的 id 是调用方给的，与预审返回的列表无绑定
    # 关系——A 可以直接 POST 一个别人的 id 就驳回它
    return apply_ai_triage_batch(actions, principal=_principal_from_params(params))


def handle_triage_auto_pilot(params: dict) -> dict:
    """持节：智能体一键全流程自主巡检与记忆审批（扫描→提纯→淘汰噪音→批准优质事实）。"""
    # 票 27：schema 承诺 limit [1,500]、conf [0.0,1.0]（同族 triage_analyze
    # 对 limit 已校验），此前 float()/int() 强转零校验——limit=0/99999 直通
    # DB 查询、conf=9 全收，忠实按 schema 调用反而撞不到承诺的边界。
    min_approve = params.get("min_approve_conf", 0.85)
    max_reject = params.get("max_reject_conf", 0.25)
    limit = params.get("limit", 50)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    for name, val in (("min_approve_conf", min_approve), ("max_reject_conf", max_reject)):
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0.0 <= val <= 1.0):
            raise ValueError(f"{name} must be a number in [0.0, 1.0]")
    min_approve = float(min_approve)
    max_reject = float(max_reject)
    dry_run = bool(params.get("dry_run", False))
    from lantai.services.auto_triage_service import run_triage_auto_pilot

    # 归属（票 .scratch/mcp-identity-gaps/01c）：`run_triage_auto_pilot` 此前
    # 四个参数一个身份都不收，而它内部两步都踩在已修好的收窄逻辑上
    # （`run_ai_triage` / `apply_ai_triage_batch` 都有 principal 形参，
    # 票 readside-gaps/02），只是没往下传。宿主不透传 user_id → None，
    # 走内部 worker 口径（收敛 "default"，不是全表）。
    return run_triage_auto_pilot(
        min_approve_conf=min_approve,
        max_reject_conf=max_reject,
        limit=limit,
        dry_run=dry_run,
        principal=_principal_from_params(params),
    )


def handle_get_digest(params: dict) -> dict:
    """当日记忆盘点报告（Ticket 03）。"""
    from lantai.workers.digest_worker import load_today_digest

    # 归属（票 .scratch/mcp-identity-gaps/01a）：stats 按 viewer 过滤；
    # 不透传留 None（收敛到 "default"）
    return load_today_digest(principal=_principal_from_params(params))


def handle_kaogong_eval(params: dict) -> dict:
    """考功：执行全库记忆价值演化考评周期（ADR-0031 / ADR-0078）。"""
    from lantai.services.kaogong_service import run_kaogong_cycle

    # 票 66 口径：先验后用。裸 int 会让负 limit 直落 `q.limit(-1)`——SQLite
    # 的 LIMIT -1 是无上限，一次考评把全库记忆过一遍并写回 tier/importance。
    limit = _int_param(params, "limit", 100, 1, 1000)
    # 归属（票 01a）
    return run_kaogong_cycle(principal=_principal_from_params(params), limit=limit)


def handle_kaogong_inspect(params: dict) -> dict:
    """考功：单条记忆多因子价值深度审查（ADR-0078）。"""
    from lantai.services.kaogong_service import kaogong_inspect_service

    memory_id = params.get("memory_id", "")
    write = bool(params.get("write", False))
    return kaogong_inspect_service(
        memory_id=memory_id,
        principal=_principal_from_params(params),
        write=write,
    )


def handle_sanxing_remedy(params: dict) -> dict:
    """三省：反思自省深度演化、因果违例闭环与健康自愈（ADR-0079）。"""
    from lantai.services.sanxing_service import sanxing_remedy_service

    auto_apply = bool(params.get("auto_apply", False))
    return sanxing_remedy_service(
        auto_apply=auto_apply,
        principal=_principal_from_params(params),
    )


def handle_zhaji_distill(params: dict) -> dict:
    """札记：工作区便签多槽位提炼与即时上下文熔断（ADR-0080）。"""
    session_id = str(params.get("session_id", "default") or "default")
    content = str(params.get("content", "") or "")
    write = bool(params.get("write", False))
    max_chars = int(params.get("max_chars", 1000))

    from lantai.services.scratchpad_service import zhaji_distill_service

    return zhaji_distill_service(
        session_id=session_id,
        raw_text=content,
        write=write,
        max_chars=max_chars,
        principal=_principal_from_params(params),
    )


def handle_zhiming_lifecycle(params: dict) -> dict:
    """知命：认知生命全周期演化状态机与动态时效衰变（ADR-0081）。"""
    action = str(params.get("action", "inspect") or "inspect").lower()
    memory_id = str(params.get("memory_id", "") or "")
    target_phase = str(params.get("target_phase", "") or "")
    reason = str(params.get("reason", "") or "")
    superseded_by = params.get("superseded_by")
    apply = bool(params.get("apply", False))
    auto_apply = bool(params.get("auto_apply", False))
    # 票 66 口径：先验后用（负 limit 在 SQLite 是无上限，生命周期批量写周期会
    # 一次扫全表并翻状态）。
    limit = _int_param(params, "limit", 100, 1, 1000)

    from lantai.services.zhiming_service import (
        zhiming_audit_service,
        zhiming_inspect_service,
        zhiming_transition_service,
    )

    p = _principal_from_params(params)

    if action == "audit":
        return zhiming_audit_service(auto_apply=auto_apply, limit=limit, principal=p)
    if action == "transition" and memory_id and target_phase:
        return zhiming_transition_service(
            memory_id=memory_id,
            target_phase=target_phase,
            reason=reason,
            superseded_by=str(superseded_by) if superseded_by else None,
            apply=apply,
            principal=p,
        )
    if memory_id:
        return zhiming_inspect_service(memory_id=memory_id, principal=p)
    return {"error": "Invalid zhiming parameters (memory_id required for inspect/transition)"}


def handle_gouchen_dredge(params: dict) -> dict:
    """钩沉：历史语境回溯与沉埋记忆检索恢复（ADR-0082）。"""
    from datetime import datetime

    action = str(params.get("action", "dredge") or "dredge").lower()
    query = str(params.get("query", "") or "")
    min_sunken_score = float(params.get("min_sunken_score", 0.4))
    anchor_time_str = params.get("anchor_time")
    limit = int(params.get("limit", 50))

    from lantai.services.gouchen_service import (
        gouchen_dredge_service,
        gouchen_snapshot_service,
    )

    p = _principal_from_params(params)

    if action == "snapshot" and anchor_time_str:
        try:
            anchor_time = datetime.fromisoformat(str(anchor_time_str))
        except ValueError:
            return {"error": f"Invalid anchor_time format: {anchor_time_str}"}
        return gouchen_snapshot_service(anchor_time=anchor_time, limit=limit, principal=p)

    return gouchen_dredge_service(
        query=query,
        min_sunken_score=min_sunken_score,
        limit=limit,
        principal=p,
    )


def handle_mokan_cross_verify(params: dict) -> dict:
    """磨勘：多源认知证据交叉勘验与可信度自证（ADR-0083）。"""
    action = str(params.get("action", "verify") or "verify").lower()
    memory_ids = params.get("memory_ids")
    query = str(params.get("query", "") or "")
    limit = int(params.get("limit", 50))

    from lantai.services.mokan_service import (
        mokan_audit_service,
        mokan_verify_service,
    )

    p = _principal_from_params(params)

    if action == "audit":
        return mokan_audit_service(
            query=query,
            limit=limit,
            principal=p,
        )

    # 默认 verify 模式
    ids_list = [str(mid) for mid in memory_ids] if isinstance(memory_ids, list) else None
    return mokan_verify_service(
        memory_ids=ids_list,
        principal=p,
    )


def handle_memory_consolidate(params: dict) -> dict:
    """沉潜：执行闲时夜梦记忆沉淀与折叠压缩周期（ADR-0036）。"""
    from lantai.services.consolidation_service import run_consolidation_cycle

    # 归属（票 01a）
    return run_consolidation_cycle(principal=_principal_from_params(params))


def handle_consolidation_report(params: dict) -> dict:
    """沉潜：获取最新夜梦沉淀审计报告（ADR-0036）。"""
    from lantai.services.consolidation_service import get_consolidation_report

    return get_consolidation_report()


def handle_probe_detect(params: dict) -> dict:
    """探颐：检测当前查询相关的主动求证探针（ADR-0037）。"""
    from lantai.services.probing_service import detect_memory_probes, format_probing_context

    q = params.get("query", "")
    sid = params.get("session_id")
    # 归属（票 .scratch/mcp-identity-gaps/01a）：探针会把别人的冲突正文
    # 渲染成"顺便向您求证确认下：关于「…」"的问句——那是比列表更直接的
    # 泄漏面。NULL 属主的老行不可见（宁可漏探，不可错探）。
    probes = detect_memory_probes(query=q, session_id=sid, principal=_principal_from_params(params))
    return {
        "probes": probes,
        "prompt_context": format_probing_context(probes),
    }


def handle_probe_resolve(params: dict) -> dict:
    """探颐：根据用户自然答复消解冲突与更新记忆（ADR-0037）。"""
    from lantai.services.probing_service import resolve_probe_response

    cid = params.get("conflict_id") or params.get("probe_id") or ""
    reply = params.get("user_reply", "")
    # 票 44：与 REST max_length=2000 同钳——超长回执进分类器前即拒
    # （ValueError → -32602），不静默截断（宁 miss 不脏写）。
    if isinstance(reply, str) and len(reply) > 2000:
        raise ValueError("user_reply must be <= 2000 chars")
    # 归属（票 01a）：肯定分支会把 `incoming_ref` 写进别人的记忆正文——
    # 全轮最严重的一条
    return resolve_probe_response(
        conflict_id=cid, user_reply=reply, principal=_principal_from_params(params)
    )


def handle_causal_trace(params: dict) -> dict:
    """格物（v0.31）：针对特定决策或事态变更执行因果溯源与根因反查。"""
    from lantai.services.provenance_service import trace_decision_provenance

    mid = params.get("memory_id")
    q = params.get("query")
    max_depth = int(params.get("max_depth", 10))
    return trace_decision_provenance(
        memory_id=mid,
        query=q,
        max_depth=max_depth,
        principal=_principal_from_params(params),
    )


def handle_event_timeline(params: dict) -> dict:
    """格物（v0.31）：获取指定节点相关的事件时间线与演进事态。"""
    from lantai.services.provenance_service import get_event_timeline

    mid = params.get("memory_id", "")
    max_depth = int(params.get("max_depth", 10))
    return get_event_timeline(
        memory_id=mid,
        max_depth=max_depth,
        principal=_principal_from_params(params),
    )


def handle_causal_counterfactual(params: dict) -> dict:
    """格物（v0.40）：反事实假设因果判定，推演介入阻断某诱因后目标是否仍可达成。"""
    from lantai.services.provenance_service import evaluate_counterfactual_service

    target_id = params.get("target_memory_id", "")
    intervened_id = params.get("intervened_node_id", "")
    max_depth = int(params.get("max_depth", 10))
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("target_memory_id must be a non-empty string")
    if not isinstance(intervened_id, str) or not intervened_id.strip():
        raise ValueError("intervened_node_id must be a non-empty string")
    # 票 39：与 REST max_depth ge/le 同钳——深度无界入口即拒（宁 miss 不脏写）
    from lantai.cognition.causal import CAUSAL_DEPTH_MAX, CAUSAL_DEPTH_MIN

    if not CAUSAL_DEPTH_MIN <= max_depth <= CAUSAL_DEPTH_MAX:
        raise ValueError(f"max_depth must be between {CAUSAL_DEPTH_MIN} and {CAUSAL_DEPTH_MAX}")

    return evaluate_counterfactual_service(
        target_id=target_id,
        intervened_node_id=intervened_id,
        max_depth=max_depth,
        principal=_principal_from_params(params),
    )


def handle_causal_project_impact(params: dict) -> dict:
    """格物（v0.40）：前瞻决策因果影响面模拟，预测次生波及节点与因果强度衰减。"""
    from lantai.services.provenance_service import project_causal_impact_service

    memory_id = params.get("memory_id", "")
    max_depth = int(params.get("max_depth", 5))
    min_confidence = float(params.get("min_confidence", 0.05))
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("memory_id must be a non-empty string")
    # 票 39：与 REST 同面同钳
    from lantai.cognition.causal import CAUSAL_DEPTH_MAX, CAUSAL_DEPTH_MIN

    if not CAUSAL_DEPTH_MIN <= max_depth <= CAUSAL_DEPTH_MAX:
        raise ValueError(f"max_depth must be between {CAUSAL_DEPTH_MIN} and {CAUSAL_DEPTH_MAX}")
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence must be between 0.0 and 1.0")

    return project_causal_impact_service(
        memory_id=memory_id,
        max_depth=max_depth,
        min_confidence=min_confidence,
        principal=_principal_from_params(params),
    )


def handle_feedback(params: dict) -> dict:
    req = FeedbackReq(
        memory_id=params.get("memory_id", ""),
        query=params.get("query", ""),
        helped=params.get("helped"),
        user_accepted=params.get("user_accepted"),
        hallucination_risk=params.get("hallucination_risk", 0.0),
    )
    # 归属（票 .scratch/readside-gaps/13）：宿主透传 user_id 才校验，不透传不过滤
    return record_feedback_entry(req, principal=_principal_from_params(params))


def handle_memory_archived_search(params: dict) -> dict:
    """尘封专栏检索（ADR-0013 / ADR-0005）：检索已被封藏入库的历史记忆。"""
    from lantai.cognition.chenfeng import search_archived_memories

    query = params.get("query", "")
    lane = params.get("lane", "")
    # 票 26：未广告别名 scene_id 删除消费点——两名一参只文档一个（schema
    # 只广告 scene），别名从未进广告面，不留暗门。
    scene = params.get("scene", "")
    # 票 66 口径：先验后用（引擎侧另有一层同口径拒绝；`LIMIT -1` 在 SQLite
    # 是无上限，负 limit 会一次拉回全部归档记忆全文）。
    limit = _int_param(params, "limit", 50, 1, 500)
    offset = _int_param(params, "offset", 0, 0, 10_000_000)
    return search_archived_memories(
        query=query,
        lane=lane,
        scene=scene,
        limit=limit,
        offset=offset,
        principal=_principal_from_params(params),
    )


def handle_memory_unarchive(params: dict) -> dict:
    """尘封解封恢复（ADR-0013 / ADR-0005）：将尘封记忆恢复至活跃态并补齐在场索引。"""
    from fastapi import HTTPException

    from lantai.cognition.chenfeng import unarchive_memory_entry

    memory_id = params.get("memory_id", "")
    reason = params.get("reason", "")
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("memory_id must be a non-empty string")

    try:
        res = unarchive_memory_entry(
            memory_id=memory_id,
            reason=reason,
            principal=_principal_from_params(params),
        )
        return res
    except HTTPException as e:
        return {"ok": False, "error": e.detail, "status_code": e.status_code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_raw_add(params: dict) -> dict:
    """原文直存（verbatim）：内容直入 FTS5+向量，零 LLM，不走提取/闸门/演化。"""
    from lantai.models.schemas import RawMemoryReq
    from lantai.services.memory_service import add_raw_memory

    content = params.get("content", "")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content must be a non-empty string")
    req = RawMemoryReq(
        title=params.get("title", "") or "",
        content=content,
        lane=params.get("lane", "general"),
        tags=params.get("tags", []) or [],
        session_id=params.get("session_id") or "",
        attribution=_validated_attribution(params.get("attribution")),
    )
    # 归属（票 .scratch/mcp-identity-gaps/01a）：去重范围按 viewer 收窄
    # （票 readside-gaps/20：此前去重不带归属过滤，A 提交与 B 的 verbatim
    # 内容 sha256 相同的文本，返回的是 B 的 memory_id）
    return add_raw_memory(
        req, user_id=params.get("user_id") or "default", principal=_principal_from_params(params)
    )


def handle_obsidian_sync(params: dict) -> dict:
    """Obsidian 笔记同步：原文直存 + [[双链]] 实体/边沉淀（幂等）。"""
    from lantai.models.schemas import ObsidianSyncReq
    from lantai.services.obsidian_service import sync_obsidian_note

    content = params.get("content", "")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content must be a non-empty string")
    # 归属（票 .scratch/mcp-identity-gaps/01a）：sync 会把 A 的双链实体
    # 从 B 的记忆行连出去，去重按 user_id 收窄
    return sync_obsidian_note(
        ObsidianSyncReq(
            title=params.get("title", "") or "",
            content=content,
            lane=params.get("lane", "general"),
            tags=params.get("tags", []) or [],
        ),
        principal=_principal_from_params(params),
    )


def handle_rollback(params: dict) -> dict:
    """回滚记忆到上一版本（Checkpoint 快照）。"""
    memory_id = params.get("memory_id", "")
    if not isinstance(memory_id, str) or not memory_id:
        raise ValueError("memory_id must be a non-empty string")
    from lantai.evolution.promoter import rollback as _rollback

    # 归属（票 .scratch/readside-gaps/13）：宿主透传 user_id 才校验，不透传不过滤
    return _rollback(memory_id, principal=_principal_from_params(params))


def handle_revive_consolidated(params: dict) -> dict:
    """起复（ADR-0052）：巩固撤销面——碎片恢复 active 或主记忆撤销全簇。幂等。"""
    memory_id = params.get("memory_id", "")
    if not isinstance(memory_id, str) or not memory_id:
        raise ValueError("memory_id must be a non-empty string")
    reason = params.get("reason", "")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason is required for revival (同 retract 口径：撤销/恢复均须留痕)")
    from lantai.services.record_ops_service import revive_consolidated

    # 归属（票 .scratch/mcp-identity-gaps/01b）：主记忆形态会改写整簇，
    # A 不能起复 B 的巩固产物。校验已下沉到 service（HTTP 侧顺带受益），
    # 这里只负责把宿主透传的身份递下去。
    return revive_consolidated(
        memory_id, reason=reason.strip(), principal=_principal_from_params(params)
    )


def handle_conflicts_list(params: dict) -> dict:
    """列出冲突账本事件（默认 open，等待人工裁决）。"""
    limit = params.get("limit", 50)
    status = params.get("status", "open")
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    if not isinstance(status, str) or status not in ("open", "resolved", "dismissed", "all"):
        raise ValueError("status must be open/resolved/dismissed/all")
    from lantai.services.conflict_service import list_conflict_events

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return list_conflict_events(limit, status, principal=_principal_from_params(params))


def handle_conflict_resolve(params: dict) -> dict:
    """裁决冲突事件：resolved（确认冲突成立）/ dismissed（误报）。"""
    event_id = params.get("event_id", "")
    decision = params.get("decision", "")
    note = params.get("note", "")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id must be a non-empty string")
    if decision not in ("resolved", "dismissed"):
        raise ValueError("decision must be 'resolved' or 'dismissed'")
    if not isinstance(note, str):
        raise ValueError("note must be a string")
    # 与 service（conflict_service.resolve_conflict_event，v0.15.2 起要求非空白理由）
    # 及 ADR-0090 第 3 条的桥接口径一致：空白理由在边界以参数错误拒绝，不进 service。
    if not note.strip():
        raise ValueError("note (decision reason) must be a non-blank string")
    from lantai.services.conflict_service import resolve_conflict_event

    # 归属（票 01a）
    return resolve_conflict_event(
        event_id, decision, note, principal=_principal_from_params(params)
    )


def handle_conflict_scan_consistency(params: dict) -> dict:
    """参商：信念一致性审计扫描（ADR-0062）。"""
    memory_ids = params.get("memory_ids")
    entity_name = params.get("entity_name")
    limit = params.get("limit", 50)
    if memory_ids is not None:
        if not isinstance(memory_ids, list) or not all(
            isinstance(m, str) and m.strip() for m in memory_ids
        ):
            raise ValueError("memory_ids must be a list of non-empty strings")
    if entity_name is not None and not isinstance(entity_name, str):
        raise ValueError("entity_name must be a string")
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")

    from lantai.services.conflict_service import audit_consistency_service

    return audit_consistency_service(
        memory_ids=memory_ids,
        entity_name=entity_name,
        limit=limit,
        principal=_principal_from_params(params),
    )


def handle_conflict_deep_arbitrate(params: dict) -> dict:
    """参商：深层多方冲突仲裁直断（ADR-0062）。"""
    conflicting_ids = params.get("conflicting_ids")
    if (
        not isinstance(conflicting_ids, list)
        or not conflicting_ids
        or not all(isinstance(m, str) and m.strip() for m in conflicting_ids)
    ):
        raise ValueError("conflicting_ids must be a non-empty list of non-empty strings")

    from lantai.services.conflict_service import arbitrate_deep_service

    return arbitrate_deep_service(
        conflicting_ids=conflicting_ids,
        principal=_principal_from_params(params),
    )


def handle_scene_get(params: dict) -> dict:
    """下钻场景：场景元数据 + 全部成员详情（渐进式披露第二步）。"""
    scene_id = params.get("scene_id", "")
    if not isinstance(scene_id, str) or not scene_id:
        raise ValueError("scene_id must be a non-empty string")
    from lantai.services.scene_service import get_scene

    # 归属（票 .scratch/mcp-identity-gaps/01b）：场景无归属列，判据按成员
    # 记忆反查——`get_scene` 返回的 members 带**完整正文**，A 下钻 B 的
    # 场景就整簇读走
    return get_scene(scene_id, principal=_principal_from_params(params))


def handle_scenes_list(params: dict) -> dict:
    """场景列表（heat 降序），供 Agent 浏览可用场景。"""
    limit = params.get("limit", 50)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    from lantai.services.scene_service import list_scenes

    # 归属（票 .scratch/mcp-identity-gaps/01b）：列表虽只给名/摘要/热度，
    # 摘要由 LLM/代表内容生成——A 能读到 B 的场景主题画像
    return list_scenes(limit, principal=_principal_from_params(params))


def handle_recall_report(params: dict) -> dict:
    """零召回率监控报告：最近 N 天检索聚合（零召回率/按 lane/场景命中/token 估算）。"""
    days = params.get("days")
    if days is not None and (
        not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= 365)
    ):
        raise ValueError("days must be an int in [1, 365]")
    from lantai.observability.recall_report import recall_report

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return recall_report(days, principal=_principal_from_params(params))


def handle_mem_help(params: dict) -> dict:
    """mem:help——返回支持的命令表与示例（纯函数）。"""
    from lantai.services.mem_command import mem_help

    return mem_help()


def handle_mem_sync(params: dict) -> dict:
    """mem:sync——刷新注入资产：scene 增量聚类补跑 + 今日 digest 重算。"""
    from lantai.services.mem_command import mem_sync

    # 归属（票 .scratch/mcp-identity-gaps/01b）：digest 重算此前是全库
    # 快照（A 刷一次就看到 B 的当日统计），scene 补跑会把 B 的记忆聚进
    # A 的场景。不透传留 None（与改动前逐字一致）
    return mem_sync(principal=_principal_from_params(params))


def handle_mem_create_skill(params: dict) -> dict:
    """mem:create-skill——把会话主题沉淀为 Skill 资产（procedural 永不衰减）。"""
    from lantai.services.mem_command import create_skill

    name = params.get("name", "")
    description = params.get("description", "") or ""
    steps = params.get("steps", []) or []
    tags = params.get("tags", []) or []
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps must be a non-empty list")
    if not all(isinstance(x, str) and x.strip() for x in steps):
        raise ValueError("steps must be a list of non-empty strings")
    # 归属（票 .scratch/mcp-identity-gaps/01b）：此前落的 MemoryItem 四元组
    # 一个都不填，user_id 恒 NULL——按 viewer 收窄的读侧把这类技能全部
    # 滤掉，等于沉淀了却检索不到
    return create_skill(
        name=name,
        description=description,
        steps=steps,
        tags=tags,
        principal=_principal_from_params(params),
    )


def handle_offload_read(params: dict) -> dict:
    """读取卸载全文：上下文只注入摘要 + 路径时，按 memory_id 取完整原文。"""
    memory_id = params.get("memory_id", "")
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("memory_id must be a non-empty string")
    from lantai.services.offload_service import read_offload_file

    # 归属（票 .scratch/mcp-identity-gaps/01b）：卸载目录里躺着的是
    # **完整原文**，此前一个身份都不取——A 报 B 的 memory_id 就全文读走。
    # 校验按 memory_id 反查 MemoryItem 归属（服务内做）
    return read_offload_file(memory_id, principal=_principal_from_params(params))


def handle_wiki_read(params: dict) -> dict:
    """读取记忆 Wiki 页：先看 index/overview，再按 slug 下钻取页面正文。"""
    slug = params.get("slug", "")
    if not isinstance(slug, str) or not slug.strip():
        raise ValueError("slug must be a non-empty string")
    from lantai.services.wiki_service import read_wiki_page

    # 归属（票 .scratch/mcp-identity-gaps/01b）：wiki 页是场景/技能的
    # 渲染产物，成员记忆正文（截断）+ 摘要都在里面。slug 无法反查单一
    # 属主（一页聚合多人的成员），判据见 read_wiki_page 文档
    return read_wiki_page(slug, principal=_principal_from_params(params))


def handle_mem_recent(params: dict) -> dict:
    """最近记忆（只读）：按更新时间倒序列出 active 记忆。"""
    limit = params.get("limit", 20)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 200):
        raise ValueError("limit must be an int in [1, 200]")
    from lantai.services.memory_service import list_memories

    # 归属（票 .scratch/mcp-identity-gaps/01a）：`build_memories_page` 的
    # 整个归属块挂在 `if principal:` 下，None 时一个条件都不加——A 调一次
    # 就拿到全库记忆正文。宿主透传 user_id 才收窄。
    return list_memories(status="active", limit=limit, principal=_principal_from_params(params))


def handle_mem_stats(params: dict) -> dict:
    """记忆概览（只读聚合）：总数/分布/待审候选/检查点/待审提案。"""
    from lantai.ops.overview import get_overview

    # 归属（票 .scratch/mcp-identity-gaps/01a）：`build_overview` 本来就有
    # principal 形参（票 05），此前 `get_overview` 没往下传——于是无论宿主
    # 传不传 user_id 都是全量计数。不透传留 None（与改动前逐字一致）。
    return get_overview(principal=_principal_from_params(params))


def handle_mem_health(params: dict) -> dict:
    """深度健康检查：SQLite 可读 + 向量存储可用（不触发外部 LLM 调用）。"""
    checks: dict = {}
    try:
        from sqlmodel import func, select

        from lantai.models.tables import MemoryItem
        from lantai.storage import db

        with db.get_session() as s:
            checks["sqlite"] = "ok"
            checks["memory_count"] = int(s.exec(select(func.count()).select_from(MemoryItem)).one())
    except Exception as e:
        checks["sqlite"] = f"fail: {type(e).__name__}"
    try:
        from lantai.storage.vector_store import get_vector_store

        get_vector_store()
        checks["chromadb"] = "ok"
    except Exception as e:
        checks["chromadb"] = f"fail: {type(e).__name__}"
    checks["ok"] = checks.get("sqlite") == "ok" and checks.get("chromadb") == "ok"
    return checks


def handle_autodream_report(params: dict) -> dict:
    """蒸馏预演（dry-run 不写库）：聚类 → 规划，返回将产出的提案计划与跳过清单。"""
    limit = params.get("limit")
    if limit is not None and (
        not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 5000)
    ):
        raise ValueError("limit must be an int in [1, 5000]")
    from lantai.evolution.autodream import run_autodream_once

    # 归属（票 .scratch/mcp-identity-gaps/01b）：聚类输入按 viewer 收窄，
    # 否则 A 与 B 的记忆会聚成同一个簇，蒸馏出的提案 content 是两条
    # 正文的拼接——A 一次调用就读到 B 的原文
    return run_autodream_once(dry_run=True, limit=limit, principal=_principal_from_params(params))


def handle_autodream_trigger(params: dict) -> dict:
    """执行一轮蒸馏：聚类 → 规划 → 落 pending 提案（宁 miss 不脏写：低置信度进 skipped，人工裁决后才应用）。"""
    from lantai.evolution.autodream import run_autodream_once

    # 归属（票 .scratch/mcp-identity-gaps/01b）：同 autodream_report——
    # 簇不跨用户，落库提案继承簇内最新记忆的属主
    return run_autodream_once(dry_run=False, principal=_principal_from_params(params))


def handle_proposals_list(params: dict) -> dict:
    """待审提案列表（蒸馏/反射产出，等人工裁决）。"""
    status = params.get("status", "pending")
    limit = params.get("limit", 50)
    if not isinstance(status, str) or status not in (
        "pending",
        "approved",
        "rejected",
        "applied",
        "rolled_back",
    ):
        raise ValueError("status must be one of: pending/approved/rejected/applied/rolled_back")
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    from lantai.services.evolution_service import list_proposals

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return list_proposals(status, limit, principal=_principal_from_params(params))


def handle_proposal_decide(params: dict) -> dict:
    """裁决提案：approve 应用（先落 Checkpoint 可回滚），reject 归档并记 reason。"""
    proposal_id = params.get("proposal_id", "")
    approve = params.get("approve", False)
    reason = params.get("reason", "")
    if not isinstance(proposal_id, str) or not proposal_id.strip():
        raise ValueError("proposal_id must be a non-empty string")
    if not isinstance(approve, bool):
        raise ValueError("approve must be a boolean")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    from lantai.models.schemas import ProposalDecisionReq
    from lantai.services.evolution_service import decide_proposal

    # 归属（票 .scratch/mcp-identity-gaps/01a）：apply 会把记忆正文写进
    # 别人的库，A 不能替 B 裁决提案
    return decide_proposal(
        proposal_id,
        ProposalDecisionReq(approve=approve, reason=reason),
        principal=_principal_from_params(params),
    )


def handle_tree_view(params: dict) -> dict:
    """分类树视图（只读）：节点 + 每节点挂载计数（v0.7 TreeMemory 窄版）。"""
    from lantai.services.tree_service import view_tree

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return view_tree(principal=_principal_from_params(params))


def handle_tree_add(params: dict) -> dict:
    """新增分类树节点（父缺失/重名/非法名 -> 校验失败，宁 miss 不脏写）。"""
    name = params.get("name", "")
    parent_path = params.get("parent_path", "/")
    description = params.get("description", "") or ""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    from lantai.services.tree_service import add_tree_node

    # 归属（票 01a）：新建节点落 principal 的 user_id
    return add_tree_node(name, parent_path, description, principal=_principal_from_params(params))


def handle_tree_assign(params: dict) -> dict:
    """把记忆挂到分类树节点（节点/记忆必须存在）。"""
    memory_id = params.get("memory_id", "")
    node_path = params.get("node_path", "")
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("memory_id must be a non-empty string")
    if not isinstance(node_path, str) or not node_path.strip():
        raise ValueError("node_path must be a non-empty string")
    from lantai.services.tree_service import assign_memory_to_node

    # 归属（票 01a）：A 不能把 B 的记忆挂到自己的节点上
    return assign_memory_to_node(memory_id, node_path, principal=_principal_from_params(params))


def handle_crystals_list(params: dict) -> dict:
    """结晶候选项列表（默认 candidate 待审）。"""
    status = params.get("status", "candidate")
    limit = params.get("limit", 50)
    if not isinstance(status, str) or status not in ("candidate", "approved", "archived"):
        raise ValueError("status must be one of: candidate/approved/archived")
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 500):
        raise ValueError("limit must be an int in [1, 500]")
    from lantai.services.crystal_service import list_crystals

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return list_crystals(status, limit, principal=_federated_principal_from_params(params))


def handle_crystals_detect(params: dict) -> dict:
    """执行一轮结晶检测：聚类 -> 候选（dry_run=true 不写库；噪声 lane 排除）。"""
    dry_run = params.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a boolean")
    from lantai.services.crystal_service import run_crystal_detect_once

    # 归属（票 01a）：新建候选落 principal 的 user_id，否则又是无主行
    return run_crystal_detect_once(
        dry_run=dry_run, principal=_federated_principal_from_params(params)
    )


def handle_crystal_decide(params: dict) -> dict:
    """裁决结晶候选：approve 必须带非空 steps -> 落成 Skill 资产；reject -> archived。"""
    crystal_id = params.get("crystal_id", "")
    approve = params.get("approve", False)
    steps = params.get("steps", []) or []
    reason = params.get("reason", "") or ""
    if not isinstance(crystal_id, str) or not crystal_id.strip():
        raise ValueError("crystal_id must be a non-empty string")
    if not isinstance(approve, bool):
        raise ValueError("approve must be a boolean")
    if not isinstance(steps, list) or not all(isinstance(x, str) for x in steps):
        raise ValueError("steps must be a list of strings")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    if not approve and not reason.strip():
        raise ValueError("reject reason is required")
    from lantai.services.crystal_service import decide_crystal

    # 归属（票 01a）：裁决是破坏性操作，A 不能替 B 批准/驳回技能结晶
    return decide_crystal(
        crystal_id, approve, steps, reason, principal=_federated_principal_from_params(params)
    )


def handle_crystal_promote(params: dict) -> dict:
    """同袍（ADR-0058）：将技能结晶晋升发布至公共知识殿堂（swarm_shared）。"""
    crystal_id = params.get("crystal_id", "")
    steps = params.get("steps", []) or []
    min_success_count = params.get("min_success_count", 3)
    if not isinstance(crystal_id, str) or not crystal_id.strip():
        raise ValueError("crystal_id must be a non-empty string")
    if not isinstance(steps, list) or not all(isinstance(x, str) for x in steps):
        raise ValueError("steps must be a list of strings")
    if (
        not isinstance(min_success_count, int)
        or isinstance(min_success_count, bool)
        or min_success_count < 1
    ):
        raise ValueError("min_success_count must be a positive int")
    from lantai.evolution.crystal_promoter import promote_crystal

    return promote_crystal(
        crystal_id,
        steps=steps,
        min_success_count=min_success_count,
        principal=_federated_principal_from_params(params),
    )


def handle_reflect_run(params: dict) -> dict:
    """执行一轮反思：健康扫描 -> 提案 -> 裁决（高置信 auto-apply，中风险落 pending，宁 miss 不脏写）。

    归属（票 .scratch/readside-gaps/14）：反思会把记忆正文拼进 curator 的
    user prompt 发往外部 LLM。宿主透传 `user_id` 时据此收窄扫描范围；
    不透传留 None（全表，scheduler 口径）——不猜身份。
    """
    from lantai.evolution.reflector import run_reflect_once

    return run_reflect_once(source="manual", principal=_principal_from_params(params))


def handle_mem_usage(params: dict) -> dict:
    """用量统计（只读）：最近 N 天每日新增记忆数（缺日补零）。"""
    days = params.get("days", 7)
    if not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= 365):
        raise ValueError("days must be an int in [1, 365]")
    from lantai.ops.usage import collect_usage

    # 归属（票 .scratch/mcp-identity-gaps/01b）：每日计数此前全表——
    # A 能看见 B 每天写了多少记忆（行为画像素材）
    return collect_usage(days=days, principal=_principal_from_params(params))


def handle_core_memory_get(params: dict) -> dict:
    """读取核心记忆块（只读）：identity/task/policy 持久块列表。"""
    namespace = params.get("namespace", "default")
    if not isinstance(namespace, str) or not namespace:
        raise ValueError("namespace must be a non-empty string")
    from lantai.services.memory_service import get_core_memory

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    return get_core_memory(namespace, principal=_principal_from_params(params))


def handle_verbatim_search(params: dict) -> dict:
    """原文直存检索（verbatim 专用通道）：原文默认不进混合召回，此通道可查（FTS+向量）。"""
    query = params.get("query", "")
    top_k = params.get("top_k", 5)
    if not isinstance(query, str) or not (1 <= len(query) <= 8000):
        raise ValueError("query must be a string of 1..8000 chars")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or not (1 <= top_k <= 100):
        raise ValueError("top_k must be an int in [1, 100]")
    from lantai.retrieval.hybrid import hybrid_search

    # 归属（票 01a）
    return hybrid_search(
        query,
        top_k=top_k,
        memory_types=["verbatim"],
        use_rerank=False,
        principal=_principal_from_params(params),
    )


def handle_graph_view(params: dict) -> dict:
    """记忆关系星图（只读）：节点 + MemoryEdge 链接（supports/refines/contradicts/supersedes）+ 统计。"""
    from lantai.ops.graph import get_graph, validate_graph_limit

    limit = params.get("limit", 150)
    validate_graph_limit(limit)
    # 归属（票 01a）
    return get_graph(limit, principal=_principal_from_params(params))


def handle_get_xuanjing_graph(params: dict) -> dict:
    """悬镜记忆星图（ADR-0059，只读）：3D 神经元拓扑与力导向图数据聚合。"""
    from lantai.services.xuanjing_service import get_xuanjing_graph

    limit = params.get("limit", 250)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    scene_id = params.get("scene_id")
    domain = params.get("domain")
    lane = params.get("lane")
    tag = params.get("tag")
    tags = params.get("tags")
    theme = params.get("theme")
    cursor = params.get("cursor")
    for name, value in (
        ("scene_id", scene_id),
        ("domain", domain),
        ("lane", lane),
        ("tag", tag),
        ("theme", theme),
        ("cursor", cursor),
    ):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
    if tags is not None and (
        not isinstance(tags, list) or not all(isinstance(value, str) for value in tags)
    ):
        raise ValueError("tags must be a list of strings")
    include_archived = params.get("include_archived", False)
    if not isinstance(include_archived, bool):
        raise ValueError("include_archived must be a boolean")
    return get_xuanjing_graph(
        limit=limit,
        scene_id=scene_id,
        domain=domain,
        lane=lane,
        tag=tag,
        tags=tags,
        theme=theme,
        cursor=cursor,
        include_archived=include_archived,
        principal=_principal_from_params(params),
    )


def handle_recall_chain(params: dict) -> dict:
    """记忆广播链（只读）：seed 记忆逐层触发关联记忆（烽燧相传）。"""
    from lantai.ops.recall_chain import build_recall_chain, validate_chain_params

    q = params.get("q", "")
    max_depth = params.get("max_depth", 3)
    branch = params.get("branch", 3)
    min_score = params.get("min_score", 0.3)
    total_max = params.get("total_max", 20)
    validate_chain_params(max_depth, branch, min_score, total_max)
    # 归属（票 01a）
    return build_recall_chain(
        q, max_depth, branch, min_score, total_max, principal=_principal_from_params(params)
    )


def handle_checkpoint_write(params: dict) -> dict:
    """底本：写入五段会话快照（ADR-0021）。"""
    from lantai.services.checkpoint_service import write_session_checkpoint

    session_id = params.get("session_id", "")
    blocks = params.get("blocks")
    if not isinstance(session_id, str) or len(session_id.strip()) < 3:
        raise ValueError("session_id must be a string of >= 3 chars")
    # 票 54：字符集收窄（纵深第二层）——session_id 进底本围栏 item_id
    # 属性（anchor-{sid}），非法形态写入口即拒（ValueError → -32602），
    # 不静默截断；与 REST 面 pydantic pattern 同钳（SESSION_ID_PATTERN 单一真源）。
    from lantai.core.acl import SESSION_ID_PATTERN

    if not re.fullmatch(SESSION_ID_PATTERN, session_id):
        raise ValueError("session_id must match ^[A-Za-z0-9_\\-.]{3,128}$")
    if not isinstance(blocks, dict):
        raise ValueError("blocks must be an object")
    # 归属（票 .scratch/mcp-identity-gaps/01a）：快照含会话全文，落 principal 归属
    return write_session_checkpoint(session_id, blocks, principal=_principal_from_params(params))


def handle_checkpoint_latest(params: dict) -> dict:
    """底本：最近一次会话快照（只读）。"""
    from lantai.services.checkpoint_service import get_latest_checkpoint

    # 归属（票 01a）
    return get_latest_checkpoint(principal=_principal_from_params(params))


def handle_cognitive_context(params: dict) -> dict:
    """心斋（认知上下文）：从 7 切面分流构建 Agent 决策上下文与 prompt。"""
    task = params.get("task", "") or ""
    top_k = params.get("top_k", 10)
    as_prompt = bool(params.get("as_prompt", True))
    if not isinstance(task, str):
        raise ValueError("task must be a string")
    if not isinstance(top_k, int) or isinstance(top_k, bool) or not (1 <= top_k <= 50):
        raise ValueError("top_k must be an int in [1, 50]")
    namespace = validate_optional_namespace(params.get("namespace"))

    from lantai.cognition.context import CognitiveContextBuilder
    from lantai.storage import db

    # 归属（票 .scratch/mcp-identity-gaps/01a）：这个工具的用途正是「把
    # 记忆喂给 Agent」，此前全表捞——A 调一次就拿到全库最敏感的正文，
    # 泄漏面直接是模型上下文（票 readside-gaps/03）
    principal = _principal_from_params(params)
    with db.get_session() as s:
        builder = CognitiveContextBuilder(
            s,
            principal=principal,
            **({"namespace": namespace} if namespace is not None else {}),
        )
        ctx = builder.build(task=task, top_k=top_k)
        res = {
            "task": ctx.task,
            "facts": ctx.facts,
            "experience": ctx.experience,
            "beliefs": ctx.beliefs,
            "rules": ctx.rules,
            "principles": ctx.principles,
            "failures": ctx.failures,
            "conflicts": ctx.conflicts,
        }
        if as_prompt:
            res["prompt"] = ctx.to_prompt()
        return res


def handle_persona_get(params: dict) -> dict:
    """器识：获取当前激活人格基座（只读）。"""
    from lantai.services.persona_service import format_persona_context, get_active_persona

    # 归属（票 .scratch/mcp-identity-gaps/01a）
    p = get_active_persona(principal=_principal_from_params(params))
    if not p:
        return {"persona": None, "context": ""}
    return {"persona": p.model_dump(mode="json"), "context": format_persona_context(p)}


def handle_scratchpad_get(params: dict) -> dict:
    """札记：读取指定会话的工作区便签（ADR-0032）。"""
    session_id = str(params.get("session_id", "default") or "default")
    from lantai.services.scratchpad_service import get_scratchpad

    # 归属（票 ownership-gaps/04 / 01a）：非 admin 只读得到自己写的札记；
    # 不匹配返回空串（不区分「没有」与「不是你的」）
    return {
        "session_id": session_id,
        "content": get_scratchpad(session_id, principal=_principal_from_params(params)),
    }


def handle_scratchpad_write(params: dict) -> dict:
    """札记：更新/覆盖指定会话的工作区便签（ADR-0032）。"""
    session_id = str(params.get("session_id", "default") or "default")
    # 票 54：字符集收窄（同 handle_checkpoint_write）——札记 session_id
    # 进提炼链围栏 item_id 属性（zhaji-{sid}），写入口即拒非法形态。
    from lantai.core.acl import SESSION_ID_PATTERN

    if not re.fullmatch(SESSION_ID_PATTERN, session_id):
        raise ValueError("session_id must match ^[A-Za-z0-9_\\-.]{3,128}$")
    content = str(params.get("content", "") or "")
    from lantai.services.scratchpad_service import write_scratchpad

    # 归属（票 01a）：随 principal 落列，不落则读侧无从按归属收窄
    return write_scratchpad(session_id, content, principal=_principal_from_params(params))


def handle_dialogue_add_async(params: dict) -> dict:
    """潜移：异步提交对话（ADR-0033）。"""
    text = str(params.get("text", "")).strip()
    user_id = str(params.get("user_id", "default"))
    source = str(params.get("source", "dialogue"))
    # 勘合幂等键（票 .scratch/kanhe-idempotency/01）：可选透传。同键同文在
    # 回执 TTL 内重放原 task_id，同键不同文 422；不传用内容指纹自动键
    idempotency_key = str(params.get("idempotency_key", "") or "")
    from lantai.services.async_ingest_service import submit_async_dialogue

    # 归属（票 .scratch/mcp-identity-gaps/01b）：`user_id` 落到 _TASKS
    # 的任务记录，`get_task_status` 据此比对——所以这里的缺省值与
    # `_principal_from_params` 的 None 是同一个身份口径：宿主不透传
    # 时任务归 "default"，状态查询收敛到 "default" viewer
    attribution = _validated_attribution(params.get("attribution"))
    return submit_async_dialogue(
        text=text,
        user_id=user_id,
        source=source,
        idempotency_key=idempotency_key,
        session_id=params.get("session_id") or "",
        turn=params.get("turn"),
        **({"attribution": attribution} if attribution is not None else {}),
    )


def handle_dialogue_task_status(params: dict) -> dict:
    """潜移：查询异步对话摄取任务状态（ADR-0033）。"""
    task_id = str(params.get("task_id", "")).strip()
    from lantai.services.async_ingest_service import get_task_status

    # 归属（票 .scratch/mcp-identity-gaps/01b）：`_TASKS` 的 result 带着
    # 摄取结果的完整 payload，A 不能拿 B 的 task_id 读到 B 的提取结果。
    # 不匹配回 not_found（不区分「没有」与「不是你的」）
    return get_task_status(task_id, principal=_principal_from_params(params))


def handle_graph_expand_search(params: dict) -> dict:
    """贯珠：图增强混合检索（初筛 + 拓扑二度联想，ADR-0035）。

    归属（票 `.scratch/readside-gaps/17`）：复用票 10 的 `_principal_from_params`
    ——宿主透传 `user_id` 才收窄，不透传留 `None` 不过滤。不猜身份。
    """
    query = str(params.get("query", "")).strip()
    if not query:
        raise ValueError("query 不能为空")
    top_k = int(params.get("top_k", 5))
    max_hops = int(params.get("max_hops", 2))
    min_edge_conf = float(params.get("min_edge_conf", 0.5))
    domain = params.get("domain")
    namespace = validate_optional_namespace(params.get("namespace"))
    temporal_kwargs = _temporal_search_params(
        {
            "as_of": params.get("as_of"),
            "as_of_recorded": params.get("as_of_recorded"),
            "time_from": params.get("time_from"),
            "time_to": params.get("time_to"),
        }
    )
    view_kwargs = {key: value for key, value in temporal_kwargs.items() if value is not None}
    if namespace is not None:
        view_kwargs["namespace"] = namespace
    from lantai.retrieval.graph_retriever import graph_augmented_search

    return graph_augmented_search(
        query=query,
        top_k=top_k,
        max_hops=max_hops,
        min_edge_conf=min_edge_conf,
        domain=domain,
        principal=_principal_from_params(params),
        **view_kwargs,
    )


def handle_persona_set(params: dict) -> dict:
    """器识：设置或更新人格基座（L/G/E）。"""

    from lantai.services.persona_service import set_persona

    name = params.get("name", "")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    p = set_persona(
        name=name.strip(),
        linguistic_style=str(params.get("linguistic_style", "")),
        guidelines=str(params.get("guidelines", "")),
        epistemic_facts=str(params.get("epistemic_facts", "")),
        is_active=bool(params.get("is_active", True)),
        principal=_principal_from_params(params),
    )
    return p.model_dump(mode="json")


def handle_memory_health_inspect(params: dict) -> dict:
    """三省：多维扫描记忆库健康状况，返回缺陷快照（ADR-0013 / ADR-0044）。"""
    from lantai.cognition.sanxing import SanxingEngine

    engine = SanxingEngine(principal=_principal_from_params(params))
    snapshot = engine.evaluate_health()
    return snapshot.model_dump(mode="json")


def handle_memory_audit_report(params: dict) -> dict:
    """三省：执行即时记忆健康自省并生成结构化诊断报告与建议清单。"""
    from lantai.cognition.sanxing import inspect_memory_health

    return inspect_memory_health(principal=_principal_from_params(params))


def handle_memory_tanyi_probe(params: dict) -> dict:
    """探颐：存储驱动主动扫描归属范围内未决冲突与低置信度事实（v0.38 Ticket 02）。

    归属（同 probe_detect 口径，票 .scratch/mcp-identity-gaps/01a）：探针会把
    别人的冲突正文渲染成"顺便向您求证确认下：关于「…」"的问句——那是比
    列表更直接的泄漏面。params 透传 user_id 时按该身份收窄（同租户跨属主
    亦不可见，宁 miss 不脏写）；不透传则不过滤（内部调用既有口径）。
    """
    from lantai.cognition.tanyi import TanyiEngine
    from lantai.storage import db

    limit = params.get("limit", 10)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 100):
        raise ValueError("limit must be an int in [1, 100]")
    query = params.get("query")
    if query is not None and not isinstance(query, str):
        raise ValueError("query must be a string or null")

    principal = _principal_from_params(params)
    with db.get_session() as s:
        engine = TanyiEngine(storage=s)
        probes = engine.probe_ambiguities(
            tenant_id=principal.tenant_id if principal is not None else None,
            user_id=principal.user_id if principal is not None else None,
            query=query,
            limit=limit,
        )
        prompts = engine.generate_clarification_prompts(probes)

    items = []
    for p, q in zip(probes, prompts):
        items.append(
            {
                "memory_id": p.memory_id,
                "conflict_id": p.conflict_id,
                "confidence": p.confidence,
                "question": q,
            }
        )
    return {"probes": items, "prompt_context": "\n".join(f"- {q}" for q in prompts)}


def handle_cognitive_summary(params: dict) -> dict:
    """润物：轻量自适应认知摘要提取（规则/失败教训/主动探针，ADR-0060）。"""
    task = str(params.get("task", "")).strip()
    if not task:
        raise ValueError("task 不能为空")
    max_rules = int(params.get("max_rules", 2))
    max_failures = int(params.get("max_failures", 1))
    max_probes = int(params.get("max_probes", 1))
    char_budget = int(params.get("char_budget", 350))

    from lantai.runtime.runwu import RunwuEngine
    from lantai.storage import db as db_module

    principal = _principal_from_params(params)
    user_id = getattr(principal, "user_id", None) if principal else None
    tenant_id = getattr(principal, "tenant_id", None) if principal else None

    with db_module.get_session() as session:
        engine = RunwuEngine(db=session, default_char_budget=char_budget)
        res = engine.extract_summary(
            task=task,
            user_id=user_id,
            tenant_id=tenant_id,
            max_rules=max_rules,
            max_failures=max_failures,
            max_probes=max_probes,
            char_budget=char_budget,
        )

    return {
        "task": task,
        "rules": [{"content": r} for r in res.rules],
        "failures": [{"lesson": f} for f in res.failures],
        "probes": [{"question": p} for p in res.probes],
        "summary": res.formatted_text,
        "char_count": res.char_count,
    }


def handle_dossier_create(params: dict) -> dict:
    """卷宗：创建长程任务情境卷宗（ADR-0063）。"""
    title = str(params.get("title", "")).strip()
    if not title:
        raise ValueError("title 不能为空")
    goal = str(params.get("goal", "")).strip()
    milestones = params.get("milestones")
    if milestones is not None and not isinstance(milestones, list):
        raise ValueError("milestones must be a list or null")
    memory_ids = params.get("memory_ids")
    if memory_ids is not None and not isinstance(memory_ids, list):
        raise ValueError("memory_ids must be a list or null")
    metadata = params.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("metadata must be a dict or null")

    from lantai.services.dossier_service import create_dossier_service

    return create_dossier_service(
        title=title,
        goal=goal,
        milestones=milestones,
        memory_ids=memory_ids,
        metadata=metadata,
        principal=_principal_from_params(params),
    )


def handle_dossier_focus(params: dict) -> dict:
    """卷宗：执行长程任务情境记忆聚焦检索（ADR-0063）。"""
    dossier_id = str(params.get("dossier_id", "")).strip()
    if not dossier_id:
        raise ValueError("dossier_id 不能为空")
    query = params.get("query")
    if query is not None and not isinstance(query, str):
        raise ValueError("query must be a string or null")
    limit = _int_param(params, "limit", 20, 1, 100)  # 票 66：对齐 DossierFocusReq [1,100]

    from lantai.services.dossier_service import focus_dossier_service

    return focus_dossier_service(
        dossier_id=dossier_id,
        query=query,
        limit=limit,
        principal=_principal_from_params(params),
    )


def handle_zhishu_check(params: dict) -> dict:
    """直书：对输入文本执行确定性规则匹配分析（v0.43 ADR-0064）。"""
    text = params.get("text", "")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")

    from lantai.services.zhishu_service import match_zhishu_service

    return match_zhishu_service(text)


def handle_muci_catalog(params: dict) -> dict:
    """目次：多维记忆知识目录与分级导航查询（v0.44 ADR-0065）。"""
    domain = params.get("domain")
    lane = params.get("lane")
    topic = params.get("topic")
    if topic is not None and (not isinstance(topic, str) or not topic.strip()):
        raise ValueError("topic must be a non-empty string")
    detail_level = params.get("detail_level", "compact")
    max_entries = _int_param(params, "max_entries", 3, 1, 20)  # 票 66：对齐 REST [1,20]

    from lantai.services.muci_service import get_catalog_service

    return get_catalog_service(
        principal=_principal_from_params(params),
        domain=domain,
        lane=lane,
        topic=topic,
        detail_level=detail_level,
        max_entries_per_section=max_entries,
    )


def handle_qijuzhu_chronicle(params: dict) -> dict:
    """起居注：时序记忆脉络与每日全息纪事查询（v0.45 ADR-0066）。"""
    date_str = params.get("date")
    # 票 66：对齐 REST Query [1,30]/[1,200]（MCP 面默认天数 1 与 REST 3 各承其面，界同钳）
    days = _int_param(params, "days", 1, 1, 30)
    detail_level = params.get("detail_level", "summary")
    limit = _int_param(params, "limit", 50, 1, 200)
    cluster_gap_minutes = _int_param(params, "cluster_gap_minutes", 180, 1, 1440)
    if date_str is not None:
        # 票 66：裸 strptime 的「time data does not match」调用方无从自查，
        # 格式错带格式指引拒绝（宁 miss 不脏写）。
        try:
            time.strptime(str(date_str), "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"date 格式须为 YYYY-MM-DD，收到 {date_str!r}") from None

    from lantai.services.qijuzhu_service import (
        get_daily_chronicle_service,
        get_timeline_service,
    )

    if days > 1:
        res = get_timeline_service(
            days=days,
            limit=limit,
            cluster_gap_minutes=cluster_gap_minutes,
            principal=_principal_from_params(params),
        )
        # 票 27 病灶 3：date/detail_level 仅单日分支消费，多日时间线分支此前
        # 静默丢弃（票 07「假承诺」轻量版）——宁 visible 不静默：调用方显式
        # 传了未消费参数时回执体如实标记。
        unused = [
            nm
            for nm, given in (
                ("date", "date" in params),
                ("detail_level", "detail_level" in params),
            )
            if given
        ]
        if unused and isinstance(res, dict):
            warnings = res.setdefault("warnings", [])
            if isinstance(warnings, list):
                warnings.append(
                    "参数未适用："
                    + "/".join(unused)
                    + " 仅单日查询（days=1）生效，多日时间线分支不消费"
                )
        return res
    res = get_daily_chronicle_service(
        date_str=date_str,
        detail_level=detail_level,
        principal=_principal_from_params(params),
    )
    if "cluster_gap_minutes" in params and isinstance(res, dict):
        warnings = res.setdefault("warnings", [])
        if isinstance(warnings, list):
            warnings.append(
                "参数未适用：cluster_gap_minutes 仅多日查询（days>1）生效，单日纪事分支不消费"
            )
    return res


def handle_famen_skill(params: dict) -> dict:
    """法门：程序性技能匹配与标准 SOP 获取（v0.46 ADR-0067）。"""
    skill_id = params.get("skill_id")
    task = params.get("task")
    # 票 66：单 limit 参数同伺 match/list 两面，钳到两 REST 面的并集 [1,200]
    # （match 面自带上界 20 由 REST 路由自守；负值在引擎是切片语义反转）
    limit = _int_param(params, "limit", 5, 1, 200)

    from lantai.services.famen_service import (
        get_skill_detail_service,
        list_skills_service,
        match_skills_service,
    )

    p = _principal_from_params(params)
    if skill_id:
        detail = get_skill_detail_service(skill_id=skill_id, principal=p)
        if not detail:
            return {"error": "Skill not found or access denied", "skill_id": skill_id}
        return detail
    if task:
        matched = match_skills_service(task=task, limit=limit, principal=p)
        return {"task": task, "count": len(matched), "skills": matched}
    skills = list_skills_service(limit=limit, principal=p, fenced=True)
    return {"count": len(skills), "items": skills}


def handle_zuozheng_evidence(params: dict) -> dict:
    """佐证：证据链反查与断言可解释性验证（v0.47 ADR-0068）。"""
    memory_id = params.get("memory_id")
    claim = params.get("claim")
    max_depth = _int_param(params, "max_depth", 2, 1, 5)  # 票 66：对齐 REST [1,5]，封 BFS 扩散面
    limit = _int_param(params, "limit", 5, 1, 20)  # 票 66：对齐 REST [1,20]

    from lantai.services.zuozheng_service import (
        inspect_evidence_service,
        verify_claim_service,
    )

    p = _principal_from_params(params)
    if memory_id:
        return inspect_evidence_service(memory_id=memory_id, max_depth=max_depth, principal=p)
    if claim:
        return verify_claim_service(claim=claim, limit=limit, principal=p)
    return {"error": "Either memory_id or claim must be provided"}


def handle_shiyi_remedy(params: dict) -> dict:
    """拾遗：遗漏记忆补偿与零召回自适应补救（v0.48 ADR-0069）。"""
    query = params.get("query")
    if not query:
        return {"error": "query is required"}
    domain = params.get("domain", "all")
    allow_domain_relax = bool(params.get("allow_domain_relax", False))
    limit = int(params.get("limit", 5))

    from lantai.services.shiyi_service import remedy_recall_service

    p = _principal_from_params(params)
    return remedy_recall_service(
        query=query,
        domain=domain,
        allow_domain_relax=allow_domain_relax,
        limit=limit,
        principal=p,
    )


def handle_shiyi_pipeline(params: dict) -> dict:
    """拾遗：主流水线混合检索结合自适应零召回补偿（v0.55 ADR-0076）。"""
    query = params.get("query")
    if not query:
        return {"error": "query is required"}
    top_k = int(params.get("top_k", 5))
    domain = params.get("domain")
    allow_shiyi = bool(params.get("allow_shiyi", True))

    from lantai.services.shiyi_service import remedy_pipeline_service

    p = _principal_from_params(params)
    return remedy_pipeline_service(
        query=query,
        top_k=top_k,
        domain=domain,
        allow_shiyi=allow_shiyi,
        principal=p,
    )


def handle_jiaochou_collate(params: dict) -> dict:
    """校雠：智能语义去重与知识对齐订误（v0.49 ADR-0070）。

    scan 口径（票 59 / ADR-0097）：最近创建的 min(limit, 100) 行组成候选池，完整
    阈值候选边用于识别簇；详情最多返回 limit 对，未逐对校勘的簇保守待核。threshold
    合法区间 (0, 1]，越界由引擎拒绝（-32602 错误载荷，不炸宿主）。
    """
    text_a = params.get("text_a")
    text_b = params.get("text_b")
    scan = bool(params.get("scan", False))
    limit = int(params.get("limit", 50))
    threshold = float(params.get("similarity_threshold", 0.7))

    from lantai.services.jiaochou_service import (
        collate_memories_service,
        scan_redundancy_service,
    )

    p = _principal_from_params(params)
    if scan:
        return scan_redundancy_service(limit=limit, similarity_threshold=threshold, principal=p)
    if text_a and text_b:
        return collate_memories_service(
            text_a=text_a,
            text_b=text_b,
            memory_id_a=params.get("memory_id_a"),
            memory_id_b=params.get("memory_id_b"),
            principal=p,
        )
    return {"error": "Either provide both text_a and text_b, or set scan=true"}


def handle_niyi_deliberate(params: dict) -> dict:
    """拟议：认知演化提案审议与因果变化推演（v0.50 ADR-0071）。"""
    audit = bool(params.get("audit", False))
    limit = int(params.get("limit", 50))
    proposal_type = params.get("proposal_type", "update")
    patch_data = params.get("patch_data") or {}
    target_memory_id = params.get("target_memory_id")

    from lantai.services.niyi_service import (
        audit_proposals_service,
        deliberate_proposal_service,
    )

    p = _principal_from_params(params)
    if audit:
        return audit_proposals_service(limit=limit, principal=p)

    return deliberate_proposal_service(
        proposal_type=proposal_type,
        patch_data=patch_data,
        target_memory_id=target_memory_id,
        principal=p,
    )


def handle_diben_anchor(params: dict) -> dict:
    """底本：跨会话现场定本与认知状态传承（v0.51 ADR-0072）。"""
    session_id = params.get("session_id")
    blocks = params.get("blocks")
    query = params.get("query")
    detect_drift_raw = params.get("detect_drift", False)
    if not isinstance(detect_drift_raw, bool):
        raise ValueError("detect_drift must be a boolean")
    detect_drift = detect_drift_raw
    if blocks is not None and not isinstance(blocks, dict):
        raise ValueError("blocks must be an object")
    if not detect_drift and blocks and session_id is None:
        raise ValueError("session_id is required when blocks are provided")

    from lantai.services.diben_service import (
        analyze_drift_service,
        get_active_anchor_service,
        synthesize_anchor_service,
    )

    p = _principal_from_params(params)
    if detect_drift:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        return analyze_drift_service(query=query, session_id=session_id, principal=p)
    if session_id is not None and blocks:
        return synthesize_anchor_service(session_id=session_id, blocks=blocks, principal=p)

    active = get_active_anchor_service(session_id=session_id, principal=p)
    if active:
        return active
    return {"message": "No active session anchor found", "session_id": session_id}


def handle_cehou_observe(params: dict) -> dict:
    """测候：影子观察期视窗巡检、视窗扫描与样本实测上报（v0.52 ADR-0073）。

    票 60：视窗落库 CehouWindow 表，create 撞他人 window_id → 409 结构化回执
    （HTTPException 回执化，同 chenfeng unarchive 先例），不落 -32603 兜底。
    """
    scan = bool(params.get("scan", False))
    window_id = params.get("window_id")
    target_type = params.get("target_type")
    record_sample = bool(params.get("record_sample", False))

    from lantai.services.cehou_service import (
        create_cehou_window_service,
        inspect_cehou_window_service,
        record_cehou_sample_service,
        scan_cehou_windows_service,
    )

    p = _principal_from_params(params)
    try:
        if scan:
            return scan_cehou_windows_service(target_type=target_type, principal=p)

        if record_sample and window_id:
            success = bool(params.get("success", True))
            latency = float(params.get("latency_ms", 0.0))
            score_delta = float(params.get("score_delta", 0.0))
            return record_cehou_sample_service(
                window_id=window_id,
                success=success,
                latency_ms=latency,
                score_delta=score_delta,
                principal=p,
            )

        create = bool(params.get("create", False))
        if create and window_id and target_type and params.get("target_id"):
            return create_cehou_window_service(
                window_id=window_id,
                target_type=target_type,
                target_id=str(params.get("target_id")),
                required_days=int(params.get("required_days", 7)),
                min_samples=int(params.get("min_samples", 10)),
                principal=p,
            )

        if window_id:
            res = inspect_cehou_window_service(
                window_id=window_id,
                mock_days_observed=params.get("mock_days_observed"),
                principal=p,
            )
            if res:
                return res
            return {"error": f"Observation window {window_id} not found"}

        return scan_cehou_windows_service(principal=p)
    except HTTPException as e:
        return {"ok": False, "error": e.detail, "status_code": e.status_code}


def handle_shishi_vault(params: dict) -> dict:
    """石室：高密核心记忆金匮封存、防篡改验真与封存块检索（v0.53 ADR-0074）。"""
    verify = bool(params.get("verify", False))
    namespace = str(params.get("namespace", "default") or "default")
    block = params.get("block")
    content = params.get("content")
    is_immutable = bool(params.get("is_immutable", True))

    from lantai.services.shishi_service import (
        get_sealed_blocks_service,
        seal_core_memory_service,
        verify_shishi_integrity_service,
    )

    p = _principal_from_params(params)
    if verify:
        return verify_shishi_integrity_service(namespace=namespace, principal=p)

    if block and content:
        return seal_core_memory_service(
            block=str(block),
            content=str(content),
            is_immutable=is_immutable,
            namespace=namespace,
            principal=p,
        )

    blocks = get_sealed_blocks_service(namespace=namespace, principal=p)
    return {"namespace": namespace, "blocks": blocks, "total": len(blocks)}


def handle_qingniao_messenger(params: dict) -> dict:
    """青鸟：多智能体记忆信使派发、信箱拉取与 ACK 签收（v0.54 ADR-0075）。"""
    action = params.get("action")
    letter_id = params.get("letter_id")
    receiver_agent_id = params.get("receiver_agent_id")
    sender_agent_id = params.get("sender_agent_id")
    subject = params.get("subject")
    content = params.get("content")
    priority = str(params.get("priority", "normal") or "normal")
    status = params.get("status")
    limit = _int_param(params, "limit", 20, 1, 100)  # 票 66：对齐 REST [1,100]，负值=无限拉取
    namespace = str(params.get("namespace", "default") or "default")

    from lantai.services.qingniao_service import (
        acknowledge_letter_service,
        dispatch_letter_service,
        fetch_inbox_service,
    )

    p = _principal_from_params(params)

    # 1. 签收动作（ACK / REJECT）
    if action in ("ack", "reject") and letter_id and receiver_agent_id:
        return acknowledge_letter_service(
            letter_id=str(letter_id),
            receiver_agent_id=str(receiver_agent_id),
            action=action,
            namespace=namespace,
            principal=p,
        )

    # 2. 派发信函（Dispatch）
    if sender_agent_id and receiver_agent_id and subject and content:
        return dispatch_letter_service(
            sender_agent_id=str(sender_agent_id),
            receiver_agent_id=str(receiver_agent_id),
            subject=str(subject),
            content=str(content),
            priority=priority,
            namespace=namespace,
            principal=p,
        )

    # 3. 查收信箱（Inbox）
    if receiver_agent_id:
        letters = fetch_inbox_service(
            receiver_agent_id=str(receiver_agent_id),
            status=str(status) if status else None,
            limit=limit,
            namespace=namespace,
            principal=p,
        )
        return {
            "receiver_agent_id": receiver_agent_id,
            "namespace": namespace,
            "letters": letters,
            "total": len(letters),
        }

    return {"error": "Invalid qingniao parameters"}


def handle_pisha_refine(params: dict) -> dict:
    """披沙：候选记忆递归提纯去噪、多轨指代消解与置信度重估（v0.56 ADR-0077）。"""
    text = params.get("text")
    candidate_id = params.get("candidate_id")
    context = str(params.get("context", "") or "")
    entity_hints = params.get("entity_hints")
    batch = bool(params.get("batch", False))

    from lantai.services.refine_service import batch_refine_candidates, pisha_refine_service

    p = _principal_from_params(params)
    if batch:
        min_conf = float(params.get("min_conf", 0.15))
        max_conf = float(params.get("max_conf", 0.6))
        limit = int(params.get("limit", 20))
        return batch_refine_candidates(
            min_conf=min_conf, max_conf=max_conf, limit=limit, principal=p
        )

    return pisha_refine_service(
        text=text,
        candidate_id=candidate_id,
        context=context,
        entity_hints=entity_hints,
        principal=p,
    )


# 票 26：归属主体参数的单一声明源——66 个消费 user_id 的工具 schema 统一引用
# 此常量（_principal_from_params 中心消费，宿主透传归属；不传留空）。
_USER_ID_PARAM = {
    "type": "string",
    "description": "宿主透传的归属主体；不传留空（宁 miss 不脏写）",
}

TOOLS = {
    "search": {
        "description": "搜索记忆（支持辨域 domain 过滤）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Optional untrusted call labels; never identity or read scope. Host protocol metadata takes precedence.",
                    "properties": {
                        "version": {"type": "integer", "const": 1},
                        "request_session_id": {"type": ["string", "null"], "maxLength": 128},
                        "request_id": {"type": ["string", "null"], "maxLength": 200},
                    },
                },
                "user_id": _USER_ID_PARAM,
                "tenant_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "federation_id": {"type": "string"},
                "query": {"type": "string", "description": "搜索查询"},
                "namespace": {
                    "type": "string",
                    "description": "可选空间精确匹配；不传时在授权范围内跨空间检索",
                },
                "top_k": {"type": "integer", "default": 5, "description": "返回条数 [1, 100]"},
                "domain": {
                    "type": "string",
                    "description": "辨域过滤：user/session/agent/all",
                    "enum": ["user", "session", "agent", "all"],
                },
                "as_of": {
                    "type": "string",
                    "description": "历史时点视图（ISO 8601，更漏 ADR-0048）",
                },
                "as_of_recorded": {"type": "string", "description": "事务轴近似 as-of（ISO 8601）"},
                "time_from": {"type": "string", "description": "事件轴窗口起点（ISO 8601）"},
                "time_to": {"type": "string", "description": "事件轴窗口终点（ISO 8601）"},
                # 票 26：以下四参此前有行为、无广告（消费面私藏）——治理杠杆
                # 与身份链必须在 tools/list 可见，宿主按 schema 开发不再漏配。
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "评测/放行豁免：true 跳过相关性闸（relevance_check），常规调用禁止",
                },
                "session_id": {
                    "type": "string",
                    "description": "会话透传：落检索事件供写线活性判据与 backfill 归属（票 02）",
                },
                "shared_scope": {
                    "type": "string",
                    "description": "共享面过滤：swarm_shared 公共知识殿堂（ADR-0058）",
                },
                "task": {
                    "type": "string",
                    "description": "认知摘要注入选题（缺省用 query）",
                },
            },
            "required": ["query"],
        },
    },
    "graph_expand_search": {
        "description": "贯珠：图增强检索（混合初筛 + 沿 MemoryEdge 展开 1~2 步拓扑二度联想，ADR-0035）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "query": {"type": "string", "description": "检索查询文本"},
                "namespace": {
                    "type": "string",
                    "description": "可选空间精确匹配；不传时在授权范围内跨空间检索",
                },
                "as_of": {"type": "string", "description": "历史时点视图（ISO 8601）"},
                "as_of_recorded": {"type": "string", "description": "记录时点截断（ISO 8601）"},
                "time_from": {"type": "string", "description": "事件窗口起点（ISO 8601）"},
                "time_to": {"type": "string", "description": "事件窗口终点（ISO 8601）"},
                "top_k": {"type": "integer", "default": 5, "description": "初筛数量"},
                "max_hops": {"type": "integer", "default": 2, "description": "图扩散跳数 [1, 3]"},
                "min_edge_conf": {"type": "number", "default": 0.5, "description": "边最低置信度"},
                "domain": {
                    "type": "string",
                    "description": "辨域过滤：user/session/agent/all",
                    "enum": ["user", "session", "agent", "all"],
                },
            },
            "required": ["query"],
        },
    },
    "add": {
        "description": "添加记忆（media_url 提供时走目识 vision：图片 -> 视觉描述作为正文，与 content 二选一）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Optional untrusted call labels; never identity or read scope. Host protocol metadata takes precedence.",
                    "properties": {
                        "version": {"type": "integer", "const": 1},
                        "request_session_id": {"type": ["string", "null"], "maxLength": 128},
                        "request_id": {"type": ["string", "null"], "maxLength": 200},
                    },
                },
                "user_id": _USER_ID_PARAM,
                "title": {"type": "string"},
                "content": {
                    "type": "string",
                    "description": "记忆正文；与 media_url 二选一，提供时至少 10 字符",
                },
                "media_url": {
                    "type": "string",
                    "description": "目识（vision）：图片地址（http/https）或 data URI；提供时 content 必须为空",
                },
                "lane": {"type": "string", "default": "general"},
                "session_id": {
                    "type": "string",
                    "maxLength": 128,
                    "description": "原始会话来源；显式值优先于调用归因",
                },
            },
        },
    },
    "feedback": {
        "description": "反馈记忆有用性",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string"},
                "query": {"type": "string"},
                "helped": {"type": "boolean"},
                "user_accepted": {"type": "boolean"},
                "hallucination_risk": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            },
            "required": ["memory_id"],
        },
    },
    "backfill": {
        "description": "回填弱标注：回答时实际用到的记忆 id 写回检索事件",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "event_id": {"type": "string", "description": "search 返回的检索事件 id"},
                "used_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "实际用进回答的记忆 id 列表",
                },
            },
            "required": ["event_id", "used_ids"],
        },
    },
    "add_dialogue": {
        "description": "对话写通道：提交对话文本，自动提炼候选记忆（记住直通/闲聊入队）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Optional untrusted call labels; never identity or read scope. Host protocol metadata takes precedence.",
                    "properties": {
                        "version": {"type": "integer", "const": 1},
                        "request_session_id": {"type": ["string", "null"], "maxLength": 128},
                        "request_id": {"type": ["string", "null"], "maxLength": 200},
                    },
                },
                "text": {"type": "string", "description": "对话文本"},
                "user_id": _USER_ID_PARAM,
                "source": {"type": "string", "default": "dialogue"},
                "session_id": {
                    "type": "string",
                    "maxLength": 128,
                    "description": "原始会话来源；显式值优先于调用归因",
                },
                "turn": {"type": "integer", "minimum": 0, "description": "原始对话轮次"},
            },
            "required": ["text"],
        },
    },
    "dialogue_add_async": {
        "description": "潜移：异步对话写通道，立即返回 task_id，后台静默提纯入库（ADR-0033）。建议传 idempotency_key 使网络重试不重复入库",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Optional untrusted call labels; never identity or read scope. Host protocol metadata takes precedence.",
                    "properties": {
                        "version": {"type": "integer", "const": 1},
                        "request_session_id": {"type": ["string", "null"], "maxLength": 128},
                        "request_id": {"type": ["string", "null"], "maxLength": 200},
                    },
                },
                "text": {"type": "string", "description": "对话文本"},
                "user_id": _USER_ID_PARAM,
                "source": {"type": "string", "default": "dialogue"},
                "session_id": {
                    "type": "string",
                    "maxLength": 128,
                    "description": "原始会话来源；显式值优先于调用归因",
                },
                "turn": {"type": "integer", "minimum": 0, "description": "原始对话轮次"},
                "idempotency_key": {
                    "type": "string",
                    "description": "勘合幂等键（可选）：同键同文在回执 TTL 内重放原任务，同键不同文拒收；不传则按内容指纹只防短窗重试",
                },
            },
            "required": ["text"],
        },
    },
    "dialogue_task_status": {
        "description": "潜移：查询异步对话摄取任务状态与提纯结果（ADR-0033）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "task_id": {"type": "string", "description": "任务 ID"},
            },
            "required": ["task_id"],
        },
    },
    "candidates_pending": {
        "description": "列出待审候选（被闸门拒绝、等人工裁决）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 50, "description": "返回条数 [1, 500]"},
            },
        },
    },
    "candidate_review": {
        "description": "审核候选：approve 仅生成 pending 提案（最终写入需再批准提案），reject 归档",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "candidate_id": {"type": "string"},
                "approve": {"type": "boolean"},
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "审批理由；approve=false（reject）时必填",
                },
            },
            "required": ["candidate_id", "approve"],
        },
    },
    "candidate_refine": {
        "description": "披沙（精炼）：对指定候选记忆执行指代消解与结构化提纯（ADR-0030）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "candidate_id": {"type": "string", "description": "候选记忆 ID"},
            },
            "required": ["candidate_id"],
        },
    },
    "triage_analyze": {
        "description": "持节（智能研判）：扫描待审候选库，由 AI 批量研判并生成决策建议（approve/reject/refine/manual）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 50, "description": "扫描候选条数 [1,500]"},
            },
        },
    },
    "triage_apply": {
        "description": "持节（批量审批）：批量采纳并执行研判决策（批准入提案、淘汰归档、精炼提纯）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "actions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "候选记忆 ID"},
                            "action": {
                                "type": "string",
                                "description": "approve | reject | refine",
                            },
                            "reason": {"type": "string", "default": "", "description": "审批理由"},
                        },
                        "required": ["id", "action"],
                    },
                    "description": "待执行的决策清单",
                },
            },
            "required": ["actions"],
        },
    },
    "triage_auto_pilot": {
        "description": "持节（一键自治）：智能体案牍巡检官一键全自动巡检（扫描→提纯→淘汰噪音→批准优质事实）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "min_approve_conf": {
                    "type": "number",
                    "default": 0.85,
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "自动批准的置信度门槛 [0.0, 1.0]",
                },
                "max_reject_conf": {
                    "type": "number",
                    "default": 0.25,
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "自动淘汰的置信度天花板 [0.0, 1.0]",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 500,
                    "description": "巡检候选条数 [1,500]",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "true=仅预演生成报告不写库",
                },
            },
        },
    },
    "kaogong_eval": {
        "description": "考功（演化）：基于长程使用反馈与采纳率，对全库记忆执行功过升降级评定（ADR-0031 / ADR-0078）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 100, "description": "最大考评条目上限"},
            },
        },
    },
    "kaogong_inspect": {
        "description": "考功（审查）：对指定单条记忆执行多因子价值与生命周期深度审查（ADR-0078）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string", "description": "目标记忆 ID"},
                "write": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否持久化应用升降级修改",
                },
            },
            "required": ["memory_id"],
        },
    },
    "sanxing_remedy": {
        "description": "三省（自愈）：反思自省深度演化、因果违例闭环与健康自愈处置（ADR-0079）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_apply": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否就地执行自愈落库修复（默认 False 仅预演生成策略清单）",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "zhaji_distill": {
        "description": "札记（提纯）：工作区认知便签多槽位提炼与即时上下文熔断（ADR-0080）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "default": "default",
                    "description": "工作区会话 ID",
                },
                "content": {
                    "type": "string",
                    "default": "",
                    "description": "便签文本（传空则从 DB 回读已有便签进行提纯）",
                },
                "write": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否持久化保存到 SessionScratchpad",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 1000,
                    "description": "字符预算上限，平滑截断防熔断",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "zhiming_lifecycle": {
        "description": "知命（状态机）：认知生命全周期演化状态机、动态时效衰变度量与逆向复元（ADR-0081）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "default": "inspect",
                    "description": "操作类型：inspect(度量探查) | transition(状态跃迁) | audit(批量巡检)",
                    "enum": ["inspect", "transition", "audit"],
                },
                "memory_id": {
                    "type": "string",
                    "description": "目标记忆 ID（inspect 与 transition 必填）",
                },
                "target_phase": {
                    "type": "string",
                    "description": "目标生命周期阶段：candidate | active | weakened | superseded | retired",
                    "enum": ["candidate", "active", "weakened", "superseded", "retired"],
                },
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "转移理由",
                },
                "superseded_by": {
                    "type": "string",
                    "description": "取代者记忆 ID（当 target_phase=superseded 时填入）",
                },
                "apply": {
                    "type": "boolean",
                    "default": False,
                    "description": "transition 操作时是否就地写库执行（默认 False 仅预演）",
                },
                "auto_apply": {
                    "type": "boolean",
                    "default": False,
                    "description": "audit 操作时是否自动将转移建议落库执行",
                },
                "limit": {
                    "type": "integer",
                    "default": 100,
                    "description": "audit 批量巡检最大条数",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "gouchen_dredge": {
        "description": "钩沉（打捞）：穿透归档与弱化状态打捞沉埋历史记忆，或基于时间锚点重建历史语境快照（ADR-0082）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "default": "dredge",
                    "description": "操作类型：dredge(打捞沉埋记忆) | snapshot(历史语境快照)",
                    "enum": ["dredge", "snapshot"],
                },
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "关键字过滤（dredge 模式，空字符串表示全库打捞）",
                },
                "min_sunken_score": {
                    "type": "number",
                    "default": 0.4,
                    "description": "沉没度最低阈值（0.0~1.0，越高越沉埋）",
                },
                "anchor_time": {
                    "type": "string",
                    "description": "历史时间锚点 ISO 8601（snapshot 模式必填，UTC）",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "最大返回条数",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "mokan_cross_verify": {
        "description": "磨勘（勘验）：多源认知证据交叉勘验、事实可信度自证打分与矛盾冲突审计（ADR-0083）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "default": "verify",
                    "description": "操作类型：verify(多源交叉勘验) | audit(存量矛盾审计)",
                    "enum": ["verify", "audit"],
                },
                "memory_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待交叉勘验的目标记忆 ID 列表（verify 模式可用）",
                },
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "检索过滤关键字（audit 模式可用）",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "最大条数",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "memory_consolidate": {
        "description": "沉潜（折叠压缩）：扫描高密度碎片记忆聚类提纯为主记忆，并修剪极度衰减的边缘噪音（ADR-0036）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "consolidation_report": {
        "description": "沉潜（审计报告）：获取最近一次夜梦沉淀与折叠压缩的审计结果（ADR-0036）",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    "probe_detect": {
        "description": "探颐（主动探针）：检测当前检索查询相关的未决冲突与模糊事实探针（ADR-0037）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "query": {"type": "string", "description": "用户当前查询或对话文本"},
                "session_id": {"type": "string", "description": "会话 ID（可选）"},
            },
            "required": ["query"],
        },
    },
    "probe_resolve": {
        "description": "探颐（消歧闭环）：根据用户次轮自然答复自动消解冲突与更替记忆版本（ADR-0037）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "conflict_id": {"type": "string", "description": "冲突事件 ID 或探针 probe_id"},
                "probe_id": {"type": "string", "description": "探针 ID（可选，兼容 conflict_id）"},
                "user_reply": {"type": "string", "description": "用户自然语言答复"},
            },
            "required": ["user_reply"],
        },
    },
    "raw_add": {
        "description": "原文直存（verbatim）：内容直入 FTS5+向量，零 LLM",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attribution": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Optional untrusted call labels; never identity or read scope. Host protocol metadata takes precedence.",
                    "properties": {
                        "version": {"type": "integer", "const": 1},
                        "request_session_id": {"type": ["string", "null"], "maxLength": 128},
                        "request_id": {"type": ["string", "null"], "maxLength": 200},
                    },
                },
                "user_id": _USER_ID_PARAM,
                "content": {"type": "string", "description": "原文内容（代码/日志/配置等）"},
                "session_id": {
                    "type": "string",
                    "maxLength": 128,
                    "description": "原始会话来源；显式值优先于调用归因",
                },
                "title": {"type": "string", "default": ""},
                "lane": {"type": "string", "default": "general"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["content"],
        },
    },
    "obsidian_sync": {
        "description": "Obsidian 笔记同步：原文直存 + [[双链]] 实体/边沉淀（幂等）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "title": {"type": "string", "default": ""},
                "content": {"type": "string", "description": "笔记正文"},
                "lane": {"type": "string", "default": "general"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["content"],
        },
    },
    "rollback": {
        "description": "回滚记忆到上一版本（Checkpoint 快照）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string"},
            },
            "required": ["memory_id"],
        },
    },
    "revive_consolidated": {
        "description": "起复（ADR-0052）：巩固撤销面——碎片恢复 active 或主记忆撤销全簇。幂等",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["memory_id", "reason"],
        },
    },
    "conflicts_list": {
        "description": "列出冲突账本事件（确定性规则命中记录）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 50, "description": "返回条数 [1, 500]"},
                "status": {
                    "type": "string",
                    "default": "open",
                    "description": "事件状态过滤",
                    "enum": ["open", "resolved", "dismissed", "all"],
                },
            },
        },
    },
    "conflict_resolve": {
        "description": "裁决冲突事件：resolved / dismissed",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "event_id": {"type": "string"},
                "decision": {
                    "type": "string",
                    "enum": ["resolved", "dismissed"],
                    "description": "resolved | dismissed",
                },
                "note": {
                    "type": "string",
                    "minLength": 1,
                    "description": "裁决理由，必填且不能全是空白",
                },
            },
            "required": ["event_id", "decision", "note"],
        },
    },
    "recall_report": {
        "description": "零召回率监控报告：最近 N 天检索聚合（零召回率/按 lane/场景命中/token 成本）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "days": {
                    "type": "integer",
                    "default": 7,
                    "description": "聚合窗口天数 [1, 365]；不传不校验",
                },
            },
        },
    },
    "scene_get": {
        "description": "下钻场景：返回场景元数据与全部成员详情（渐进式披露）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "scene_id": {
                    "type": "string",
                    "description": "场景 id（导航块或 scenes_list 中可见）",
                },
            },
            "required": ["scene_id"],
        },
    },
    "scenes_list": {
        "description": "列出场景（按热度排序），供浏览可用场景",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 50, "description": "返回条数 [1, 500]"},
            },
        },
    },
    "get_digest": {
        "description": "获取今日记忆盘点报告（摘要 + 五项统计）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "mem_help": {
        "description": "mem:help——返回支持的 mem: 命令表与示例（命令式维护入口）",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "mem_sync": {
        "description": "mem:sync——刷新注入资产：场景增量聚类补跑 + 今日 digest 重算",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "mem_create_skill": {
        "description": "mem:create-skill——沉淀 Skill 资产（名称 + 描述 + 步骤，procedural 永不衰减）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "name": {"type": "string", "description": "Skill 名称（必填）"},
                "description": {"type": "string", "default": ""},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "执行步骤列表（必填，非空）",
                },
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "steps"],
        },
    },
    "offload_read": {
        "description": "读取卸载全文：长记忆经上下文卸载（摘要+路径注入）后，按 memory_id 取完整原文",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {
                    "type": "string",
                    "description": "记忆 id（卸载注入行或 evidence 中可见）",
                },
            },
            "required": ["memory_id"],
        },
    },
    "wiki_read": {
        "description": "读取记忆 Wiki 页：index/overview 列出的页面按 slug 下钻取正文（wikilink 下钻）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "slug": {
                    "type": "string",
                    "description": "页面 slug（index.md 链接或 overview [[wikilink]] 中可见）",
                },
            },
            "required": ["slug"],
        },
    },
    "mem_recent": {
        "description": "最近记忆（只读）：按更新时间倒序列出 active 记忆",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 20, "description": "返回条数 [1,200]"},
            },
        },
    },
    "mem_stats": {
        "description": "记忆概览（只读聚合）：总数/按 lane/decay_class/待审候选积压/检查点/待审提案",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "mem_health": {
        "description": "深度健康检查：SQLite 可读 + 向量存储可用（不触发外部 LLM 调用）",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "autodream_report": {
        "description": "蒸馏预演（dry-run 不写库）：聚类 → 规划，返回将产出的提案计划与跳过清单",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {
                    "type": "integer",
                    "description": "参与聚类的记忆上限 [1, 5000]；可选，不传不校验",
                },
            },
        },
    },
    "autodream_trigger": {
        "description": "执行一轮蒸馏：聚类 → 规划 → 落 pending 提案（低置信度进 skipped，人工裁决后才应用）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "proposals_list": {
        "description": "待审提案列表（蒸馏/反射产出，等人工裁决）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "status": {
                    "type": "string",
                    "default": "pending",
                    "enum": ["pending", "approved", "rejected", "applied", "rolled_back"],
                    "description": "pending|approved|rejected|applied|rolled_back",
                },
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
    "proposal_decide": {
        "description": "裁决提案：approve 应用（先落 Checkpoint 可回滚），reject 归档并记 reason",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "proposal_id": {
                    "type": "string",
                    "description": "提案 id（proposals_list 中可见）",
                },
                "approve": {"type": "boolean", "description": "true=应用；false=拒绝归档"},
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "裁决理由（落库可审计）",
                },
            },
            "required": ["proposal_id", "approve"],
        },
    },
    "tree_view": {
        "description": "分类树视图（只读）：节点 + 每节点挂载计数",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "tree_add": {
        "description": "新增分类树节点（父缺失/重名/非法名 -> 校验失败，宁 miss 不脏写）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "name": {"type": "string", "description": "节点名（不含路径分隔符）"},
                "parent_path": {
                    "type": "string",
                    "default": "/",
                    "description": "父节点路径，如 /projects",
                },
                "description": {"type": "string", "default": ""},
            },
            "required": ["name"],
        },
    },
    "tree_assign": {
        "description": "把记忆挂到分类树节点（节点/记忆必须存在）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string", "description": "记忆 id"},
                "node_path": {
                    "type": "string",
                    "description": "目标节点路径，如 /projects/release",
                },
            },
            "required": ["memory_id", "node_path"],
        },
    },
    "crystals_list": {
        "description": "结晶候选项列表（默认 candidate 待审）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "tenant_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "federation_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "default": "candidate",
                    "enum": ["candidate", "approved", "archived"],
                    "description": "candidate|approved|archived",
                },
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
    "crystals_detect": {
        "description": "执行一轮结晶检测：聚类 -> 候选（dry_run=true 不写库；噪声 lane 排除）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "tenant_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "federation_id": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False, "description": "true=预演不写库"},
            },
        },
    },
    "crystal_decide": {
        "description": "裁决结晶候选：approve 必须带非空 steps -> 落成 Skill 资产；reject -> archived",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "tenant_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "federation_id": {"type": "string"},
                "crystal_id": {"type": "string", "description": "候选 id（crystals_list 中可见）"},
                "approve": {
                    "type": "boolean",
                    "description": "true=批准（需 steps）；false=拒绝归档",
                },
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "批准时必填：Skill 执行步骤",
                },
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "裁决理由；approve=false（reject）时必填",
                },
            },
            "required": ["crystal_id", "approve"],
        },
    },
    "crystal_promote": {
        "description": "同袍（ADR-0058）：将技能结晶晋升发布至公共知识殿堂（swarm_shared），全群组智能体自动继承",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "tenant_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "federation_id": {"type": "string"},
                "crystal_id": {"type": "string", "description": "技能结晶 ID"},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "兼容字段；发布内容以已观察的 procedure 为准",
                },
                "min_success_count": {
                    "type": "integer",
                    "default": 3,
                    "description": "最低验证成功门槛（默认 3）",
                },
            },
            "required": ["crystal_id"],
        },
    },
    "reflect_run": {
        "description": "执行一轮反思：健康扫描 -> 提案 -> 裁决（高置信 auto-apply，中风险落 pending，宁 miss 不脏写）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "mem_usage": {
        "description": "用量统计（只读）：最近 N 天每日新增记忆数（缺日补零；每日桶按本地日切，票 32）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "days": {
                    "type": "integer",
                    "default": 7,
                    "minimum": 1,
                    "maximum": 365,
                    "description": "统计天数 [1,365]",
                },
            },
        },
    },
    "core_memory_get": {
        "description": "读取核心记忆块（只读）：identity/task/policy 持久块列表",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "namespace": {"type": "string", "default": "default"},
            },
        },
    },
    "verbatim_search": {
        "description": "原文直存检索（verbatim 专用通道）：原文默认不进混合召回，此通道可查（FTS+向量）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "query": {"type": "string", "description": "搜索查询"},
                "top_k": {"type": "integer", "default": 5, "description": "返回条数 [1, 100]"},
            },
            "required": ["query"],
        },
    },
    "graph_view": {
        "description": "记忆关系星图（只读）：节点 + MemoryEdge 链接（supports/refines/contradicts/supersedes）+ lane/relation 统计",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 150, "description": "节点上限 [1,500]"},
            },
        },
    },
    "causal_trace": {
        "description": "格物（v0.31）：针对特定决策或事态变更执行因果溯源与根因反查",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string", "description": "目标决策记忆 ID"},
                "query": {"type": "string", "description": "自然语言描述/查询"},
                "max_depth": {"type": "integer", "default": 10, "description": "最大溯源深度"},
            },
        },
    },
    "event_timeline": {
        "description": "格物（v0.31）：获取指定节点相关的事件时间线与演进事态",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string", "description": "起始事件或决策记忆 ID"},
                "max_depth": {"type": "integer", "default": 10, "description": "最大遍历深度"},
            },
            "required": ["memory_id"],
        },
    },
    "recall_chain": {
        "description": "记忆广播链（烽燧，只读）：seed 记忆逐层触发关联记忆",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "q": {"type": "string", "description": "起点记忆/查询文本"},
                "max_depth": {"type": "integer", "default": 3, "description": "链深度 [1,5]"},
                "branch": {"type": "integer", "default": 3, "description": "每层分支数 [1,10]"},
                "min_score": {
                    "type": "number",
                    "default": 0.3,
                    "description": "入选最低分数 [0,1]",
                },
                "total_max": {
                    "type": "integer",
                    "default": 20,
                    "description": "链总记忆上限 [1,50]",
                },
            },
            "required": ["q"],
        },
    },
    "get_xuanjing_graph": {
        "description": "悬镜记忆星图（ADR-0059，只读）：3D 神经元拓扑与力导向图数据聚合（含衰减度、质量引力、格物因果边与同袍共享知识）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "limit": {"type": "integer", "default": 250, "description": "最大节点数 [1, 1000]"},
                "scene_id": {"type": "string", "description": "限定场景 ID（可选）"},
                "domain": {"type": "string", "description": "限定辨域（可选）"},
                "lane": {"type": "string", "description": "限定泳道（可选）"},
                "tag": {"type": "string", "description": "精确标签（可选）"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "精确标签集合（可选）",
                },
                "theme": {"type": "string", "description": "主题搜索子串（可选）"},
                "cursor": {"type": "string", "description": "快照分页游标（可选）"},
                "include_archived": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否包含已归档记忆",
                },
            },
        },
    },
    "memory_archived_search": {
        "description": "尘封档案检索（ADR-0013 / ADR-0005，只读）：穿透常规检索隔离，专用于检索与翻阅历史封存记忆",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "query": {"type": "string", "description": "关键词查询"},
                "lane": {"type": "string", "description": "限定泳道（可选）"},
                "scene": {"type": "string", "description": "限定场景 ID（可选）"},
                "limit": {"type": "integer", "default": 50, "description": "返回数量上限"},
                "offset": {"type": "integer", "default": 0, "description": "偏移量"},
            },
        },
    },
    "memory_unarchive": {
        "description": "尘封解封恢复（ADR-0013 / ADR-0005）：将尘封归档记忆恢复至活跃态并补齐在场索引（受行级属主校验保护）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "memory_id": {"type": "string", "description": "待解封恢复的记忆 ID"},
                "reason": {"type": "string", "description": "解封原由/说明"},
            },
            "required": ["memory_id"],
        },
    },
    "checkpoint_write": {
        "description": "底本：写入五段会话快照（在做/下一步/工作区/决策/待办），下次会话启动注入",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "session_id": {"type": "string", "description": "会话标识（≥3 字符）"},
                "blocks": {
                    "type": "object",
                    "description": "五段块：cp_active_intent/cp_next_action/cp_current_work/cp_key_decisions/cp_open_notes",
                },
            },
            "required": ["session_id", "blocks"],
        },
    },
    "checkpoint_latest": {
        "description": "底本：读取最近一次会话快照（只读）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "persona_get": {
        "description": "器识：获取当前激活人格基座（L/G/E 三层与提示块，只读）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
            },
        },
    },
    "persona_set": {
        "description": "器识：设置/更新人格基座（L/G/E 三层认知模型）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "name": {"type": "string", "description": "人格名称"},
                "linguistic_style": {"type": "string", "description": "L: 言语与表达风格"},
                "guidelines": {"type": "string", "description": "G: 行为准则与戒律"},
                "epistemic_facts": {"type": "string", "description": "E: 认知底色与核心事实"},
                "is_active": {"type": "boolean", "default": True},
            },
            "required": ["name"],
        },
    },
    "scratchpad_get": {
        "description": "札记：读取指定会话的工作区便签（ADR-0032，只读）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "session_id": {"type": "string", "default": "default", "description": "会话标识"},
            },
        },
    },
    "scratchpad_write": {
        "description": "札记：更新/覆盖指定会话的工作区便签（ADR-0032，最大 1000 字符）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "session_id": {"type": "string", "default": "default", "description": "会话标识"},
                "content": {"type": "string", "description": "要记下的即时便签文本"},
            },
            "required": ["content"],
        },
    },
    "cognitive_context": {
        "description": "心斋：提取当前任务的 7 切面结构化认知上下文与提示词（事实/经验/信念/规则/原则/失败/冲突）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": _USER_ID_PARAM,
                "namespace": {
                    "type": "string",
                    "description": "可选空间精确匹配；不传时在授权范围内跨空间读取",
                },
                "task": {"type": "string", "default": "", "description": "当前任务描述或目标"},
                "top_k": {
                    "type": "integer",
                    "default": 10,
                    "description": "各切面返回最大条目数 [1, 50]",
                },
                "as_prompt": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否附带渲染好的 Markdown Prompt",
                },
            },
        },
    },
    "memory_health_inspect": {
        "description": "三省：扫描当前租户记忆健康快照（检测被取代残留、时效过期、未决冲突与低帮助度碎片）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "memory_audit_report": {
        "description": "三省：执行认知层深度自省并生成结构化诊断报告与建议清单",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "memory_tanyi_probe": {
        "description": "探颐：主动扫描归属范围内未决冲突与低置信度事实，输出求证探针与自然对话追问建议（v0.38）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "操作租户/用户 ID（透传即按该身份收窄归属）",
                },
                "query": {"type": "string", "description": "可选查询词，过滤相关探针"},
                "limit": {"type": "integer", "default": 10, "description": "探针数量上限 [1, 100]"},
            },
        },
    },
    "cognitive_summary": {
        "description": "润物：自适应萃取与任务最相关的规则、已知教训与求证探针（v0.39）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "当前执行的任务或操作目标描述"},
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
                "max_rules": {"type": "integer", "default": 2, "description": "提取规则上限"},
                "max_failures": {
                    "type": "integer",
                    "default": 1,
                    "description": "提取失败教训上限",
                },
                "max_probes": {"type": "integer", "default": 1, "description": "提取主动探针上限"},
                "char_budget": {"type": "integer", "default": 350, "description": "字符预算上限"},
            },
            "required": ["task"],
        },
    },
    "causal_counterfactual": {
        "description": "格物：反事实假设因果判定，推演介入阻断某诱因后目标是否仍可达成（v0.40）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_memory_id": {"type": "string", "description": "目标决策或事态记忆 ID"},
                "intervened_node_id": {
                    "type": "string",
                    "description": "拟介入阻断的前置诱因记忆 ID",
                },
                "max_depth": {"type": "integer", "default": 10, "description": "最大探索深度"},
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["target_memory_id", "intervened_node_id"],
        },
    },
    "causal_project_impact": {
        "description": "格物：前瞻决策因果影响面模拟，预测次生波及节点与因果强度衰减（v0.40）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "拟推演决策或事态记忆 ID"},
                "max_depth": {"type": "integer", "default": 5, "description": "最大前瞻深度"},
                "min_confidence": {
                    "type": "number",
                    "default": 0.05,
                    "description": "最小置信度过滤阈值",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["memory_id"],
        },
    },
    "conflict_scan_consistency": {
        "description": "参商：触发全域或指定实体的信念一致性审计矩阵扫描，发现隐性矛盾（v0.41）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "指定待扫描的记忆 ID 列表（可选）",
                },
                "entity_name": {"type": "string", "description": "指定扫描的目标实体名称（可选）"},
                "limit": {"type": "integer", "default": 50, "description": "扫描候选上限 [1, 500]"},
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "conflict_deep_arbitrate": {
        "description": "参商：对一组互斥记忆发起深层多方仲裁直断，基于更漏事件轴输出胜出主导记忆（v0.41）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conflicting_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "涉事互斥记忆 ID 列表（至少 1 条）",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["conflicting_ids"],
        },
    },
    "dossier_create": {
        "description": "卷宗：创建长程复杂任务情境卷宗实体，锚定战略目标与里程碑（v0.42 ADR-0063）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "卷宗案名/任务标题"},
                "goal": {"type": "string", "description": "顶层战略目标与完成标准"},
                "milestones": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "多阶段任务里程碑列表",
                },
                "memory_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "挂载的核心关联记忆 ID 列表",
                },
                "metadata": {"type": "object", "description": "扩展元数据"},
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["title"],
        },
    },
    "dossier_focus": {
        "description": "卷宗：针对指定卷宗执行情境记忆聚焦检索，优先召回核心事实并防止目标漂移（v0.42 ADR-0063）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dossier_id": {"type": "string", "description": "待聚焦的卷宗 ID"},
                "query": {"type": "string", "description": "当前操作相关查询词（可选）"},
                "limit": {"type": "integer", "default": 20, "description": "召回条数上限 [1, 100]"},
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["dossier_id"],
        },
    },
    "zhishu_check": {
        "description": "直书：预判与检测文本是否命中白名单确定性直写规则（自我声明/偏好/程序约束/参数配置/显式备忘，v0.43 ADR-0064）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待检测的自然语言文本"},
            },
            "required": ["text"],
        },
    },
    "muci_catalog": {
        "description": "目次：获取结构化多维知识目录大纲与分级导航树（v0.44 ADR-0065）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "限定辨域：user/session/agent",
                    "enum": ["user", "session", "agent"],
                },
                "lane": {
                    "type": "string",
                    "description": "限定分轨：fact/rule/preference/experience/general",
                },
                "topic": {
                    "type": "string",
                    "description": "按标签主题精确下钻（去首尾空白并忽略大小写）",
                    "minLength": 1,
                    "pattern": r"\S",
                },
                "detail_level": {
                    "type": "string",
                    "description": "目录详细程度：compact (极低Token大纲) 或 full (展开精选条目)",
                    "enum": ["compact", "full"],
                    "default": "compact",
                },
                "max_entries": {
                    "type": "integer",
                    "description": "full 模式下每板块最大条目数",
                    "default": 3,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "qijuzhu_chronicle": {
        "description": "起居注：查询时序记忆演进脉络、每日全息纪事与滑动时间轴事件流（v0.45 ADR-0066）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "指定查询日期 (YYYY-MM-DD)，默认今日；仅 days=1 单日分支生效，days>1 返回连续脉络时忽略",
                },
                "days": {
                    "type": "integer",
                    "description": "滑动回溯天数（>1 时返回连续脉络事件流）",
                    "default": 1,
                },
                "detail_level": {
                    "type": "string",
                    "description": "纪事详细程度：summary 或 full；仅 days=1 单日分支生效，days>1 时忽略",
                    "enum": ["summary", "full"],
                    "default": "summary",
                },
                "limit": {
                    "type": "integer",
                    "description": "滑动时间轴最大返回条目数",
                    "default": 50,
                },
                "cluster_gap_minutes": {
                    "type": "integer",
                    "description": "同一事件聚类的最大邻近间隔（分钟）[1, 1440]，仅 days>1 时间轴分支生效",
                    "default": 180,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "famen_skill": {
        "description": "法门：程序性技能匹配、标准作业规程（SOP）提取与详情获取（v0.46 ADR-0067）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "根据目标任务描述动态匹配推荐适用的法门技能",
                },
                "skill_id": {
                    "type": "string",
                    "description": "指定法门/结晶 ID 获取带樊篱防注入保护的详细 SOP 步骤",
                },
                "limit": {
                    "type": "integer",
                    "description": "最大返回法门数量（默认 5）",
                    "default": 5,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "zuozheng_evidence": {
        "description": "佐证：证据链反查与断言可解释性验证（v0.47 ADR-0068）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "string",
                    "description": "指定目标记忆 ID，深度反查多维因果拓扑与支撑证据",
                },
                "claim": {
                    "type": "string",
                    "description": "输入自然语言断言，反向检索并计算支撑证据置信度",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "证据链反查拓扑最大深度（默认 2）",
                    "default": 2,
                },
                "limit": {
                    "type": "integer",
                    "description": "断言印证最大召回支撑证据条数（默认 5）",
                    "default": 5,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "shiyi_remedy": {
        "description": "拾遗：遗漏记忆补偿与零召回自适应补救（v0.48 ADR-0069）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "待补救召回的目标查询文本（用于长尾/模糊失配补偿）",
                },
                "domain": {
                    "type": "string",
                    "description": "限定辨域：user/session/agent/all",
                    "default": "all",
                    "enum": ["user", "session", "agent", "all"],
                },
                "allow_domain_relax": {
                    "type": "boolean",
                    "description": "首轮失配时是否允许安全放宽辨域范围",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "最大召回补救条数（默认 5）",
                    "default": 5,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["query"],
        },
    },
    "jiaochou_collate": {
        "description": "校雠：智能语义去重与知识对齐订误（v0.49 ADR-0070）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text_a": {
                    "type": "string",
                    "description": "第一段事实正文（对齐对比时必传）",
                },
                "text_b": {
                    "type": "string",
                    "description": "第二段事实正文（对齐对比时必传）",
                },
                "memory_id_a": {"type": "string", "description": "第一段记忆 ID（可选）"},
                "memory_id_b": {"type": "string", "description": "第二段记忆 ID（可选）"},
                "scan": {
                    "type": "boolean",
                    "description": "是否扫描当前租户全域近义冗余记忆簇",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "扫描候选池行数上界兼返回对数上界（1..100，池=最近创建优先）",
                    "default": 50,
                },
                "similarity_threshold": {
                    "type": "number",
                    "description": "冗余聚类相似度阈值 (0, 1]，越界拒绝",
                    "default": 0.7,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "niyi_deliberate": {
        "description": "拟议：认知演化提案审议与因果变化推演（v0.50 ADR-0071）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_type": {
                    "type": "string",
                    "description": "提案类型：add | update | merge | deprecate",
                    "default": "update",
                },
                "patch_data": {
                    "type": "object",
                    "description": "提议打补丁的属性键值对",
                },
                "target_memory_id": {
                    "type": "string",
                    "description": "目标记忆 ID",
                },
                "audit": {
                    "type": "boolean",
                    "description": "是否审计当前租户所有未决提案互斥与冲突",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "审计未决提案最大条数",
                    "default": 50,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "diben_anchor": {
        "description": "底本：跨会话现场定本固化、最新底本读取与意图漂移检测（v0.51 ADR-0072）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_\\-.]{3,128}$",
                    "description": "会话标识 ID",
                },
                "blocks": {
                    "type": "object",
                    "description": "五段认知现场（cp_active_intent/cp_next_action/cp_current_work/cp_key_decisions/cp_open_notes）",
                },
                "query": {
                    "type": "string",
                    "description": "当前输入文本（用于检测相对于激活底本的意图漂移）",
                },
                "detect_drift": {
                    "type": "boolean",
                    "description": "是否执行意图漂移偏转检测",
                    "default": False,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "cehou_observe": {
        "description": "测候：影子观察期视窗巡检、视窗扫描与样本实测上报（v0.52 ADR-0073）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window_id": {"type": "string", "description": "观察视窗 ID"},
                "scan": {
                    "type": "boolean",
                    "description": "是否全域扫描当前租户内活跃观察视窗",
                    "default": False,
                },
                "target_type": {
                    "type": "string",
                    "description": "过滤/创建目标类型：param | rule | proposal",
                },
                "record_sample": {
                    "type": "boolean",
                    "description": "是否为样本上报模式",
                    "default": False,
                },
                "success": {
                    "type": "boolean",
                    "description": "样本执行成败",
                    "default": True,
                },
                "latency_ms": {"type": "number", "description": "样本耗时 (ms)"},
                "score_delta": {"type": "number", "description": "样本收益分差"},
                "create": {
                    "type": "boolean",
                    "description": "是否创建新观察视窗",
                    "default": False,
                },
                "target_id": {"type": "string", "description": "观察目标实体 ID"},
                "required_days": {"type": "integer", "default": 7, "description": "达标观察天数"},
                "min_samples": {"type": "integer", "default": 10, "description": "达标最小样本数"},
                # 票 26：与 REST 面同参同语义（routes_cehou.py「模拟观察天数
                # （测试/巡检指定）」）——治理杠杆必须 tools/list 可见，不得暗门。
                "mock_days_observed": {
                    "type": "integer",
                    "description": "模拟观察天数（测试/巡检指定，覆盖实测观察窗天数）",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "shishi_vault": {
        "description": "石室：高密核心记忆金匮封存、防篡改验真与封存块检索（v0.53 ADR-0074）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "block": {
                    "type": "string",
                    "description": "核心记忆块名：identity | policy | task",
                    "enum": ["identity", "policy", "task"],
                },
                "content": {
                    "type": "string",
                    "description": "核心记忆正文（封存或更新时提供）",
                },
                "is_immutable": {
                    "type": "boolean",
                    "description": "是否施加金匮锁定（锁定后非管理员不可改写）",
                    "default": True,
                },
                "verify": {
                    "type": "boolean",
                    "description": "是否对核心记忆执行防篡改哈希签名验真",
                    "default": False,
                },
                "namespace": {
                    "type": "string",
                    "description": "命名空间（默认 default）",
                    "default": "default",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "qingniao_messenger": {
        "description": "青鸟：多智能体记忆信使派发、信箱查收与签收回执确认（v0.54 ADR-0075）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sender_agent_id": {
                    "type": "string",
                    "description": "发信智能体标识",
                },
                "receiver_agent_id": {
                    "type": "string",
                    "description": "收信智能体标识（* 为广播）",
                },
                "subject": {
                    "type": "string",
                    "description": "信函主题",
                },
                "content": {
                    "type": "string",
                    "description": "记忆正文内容（派发时必须提供）",
                },
                "priority": {
                    "type": "string",
                    "description": "优先级：high | normal | low",
                    "default": "normal",
                },
                "action": {
                    "type": "string",
                    "description": "签收动作：ack | reject",
                    "enum": ["ack", "reject"],
                },
                "letter_id": {
                    "type": "string",
                    "description": "目标信函 ID（签收确认时提供）",
                },
                "status": {
                    "type": "string",
                    "description": "查收信箱时的状态过滤（pending | acknowledged 等）",
                },
                "limit": {
                    "type": "integer",
                    "description": "查收信箱最大返回条数",
                    "default": 20,
                },
                "namespace": {
                    "type": "string",
                    "description": "命名空间（默认 default）",
                    "default": "default",
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
    "shiyi_pipeline": {
        "description": "拾遗：主流水线混合检索结合自适应零召回补偿（v0.55 ADR-0076）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "主流水线检索与自适应补救目标查询文本",
                },
                "top_k": {
                    "type": "integer",
                    "description": "最大召回条数（默认 5）",
                    "default": 5,
                },
                "domain": {
                    "type": "string",
                    "description": "限定辨域：user/session/agent/all",
                    "enum": ["user", "session", "agent", "all"],
                },
                "allow_shiyi": {
                    "type": "boolean",
                    "description": "零召回时是否允许自适应唤醒拾遗补偿",
                    "default": True,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
            "required": ["query"],
        },
    },
    "pisha_refine": {
        "description": "披沙：候选记忆递归提纯去噪、多轨指代消解与置信度重估（v0.56 ADR-0077）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "待精炼的原始文本（纯文本模式）",
                },
                "candidate_id": {
                    "type": "string",
                    "description": "待精炼的候选记忆 ID（记录落库模式）",
                },
                "context": {
                    "type": "string",
                    "description": "上下文背景信息",
                    "default": "",
                },
                "entity_hints": {
                    "type": "object",
                    "description": "已知实体映射线索，辅助确定性指代消解",
                },
                "batch": {
                    "type": "boolean",
                    "description": "是否为模糊带批量扫描模式",
                    "default": False,
                },
                "min_conf": {
                    "type": "number",
                    "description": "批量模式模糊带最小置信度",
                    "default": 0.15,
                },
                "max_conf": {
                    "type": "number",
                    "description": "批量模式模糊带最大置信度",
                    "default": 0.6,
                },
                "limit": {
                    "type": "integer",
                    "description": "批量模式最大处理候选数",
                    "default": 20,
                },
                "user_id": {"type": "string", "description": "操作租户/用户 ID"},
            },
        },
    },
}

TOOL_HANDLERS = {
    "cognitive_context": handle_cognitive_context,
    "search": handle_search,
    "graph_expand_search": handle_graph_expand_search,
    "add": handle_add,
    "feedback": handle_feedback,
    "backfill": handle_backfill,
    "candidates_pending": handle_candidates_pending,
    "candidate_review": handle_candidate_review,
    "candidate_refine": handle_candidate_refine,
    "triage_analyze": handle_triage_analyze,
    "triage_apply": handle_triage_apply,
    "triage_auto_pilot": handle_triage_auto_pilot,
    "kaogong_eval": handle_kaogong_eval,
    "memory_consolidate": handle_memory_consolidate,
    "consolidation_report": handle_consolidation_report,
    "probe_detect": handle_probe_detect,
    "probe_resolve": handle_probe_resolve,
    "get_digest": handle_get_digest,
    "raw_add": handle_raw_add,
    "obsidian_sync": handle_obsidian_sync,
    "rollback": handle_rollback,
    "revive_consolidated": handle_revive_consolidated,
    "conflicts_list": handle_conflicts_list,
    "conflict_resolve": handle_conflict_resolve,
    "add_dialogue": handle_add_dialogue,
    "dialogue_add_async": handle_dialogue_add_async,
    "dialogue_task_status": handle_dialogue_task_status,
    "scene_get": handle_scene_get,
    "scenes_list": handle_scenes_list,
    "recall_report": handle_recall_report,
    "mem_help": handle_mem_help,
    "mem_sync": handle_mem_sync,
    "mem_create_skill": handle_mem_create_skill,
    "offload_read": handle_offload_read,
    "wiki_read": handle_wiki_read,
    "mem_recent": handle_mem_recent,
    "mem_stats": handle_mem_stats,
    "mem_health": handle_mem_health,
    "autodream_report": handle_autodream_report,
    "autodream_trigger": handle_autodream_trigger,
    "proposals_list": handle_proposals_list,
    "proposal_decide": handle_proposal_decide,
    "tree_view": handle_tree_view,
    "tree_add": handle_tree_add,
    "tree_assign": handle_tree_assign,
    "crystals_list": handle_crystals_list,
    "crystals_detect": handle_crystals_detect,
    "crystal_decide": handle_crystal_decide,
    "crystal_promote": handle_crystal_promote,
    "reflect_run": handle_reflect_run,
    "mem_usage": handle_mem_usage,
    "core_memory_get": handle_core_memory_get,
    "verbatim_search": handle_verbatim_search,
    "graph_view": handle_graph_view,
    "checkpoint_write": handle_checkpoint_write,
    "checkpoint_latest": handle_checkpoint_latest,
    "persona_get": handle_persona_get,
    "persona_set": handle_persona_set,
    "scratchpad_get": handle_scratchpad_get,
    "scratchpad_write": handle_scratchpad_write,
    "causal_trace": handle_causal_trace,
    "event_timeline": handle_event_timeline,
    "get_xuanjing_graph": handle_get_xuanjing_graph,
    "memory_archived_search": handle_memory_archived_search,
    "memory_unarchive": handle_memory_unarchive,
    "memory_health_inspect": handle_memory_health_inspect,
    "memory_audit_report": handle_memory_audit_report,
    "memory_tanyi_probe": handle_memory_tanyi_probe,
    "cognitive_summary": handle_cognitive_summary,
    "causal_counterfactual": handle_causal_counterfactual,
    "causal_project_impact": handle_causal_project_impact,
    "conflict_scan_consistency": handle_conflict_scan_consistency,
    "conflict_deep_arbitrate": handle_conflict_deep_arbitrate,
    "dossier_create": handle_dossier_create,
    "dossier_focus": handle_dossier_focus,
    "zhishu_check": handle_zhishu_check,
    "muci_catalog": handle_muci_catalog,
    "qijuzhu_chronicle": handle_qijuzhu_chronicle,
    "famen_skill": handle_famen_skill,
    "zuozheng_evidence": handle_zuozheng_evidence,
    "shiyi_remedy": handle_shiyi_remedy,
    "jiaochou_collate": handle_jiaochou_collate,
    "niyi_deliberate": handle_niyi_deliberate,
    "diben_anchor": handle_diben_anchor,
    "cehou_observe": handle_cehou_observe,
    "shishi_vault": handle_shishi_vault,
    "qingniao_messenger": handle_qingniao_messenger,
    "shiyi_pipeline": handle_shiyi_pipeline,
    "pisha_refine": handle_pisha_refine,
    "kaogong_inspect": handle_kaogong_inspect,
    "sanxing_remedy": handle_sanxing_remedy,
    "zhaji_distill": handle_zhaji_distill,
    "zhiming_lifecycle": handle_zhiming_lifecycle,
    "gouchen_dredge": handle_gouchen_dredge,
    "mokan_cross_verify": handle_mokan_cross_verify,
    # 贯珠（ADR-0049 召回链）：曾在 TOOLS 广告、handle_recall_chain 也已实现，
    # 但本表漏登记 → 客户端调用即 KeyError → -32603 internal error。
    # 一致性由 tests/test_mcp.py::test_every_advertised_tool_has_handler 把守。
    "recall_chain": handle_recall_chain,
}


# 核心工具列表（针对 Hermes 等对话宿主上下文瘦身，ADR-0029/Ticket 06）。
# 票 05 续31 起它也是 MCP 默认档（不设 LANTAI_MCP_PROFILE 时）的全部暴露面。
#
# `offload_read`（巡检 2026-11-06 22:00 补入）：shell_hook 注入帧里超长记忆只放
# 摘要 + 「可调用 offload_read 工具查看」（`scripts/shell_hook.py::_OFFLOAD_SUFFIX`
# 与 `_RECALL_TOOLS_GUIDE_TRUNCATED`），续31 收窄后默认档却拒绝它（-32602
# unknown tool）——注入帧在叫模型调一个默认根本不存在的工具。它只读、按
# memory_id 反查归属（principal=None 也收敛校验，见 offload_service 票 10）、
# 文件名白名单 + 防穿越，属于日常读链路本身的一环。合同锁：
# `tests/test_hook_named_tools_in_default_profile.py`——注入帧点名的工具必须都在本集合内。
HERMES_CORE_TOOLS = frozenset(
    {"search", "add", "feedback", "core_memory_get", "mem_recent", "offload_read"}
)

# 显式全量档：唯一能把暴露面放回全量注册表的取值（票 05 续31，G3 收窄）。
MCP_FULL_PROFILE = "full"


def _get_active_tools() -> dict:
    """当前 profile 下允许广告/执行的工具集。

    票 05 续31 之前的旧语义是「白名单外一律全量」：不设 `LANTAI_MCP_PROFILE`
    直接 `return TOOLS`（96/96），`safe`/`none`/拼错的档位同样**静默保持全量**
    ——一个大小写笔误就把暴露面从 5 放回 96，`tools/call` 的分发面随之放行全部
    工具的真实执行（评审线 N-04/C-15/R-02，G3 契约违反）。旧语义等于把「没人
    配置」当成「全都想要」，安全默认恰恰是最不安全的那一档。

    现语义（默认最小暴露 + fail-closed）：
    - 不设 / 空 / 未知取值 ⇒ `HERMES_CORE_TOOLS` 核心集；未知非空取值额外告警，
      绝不静默（「设了个看着安全的值却一点没收窄」正是被禁的形态）。
    - 只有显式 `LANTAI_MCP_PROFILE=full`（别名 `MCP_TOOL_PROFILE`）才给全量注册表
      ——要 96 个工具必须有人白纸黑字选它。

    口径写进发布流程：见 `docs/release-process.md`「MCP 默认最小暴露」与
    `scripts/release_check.py::mcp_exposure_issue()` 的判据说明。
    """
    profile = (
        (os.environ.get("LANTAI_MCP_PROFILE") or os.environ.get("MCP_TOOL_PROFILE") or "")
        .strip()
        .lower()
    )
    if profile == MCP_FULL_PROFILE:
        return TOOLS
    if profile and profile not in ("hermes", "core", "slim", "minimal"):
        # fail-closed：认不出来的档位一律按最小面走，并且说破——静默回落是全量
        # 暴露的入口，不是「宽容」。
        warnings.warn(
            f"未知的 MCP 工具档位 {profile!r}：已 fail-closed 到核心集 "
            f"{sorted(HERMES_CORE_TOOLS)}；要全量注册表请显式设 "
            f"LANTAI_MCP_PROFILE={MCP_FULL_PROFILE}",
            stacklevel=2,
        )
    return {k: v for k, v in TOOLS.items() if k in HERMES_CORE_TOOLS}


_COGNITIVE_FENCE_TOOLS = frozenset(
    {
        "niyi_deliberate",
        "jiaochou_collate",
        "diben_anchor",
        "shiyi_remedy",
        "shiyi_pipeline",
        "shishi_vault",
    }
)
_COGNITIVE_TEXT_FIELDS = frozenset(
    {
        "content",
        "document",
        "text_a",
        "text_b",
        "synthesized_proposal",
        "active_intent",
        "next_action",
        "working_context",
        "key_decisions",
        "open_notes",
        "text_summary",
        "query",
        "deliberation_reason",
        "drift_reason",
        "audit_summary",
        "description",
        "reason",
        "common_summary",
        "divergence_summary",
        "correction_suggestion",
        "overlap_tokens",
        "divergence_tokens",
        "divergence_tokens_a",
        "divergence_tokens_b",
        "common_tokens",
        "remedy_reason",
        "metadata",
        "structure",
        "tags",
        "after_patch",
        "conflicting_fields",
    }
)
_COGNITIVE_NAVIGATION_TOOLS = frozenset({"muci_catalog", "famen_skill"})
_COGNITIVE_NAVIGATION_TEXT_FIELDS = frozenset({"tags", "topic", "summary", "task", "metadata"})


def _fence_cognitive_result(
    value: Any,
    *,
    data: bool = False,
    text_fields: frozenset[str] = _COGNITIVE_TEXT_FIELDS,
) -> Any:
    """Fence canonical body fields too: a fenced sibling cannot protect a raw copy.

    Keep this at the model-facing transport boundary. Engine/service dictionaries
    remain usable for computation and REST clients; IDs, enums and numbers retain
    their protocol meanings. Arbitrary patch and metadata values inherit fencing.
    """
    if isinstance(value, dict):
        return {
            key: _fence_cognitive_result(
                child, data=data or key in text_fields, text_fields=text_fields
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [
            _fence_cognitive_result(child, data=data, text_fields=text_fields) for child in value
        ]
    if data and isinstance(value, str):
        return wrap_as_data(value)
    return value


def handle(msg: object, *, session: McpAppSession | None = None) -> dict | None:
    if not isinstance(msg, dict):
        # 票 52：非对象 JSON 帧（[1]/"str"/null）此前在 msg.get("id") 即
        # AttributeError——serve 循环里一个畸形帧即打死进程。回 -32600
        # （id 不可判定置 null，JSON-RPC 允许），服务必须活下去。
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "invalid request: frame must be an object"},
        }
    mid = msg.get("id")
    method = msg.get("method")
    if not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32600, "message": "invalid request: method must be a string"},
        }
    if mid is None and method.startswith("notifications/"):
        return None  # Notifications never receive responses, including invalid versions.
    meta = request_metadata(msg.get("params"))
    modern = meta is not None
    if modern:
        error = validate_metadata(meta)
        if error is not None:
            return {"jsonrpc": "2.0", "id": mid, "error": error}
    supports_apps = (
        client_supports_mcp_apps(meta[CAPABILITIES_META_KEY])
        if modern
        else session is not None and session.supports_mcp_apps
    )
    active_tools = _get_active_tools()
    if method == "server/discover":
        return {"jsonrpc": "2.0", "id": mid, "result": discovery_result()}
    if modern and method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32601, "message": "initialize is legacy-only"},
        }
    if method == "initialize":
        params = msg.get("params")
        capabilities = params.get("capabilities") if isinstance(params, dict) else None
        if session is not None:
            session.supports_mcp_apps = client_supports_mcp_apps(capabilities)
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "lantai", "version": "0.70.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        listed_tools = dict(sorted(active_tools.items())) if modern else active_tools
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": complete_result(
                {
                    "tools": app_tools(
                        listed_tools,
                        enabled=supports_apps,
                    )
                },
                modern=modern,
                listing=True,
            ),
        }
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": complete_result(
                {
                    "resources": app_resources(
                        enabled=supports_apps,
                        active_tools=active_tools,
                    )
                },
                modern=modern,
                listing=True,
            ),
        }
    if method == "resources/read":
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "params must be an object"},
            }
        if not supports_apps:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "unknown resource"},
            }
        try:
            content = read_app_resource(params.get("uri"), active_tools=active_tools)
        except ValueError as exc:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": str(exc)},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32603, "message": f"resource read failed: {type(exc).__name__}"},
            }
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": complete_result({"contents": [content]}, modern=modern),
        }
    if method == "tools/call":
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "params must be an object"},
            }
        name = params.get("name", "")
        args = params.get("arguments", {})
        if not isinstance(params, dict) or not isinstance(args, dict):
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "params/arguments must be objects"},
            }
        if not isinstance(name, str) or name not in active_tools:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": f"unknown tool: {name}"},
            }
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            # 广告了却没有处理器：如实报「缺什么」，不让 KeyError 的 type name
            # 泄露成毫无信息量的 "internal error: KeyError"（recall_chain 曾如此）。
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {
                    "code": -32603,
                    "message": f"tool {name} is advertised but has no registered handler",
                },
            }
        # Parse attribution only for the supported five; unrelated tools keep
        # their legacy argument behavior. Host metadata wins over model labels,
        # not explicit origin.
        try:
            if name in _ATTRIBUTION_TOOLS:
                meta = params.get("_meta")
                context = parse_mcp_attribution(meta)
                args = dict(args)
                if isinstance(meta, dict) and ATTRIBUTION_META_KEY in meta:
                    args["attribution"] = context
                elif "attribution" in args:
                    args["attribution"] = _validated_attribution(args["attribution"])
        except (ValueError, TypeError):
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "invalid attribution metadata"},
            }
        # 循环守卫（票据 .scratch/mcp-loop-guard/01）：同工具+参数指纹窗口内
        # 失败达阈值即熔断；拒绝时 handler 不执行，宿主收到带 retry_after 的
        # 明确信号，不再每轮白撞。成功调用不限流（上游原义）。
        guard = _get_guard() if _guard_instance is None else _guard_instance
        token = None
        rejection = None
        if guard.enabled:
            try:
                token, rejection = guard.begin(_fingerprint(name, args))
            except Exception:
                token, rejection = None, None  # 守卫自身故障不放大火：放行
        if rejection is not None:
            return {"jsonrpc": "2.0", "id": mid, "error": rejection}
        try:
            result = handler(args)
        except (ValueError, ValidationError) as e:
            if token is not None:
                guard.finish(token, failed=True)
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(e)}}
        except Exception as e:
            if token is not None:
                guard.finish(token, failed=True)
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32603, "message": f"internal error: {type(e).__name__}"},
            }
        try:
            # 票 52：响应组装必须同在守卫内——handler 成功但结果含裸 datetime
            # （checkpoint_latest）时 dumps 的 TypeError 此前冲出 handle() 杀死
            # 进程。allow_nan=False 把 NaN 静默非法 JSON（审计登记项）转成显式错。
            # 计入 guard 失败：恒返不可序列化输出的工具也要能被熔断。
            if name in _COGNITIVE_FENCE_TOOLS:
                result = _fence_cognitive_result(result)
            elif name in _COGNITIVE_NAVIGATION_TOOLS:
                result = _fence_cognitive_result(
                    result, text_fields=_COGNITIVE_NAVIGATION_TEXT_FIELDS
                )
            text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as e:
            if token is not None:
                guard.finish(token, failed=True)
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {
                    "code": -32603,
                    "message": f"response serialization failed: {type(e).__name__}",
                },
            }
        if token is not None:
            guard.finish(token, failed=False)
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": complete_result({"content": [{"type": "text", "text": text}]}, modern=modern),
        }
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def _configure_stdio_utf8() -> None:
    """stdio 服务入口专用：把标准流强制成 UTF-8（不在 import 期做）。

    Windows 默认用 GBK 读写 stdin/stdout；Hermes 按 UTF-8 传 JSON（含中文 query），
    若按 GBK 读则中文全变乱码（如「你好」→「浣犲ソ」）→ 检索零命中、注入全失效。
    必须在任何 stdin/stdout 读写前执行，但**只在该进程真被当 stdio 服务拉起时**执行；
    写在模块顶部会波及一切 importer 的进程标准流（票 05 续15）。Python 3.7+ reconfigure；
    旧版靠 PYTHONIOENCODING 兜底。
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def _emit_error_frame(mid, type_name: str) -> None:
    """兜底错误帧（票 52）：主循环存活契约的最后防线——单帧只值一条 -32603，
    服务进程不得因任何一帧的异常退出。"""
    frame = {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32603, "message": f"internal error: {type_name}"},
    }
    sys.stdout.write(json.dumps(frame, ensure_ascii=False) + "\n")
    sys.stdout.flush()


_MAX_LINE_CHARS = 1_000_000

# 票 76：超长行不解析全帧（防内存耗尽是长度守卫的存在理由），id 用受限正则
# 尽力提取——值形态限 JSON 标量、字符串定长上界；提取不到按无 id 处理。
# 误配最坏只是拒绝帧的 id 装饰错，不回帧才是协议伤害（客户端只能等到超时）。
# 整数臂 19 位：int64 生态事实空间（毫秒时间戳 13 位、雪花 id 在其内）；上界
# 同时挡住 json.loads 对 >4300 位整数的 ValueError 炸点，不可放宽为无界 \d+。
_OVERSIZE_ID_RE = re.compile(r'"id"\s*:\s*("(?:[^"\\]|\\.){0,128}"|-?\d{1,19}\b|true|false|null)')


def _oversize_reject(line: str) -> dict | None:
    """超长行拒绝帧（票 76）：拒绝要有响应，静默吞让带 id 的客户端只能等超时。

    带 id 回 -32600；无 id（通知形态）按规范静默。stderr 留痕由调用方做
    （诊断通道，非协议面，两种形态都留一行）。
    """
    m = _OVERSIZE_ID_RE.search(line)
    if m is None:
        return None
    try:
        rid = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(rid, (int, str)):
        return None  # null/true/false 等非请求 id 形态按通知对待
    return {
        "jsonrpc": "2.0",
        "id": rid,
        "error": {
            "code": -32600,
            "message": (
                f"request line exceeds {_MAX_LINE_CHARS} chars "
                f"(got {len(line)}); rejected without parsing"
            ),
        },
    }


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def main():
    _configure_stdio_utf8()
    session = McpAppSession()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if len(line) > _MAX_LINE_CHARS:
            # 票 76：拒绝要有响应——带 id 回 -32600 错误帧；无 id 按通知静默。
            # stderr 各留一行（诊断通道，非协议面），方向不变：超长帧不进解析。
            reject = _oversize_reject(line)
            sys.stderr.write(
                f"lantai-mcp: dropped oversize line ({len(line)} chars > "
                f"{_MAX_LINE_CHARS}); replied="
                + ("error frame" if reject is not None else "none (no id)")
                + "\n"
            )
            sys.stderr.flush()
            if reject is not None:
                sys.stdout.write(json.dumps(reject, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            continue
        try:
            msg = json.loads(line, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            # JSONDecodeError 之外，大整数和深层 JSON 也会在分发守卫前失败。
            # 与桥接入口同口径：坏 JSON 静默丢弃，后续请求继续处理。
            continue
        # 票 52：单帧只值一条错误响应——handle 或响应组装的任何异常都不得冲出
        # 主循环（此前 checkpoint_latest 的裸 datetime 一帧即杀死整个 stdio
        # 服务，全部工具失联）。mid 先取，兜底帧保住请求关联。
        mid = msg.get("id") if isinstance(msg, dict) else None
        try:
            resp = handle(msg, session=session)
        except Exception as e:
            _emit_error_frame(mid, type(e).__name__)
            continue
        if resp is not None:
            try:
                out = json.dumps(resp, ensure_ascii=False, allow_nan=False)
            except Exception as e:
                _emit_error_frame(mid, type(e).__name__)
                continue
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
