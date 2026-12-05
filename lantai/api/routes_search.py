from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator

from lantai.core.acl import filter_results_by_lanes
from lantai.core.attribution import attribution_dict
from lantai.core.auth import Principal, get_current_user
from lantai.gate.prefilter import relevance_check
from lantai.models.schemas import SearchReq
from lantai.retrieval.hybrid import hybrid_search

router = APIRouter()


@router.post("/search")
def search(
    req: SearchReq,
    trace: bool = False,
    explain: bool = False,
    ctx: Principal = Depends(get_current_user),
    request: Request = None,
):
    if request is not None:
        request.state.cognitive_summary_principal = ctx
        request.state.suppress_cognitive_summary = (
            req.namespace is not None
            or any((req.lanes, req.memory_types, req.domain, req.shared_scope))
            or any(
                value is not None
                for value in (req.as_of, req.as_of_recorded, req.time_from, req.time_to)
            )
        )
    # Dedicated body attribution labels only this retrieval event. Never mutate
    # Principal/session scope or change cross-session recall through this field.
    request_context = attribution_dict(req.attribution) or {}
    event_session_id = request_context.get("request_session_id") or ctx.session_id
    # Step 1: 启发式闸门预过滤（拾遗 ADR-0028：支持 req.force 透传放行）
    gate = relevance_check(req.query, user_id=ctx.user_id)
    if not req.force and not gate["needs_memory"]:
        # 闸门拦截也算一次观测（zero_result=True 的意义之一）；但该轮从未进入
        # 检索、无 eval/弱标注价值，原话写入即脱（v0.68 票 11，ADR-0084 §2.5
        # 增补）——is_system_noise/estimated_tokens 等标记仍以原查询照算。
        event_id = _try_log(
            req,
            [],
            0,
            gate,
            session_id=event_session_id,
            principal=ctx,
            persist_query=False,
            request_id=request_context.get("request_id"),
        )
        return {"results": [], "gate": gate, "event_id": event_id}

    # Step 2: 混合检索
    import time

    t0 = time.perf_counter()
    from datetime import datetime as _dt

    def _parse_dt(v):
        return _dt.fromisoformat(v) if v else None

    result = hybrid_search(
        req.query,
        req.top_k,
        req.memory_types,
        req.lanes,
        req.use_rerank,
        trace=trace,
        explain=explain,
        domain=req.domain,
        principal=ctx,
        as_of=_parse_dt(req.as_of),
        as_of_recorded=_parse_dt(req.as_of_recorded),
        time_from=_parse_dt(req.time_from),
        time_to=_parse_dt(req.time_to),
        shared_scope=req.shared_scope,
        **({"namespace": req.namespace} if req.namespace is not None else {}),
    )
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if trace and isinstance(result, tuple):
        results, trace_steps = result
    else:
        results = result
    # ACL：检索结果按绑定 lane 集收窄（宁 miss 不放行未绑定 lane）
    results = filter_results_by_lanes(results, ctx.allowed_lanes)
    # 更正闸（v0.68 票 13）：REST `/search` 是更正闸消费方普查的第三缺口——
    # shell_hook 注入面（PR #30）、MCP handle_search（票 02）、context.py SQL
    # 过滤（票 02）都已挂闸，本面此前新旧两条裸正文并列返回（探针
    # `.scratch/_v068_probe_ticket13_rest_supersede.py` 实锤）。闸位对齐票 02
    # mcp 半步：filter_results_by_lanes 之后、_try_log/build_evidence 之前——
    # 「新值在场」按最终可见集判定，被丢旧值不进检索事件/回执/evidence；
    # 时效视图（as_of/as_of_recorded/time_from/time_to 任一在场）是历史查询面，
    # 整段跳过、逐字旧行为。开关沿用 SHELL_HOOK_SUPERSEDED_GUARD（跨面复用债
    # 已在票 02 评审登记，不新增开关不还债）。
    if not any((req.as_of, req.as_of_recorded, req.time_from, req.time_to)):
        from lantai.retrieval.supersede import _apply_supersede_guard

        results = _apply_supersede_guard(results, req.query)
    event_id = _try_log(
        req,
        results,
        latency_ms,
        gate,
        session_id=event_session_id,
        principal=ctx,
        request_id=request_context.get("request_id"),
    )
    from lantai.retrieval.evidence import build_evidence

    evidence = build_evidence(results, principal=ctx)
    if trace and isinstance(result, tuple):
        return {
            "results": results,
            "gate": gate,
            "trace": trace_steps,
            "event_id": event_id,
            "evidence": evidence,
        }
    return {"results": results, "gate": gate, "event_id": event_id, "evidence": evidence}


class GraphExpandReq(BaseModel):
    query: str
    top_k: int = 5
    max_hops: int = 2
    # 票 42 修复目标 2 点名浮点:min_edge_conf 越界修复前直传检索层(负阈值把
    # 全部边捞进联想面);[0,1] 与 EdgeReq.confidence 同族。top_k/max_hops 有
    # 结构性帽 max_expanded=10 兜底,残余登记见 tests/test_rest_param_bounds.py
    min_edge_conf: float = Field(default=0.5, ge=0.0, le=1.0)
    domain: str | None = None
    namespace: str | None = None
    as_of: str | None = None
    as_of_recorded: str | None = None
    time_from: str | None = None
    time_to: str | None = None

    @field_validator("namespace", mode="before")
    @classmethod
    def _check_namespace(cls, value):
        from lantai.core.acl import validate_optional_namespace

        return validate_optional_namespace(value)

    @field_validator("as_of", "as_of_recorded", "time_from", "time_to")
    @classmethod
    def _check_temporal_datetime(cls, value: str | None) -> str | None:
        from datetime import datetime

        if value is not None:
            datetime.fromisoformat(value)
        return value


@router.post("/search/graph_expand")
def search_graph_expand(
    req: GraphExpandReq, ctx: Principal = Depends(get_current_user), request: Request = None
):
    """贯珠（ADR-0035）：图增强混合检索。

    归属（票 `.scratch/readside-gaps/17`）：`ctx` 此前只取了
    `allowed_lanes`（泳道检查，不是归属检查），人本身没往下传。
    """
    from datetime import datetime

    from lantai.retrieval.graph_retriever import graph_augmented_search

    view_kwargs = {
        key: datetime.fromisoformat(value)
        for key in ("as_of", "as_of_recorded", "time_from", "time_to")
        if (value := getattr(req, key, None)) is not None
    }
    if (namespace := getattr(req, "namespace", None)) is not None:
        view_kwargs["namespace"] = namespace
    if request is not None:
        request.state.cognitive_summary_principal = ctx
        request.state.suppress_cognitive_summary = bool(view_kwargs or req.domain)

    result = graph_augmented_search(
        query=req.query,
        top_k=req.top_k,
        max_hops=req.max_hops,
        min_edge_conf=req.min_edge_conf,
        domain=req.domain,
        allowed_lanes=ctx.allowed_lanes,
        principal=ctx,
        **view_kwargs,
    )
    result["primary_results"] = filter_results_by_lanes(
        result["primary_results"], ctx.allowed_lanes
    )
    return result


def _try_log(
    req,
    results: list,
    latency_ms: int,
    gate: dict,
    *,
    session_id: str | None = None,
    request_id: str | None = None,
    principal=None,
    persist_query: bool = True,
) -> str | None:
    """检索事件埋点（方向二）：失败不影响主链路。返回 event_id 供生成侧回填。

    session_id 透传（v022 票据 05）：写活性判据用「带 session 的真实会话读」，
    不能拿后台巡检量凑数——探针读到的是自己的心跳（上游事故）。

    principal 透传（票 .scratch/readside-gaps/10）：事件要落发起者的
    `user_id`，读侧 `recent_retrieval_events` 才能按归属收窄。身份就在
    本函数调用方 `ctx` 手上，不在别处另取。"""
    try:
        from lantai.observability.retrieval_log import log_retrieval

        return log_retrieval(
            req.query,
            results,
            latency_ms=latency_ms,
            gate=gate,
            lanes=req.lanes,
            session_id=session_id,
            request_id=request_id,
            principal=principal,
            persist_query=persist_query,
        )
    except Exception:
        return None  # 埋点必须零侵入
