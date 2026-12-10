from fastapi import APIRouter, Depends, HTTPException, Query

from lantai.core.auth import Principal, get_current_user, require_admin
from lantai.models.schemas import SourceReq
from lantai.services.source_service import (
    add_source,
    list_candidates,
    list_sources,
    run_ingest,
)

router = APIRouter()


@router.post("/sources")
def add_source_route(req: SourceReq, ctx=Depends(get_current_user)):
    """创建来源（落归属，票 .scratch/readside-gaps/10）。

    `config` 是连接凭证（token/密码），无主来源等于把凭据公开挂墙上。
    """
    return add_source(req, principal=ctx)


@router.get("/sources")
def list_sources_route(ctx=Depends(get_current_user)):
    """列出来源（归属收窄 + config 脱敏，票 .scratch/readside-gaps/10）。"""
    return list_sources(principal=ctx)


@router.post("/ingest/run")
def ingest_run_route(principal: Principal = Depends(require_admin)):
    """直跑摄取 worker（票 19 复查补刀：此前零身份——与 `/workers/ingest/run`
    触发同一 `run_ingest_once`，不挂闸则守卫被平行 URL 整体架空）。全局
    动作面，仅 admin（runner 系统身份）。

    并发冲突译 409（交叉审计 2026-11-24）：worker 侧新增单飞锁，另一路正在跑时
    `run_ingest_once` 抛 `RuntimeError("ingest is already running")`。同源入口
    `/workers/ingest/run`（routes_monitor）早已把同类 `RuntimeError` 译成 409；
    本路由此前裸调，并发时泄漏成 500，且与 `ingest_worker.py` 注释「路由映射
    409」不符。与平行入口同口径，不另创造状态码。
    """
    try:
        return run_ingest()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/candidates")
def list_candidates_route(
    # 票 42：1..200（候选类上界）
    status: str = "new",
    limit: int = Query(20, ge=1, le=200),
    ctx=Depends(get_current_user),
):
    """候选列表（`status` 过滤 + 归属收窄）。

    归属（票 .scratch/readside-gaps/07 修法口径 2）：此前一个身份都不取，
    把别人的候选 `summary` / `claims` / `contradictions` 明文连同 `id`
    一起吐出来。注意**这条不是 `/candidates/pending`**——那条 Ticket 02
    已修，读的是同一个 `MemoryCandidate` 表但走 `candidate_service`。
    """
    return list_candidates(status, limit, principal=ctx)


@router.delete("/documents/{document_id}")
def delete_document_route(document_id: str, principal=Depends(get_current_user)):
    """Delete an unaffected document; derived records need explicit confirmation."""
    from lantai.services.deletion_service import delete_unaffected_source

    try:
        delete_unaffected_source("document", document_id, principal=principal)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # The legacy document route treats an already absent document as success.
    return {"ok": True, "deleted_document_id": document_id, "deleted_memories": 0}
