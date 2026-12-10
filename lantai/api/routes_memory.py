from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from lantai.cognition.chenfeng import search_archived_memories, unarchive_memory_entry
from lantai.cognition.shishi import ShishiConflictError
from lantai.core.auth import Principal, get_current_user
from lantai.models.schemas import AddMemoryReq, RawMemoryReq
from lantai.services.memory_service import (
    add_memory,
    add_memory_async,
    add_raw_memory,
    get_core_memory,
    list_memories,
    put_core_memory,
)

router = APIRouter()


class UnarchiveReq(BaseModel):
    reason: str = ""


class DeletionPreviewReq(BaseModel):
    source_kind: Literal["memory", "document", "message"]
    source_id: str


class DeletionApplyReq(DeletionPreviewReq):
    action: Literal["retract", "delete"] = "retract"
    preview_token: str
    confirm: bool = False


@router.post("/deletions/preview")
def deletion_preview_route(req: DeletionPreviewReq, ctx: Principal = Depends(get_current_user)):
    from lantai.services.deletion_service import preview_deletion

    return preview_deletion(req.source_kind, req.source_id, principal=ctx)


@router.post("/deletions/apply")
def deletion_apply_route(req: DeletionApplyReq, ctx: Principal = Depends(get_current_user)):
    from lantai.services.deletion_service import apply_deletion

    try:
        return apply_deletion(
            req.source_kind,
            req.source_id,
            action=req.action,
            preview_token=req.preview_token,
            confirm=req.confirm,
            principal=ctx,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class PutCoreMemoryReq(BaseModel):
    """票 71：核心记忆块写请求改 JSON body 接收——identity/task/policy 正文
    （用户会放身份约束、政策口径、乃至密钥口令的地方）不得进 URL 查询串
    （uvicorn 访问日志默认含 query string，任何记 URL 的遥测/代理/浏览器
    历史同样带走；票 50 loggable 管日志插值管不到 URL 本身，须改契约）。
    MCP 层无 put 工具（core_memory_get 只读面），活消费方仅 UI studio.js
    一处——直接切换契约不留兼容层（普查臂锁定零残留）。"""

    block: str
    content: str
    namespace: str = "default"


@router.post("/add")
def add_memory_route(
    req: AddMemoryReq, async_mode: bool = False, ctx: Principal = Depends(get_current_user)
):
    if req.lane not in ctx.allowed_lanes:
        raise HTTPException(status_code=403, detail=f"Lane {req.lane} not allowed for agent")
    # principal=ctx（票 .scratch/readside-gaps/15）：去重此前在全库范围找
    # 最近邻，A 构造相似内容即可命中 B 的记忆并把它送进外部 LLM / 改它的
    # importance。带身份后按属主收敛。
    if async_mode:
        return add_memory_async(
            req, user_id=ctx.user_id or "default", tenant_id=ctx.tenant_id, principal=ctx
        )
    try:
        return add_memory(
            req, user_id=ctx.user_id or "default", tenant_id=ctx.tenant_id, principal=ctx
        )
    except ValueError as e:
        # 獬豸注入拒绝走 ValueError（同 dialogue 路由 422 范式）
        raise HTTPException(422, str(e))


@router.get("/core-memory")
def get_core_memory_route(namespace: str = "default", ctx: Principal = Depends(get_current_user)):
    # 必须把 principal 传下去（票 .scratch/ownership-gaps/04）：此前两个
    # /core-memory 端点都不带身份，A 写的 policy 块任意登录用户一读就到。
    return get_core_memory(namespace, principal=ctx)


@router.put("/core-memory")
def put_core_memory_route(req: PutCoreMemoryReq, ctx: Principal = Depends(get_current_user)):
    # 票 71：block/content 改 body 接收（query 只留零参数），正文撤出 URL 面
    try:
        return put_core_memory(req.block, req.content, req.namespace, principal=ctx)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ShishiConflictError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/add/raw")
def add_raw_memory_route(req: RawMemoryReq, ctx: Principal = Depends(get_current_user)):
    """原文直存（verbatim）：内容直入 FTS5+向量，零 LLM，不走提取/闸门/演化。"""
    if req.lane not in ctx.allowed_lanes:
        raise HTTPException(status_code=403, detail=f"Lane {req.lane} not allowed for agent")
    # 归属四元组必须随 principal 落列（票 .scratch/ownership-gaps/03）：
    # verbatim 是库里条数最多的一类，属主恒 NULL 会让按属主过滤的检索
    # （fts.py:160 的 `AND m.user_id = ?`）把它整类滤光。
    # principal=ctx（票 20/79）：add_raw_memory 的去重归属收窄以 principal
    # 形参为开关，MCP（handle_raw_add）与 obsidian（sync_obsidian_note）都
    # 透传了，REST 入口漏接线——不传则去重 SELECT 无归属过滤，A 提交与 B
    # 的 verbatim 行 sha256 相同的文本即命中 B 的行、拿到 B 的 memory_id。
    try:
        return add_raw_memory(
            req,
            user_id=ctx.user_id or "default",
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            principal=ctx,
        )
    except ValueError as e:
        # 獬豸注入拒绝走 ValueError（同 dialogue 路由 422 范式）
        raise HTTPException(422, str(e))


@router.get("/memories")
def list_memories_route(
    lane: str = "",
    status: str = "",
    decay_class: str = "",
    memory_type: str = "",
    limit: int = 50,
    offset: int = 0,
    ctx: Principal = Depends(get_current_user),
):
    """档案浏览（VAULT）：只读分页 + 过滤，受保护。

    必须传 principal（票 .scratch/ownership-gaps/01）：`build_memories_page`
    本就按 tenant/user/session/agent/allowed_lanes 建过滤条件，但不传就
    一个条件都不建——**任意登录用户可读全库记忆全文并拿到 ULID id**，
    而那个 id 正是 supersedes 边注入需要的目标预言机。
    同文件的 /add、/add/raw 与 routes_terminal.py:165 的 /terminal/graph
    都传了，只有这里漏了。
    """
    try:
        return list_memories(
            lane=lane,
            status=status,
            decay_class=decay_class,
            memory_type=memory_type,
            limit=limit,
            offset=offset,
            principal=ctx,
        )
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/memories/archived")
def search_archived_memories_route(
    query: str = "",
    lane: str = "",
    scene: str = "",
    time_from: datetime | None = None,
    time_to: datetime | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    ctx: Principal = Depends(get_current_user),
):
    """尘封（Chenfeng · 归档记忆专栏检索）：只读分页与过滤。受行级租户安全保护。

    `limit`/`offset` 用 `Query` 声明界（2026-11-24）：裸 int 会把
    `limit=-1` 原样交给 SQLite，而 `LIMIT -1` 是无上限——一次拉回全部归档
    记忆全文。引擎侧另有一层同口径的拒绝（`search_archived`），两面不许单边放宽。
    """
    try:
        return search_archived_memories(
            query=query,
            lane=lane,
            scene=scene,
            time_from=time_from,
            time_to=time_to,
            limit=limit,
            offset=offset,
            principal=ctx,
        )
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/memories/{memory_id}/unarchive")
def unarchive_memory_route(
    memory_id: str,
    req: UnarchiveReq | None = None,
    ctx: Principal = Depends(get_current_user),
):
    """尘封·解封恢复：archived -> active。严格校验属主与分轨权限，恢复全文与向量索引。"""
    reason = req.reason if req else ""
    res = unarchive_memory_entry(memory_id=memory_id, reason=reason, principal=ctx)
    if not res.get("ok"):
        error_msg = res.get("error", "unarchive failed")
        if error_msg == "memory not found":
            raise HTTPException(status_code=404, detail="memory not found")
        raise HTTPException(status_code=409, detail=error_msg)
    return res
