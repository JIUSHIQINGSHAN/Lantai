"""对话写通道路由（Ticket 01）——薄路由，业务全在 dialogue.ingest_dialogue。

POST /dialogue   对话文本写入（fastpath 直通 / 提取建候选 / 闲聊沙汰为 rejected）
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from lantai.core.attribution import Attribution, attribution_dict
from lantai.core.auth import Principal, get_current_user
from lantai.ingestion.dialogue import DialogueDisabledError, ingest_dialogue

router = APIRouter(tags=["dialogue"])


def _require_bearer_identity(request: Request, ctx: Principal) -> Principal:
    """Reject DEV/API-key fallbacks before exposing the authenticated identity."""
    authorization = request.headers.get("Authorization")
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid Authorization header format")
    if request.headers.get("X-API-Key") is not None or ctx.role != "user":
        raise HTTPException(status_code=401, detail="Bearer credentials required")
    return ctx


@router.get("/dialogue/identity")
def dialogue_identity_route(
    request: Request, ctx: Principal = Depends(get_current_user)
) -> dict[str, str | None]:
    """Return only the verified Bearer principal used for a scoped write precheck."""
    principal = _require_bearer_identity(request, ctx)
    return {"user_id": principal.user_id, "tenant_id": principal.tenant_id}


class DialogueIngestReq(BaseModel):
    text: str = Field(min_length=1, max_length=50000)
    user_id: str = "default"
    source: str = "dialogue"
    # 来源链显式透传（v022 票据 01）：出身由写入方声明，不靠隐式通道
    session_id: str = Field(default="", max_length=128)
    turn: int | None = Field(default=None, ge=0)
    # 勘合幂等键（票据 .scratch/kanhe-idempotency/01）：可选。同键同文在回执
    # TTL 内重放原 task_id，同键不同文 422；不传用内容指纹自动键（只护租约窗）
    idempotency_key: str = Field(default="", max_length=200)
    attribution: Attribution | None = None


@router.post("/dialogue")
def dialogue_route(req: DialogueIngestReq, ctx: Principal = Depends(get_current_user)):
    req.user_id = ctx.user_id or req.user_id
    try:
        return ingest_dialogue(
            req.text,
            user_id=req.user_id,
            source=req.source,
            session_id=req.session_id,
            turn=req.turn,
            attribution=attribution_dict(req.attribution),
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            federation_id=ctx.federation_id,
        )
    except DialogueDisabledError as e:
        # 票 43：通道被 DIALOGUE_ENABLED=false 关闭是服务端配置拒绝（409），
        # 非调用方输入问题——不得落 ValueError→422 的滥用口径
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/dialogue/async")
def dialogue_async_route(req: DialogueIngestReq, ctx: Principal = Depends(get_current_user)):
    req.user_id = ctx.user_id or req.user_id
    """潜移（ADR-0033）：异步提交对话进行提纯摄取，立即返回 task_id。"""
    try:
        from lantai.services.async_ingest_service import submit_async_dialogue

        return submit_async_dialogue(
            req.text,
            user_id=req.user_id,
            source=req.source,
            session_id=req.session_id,
            turn=req.turn,
            attribution=attribution_dict(req.attribution),
            idempotency_key=req.idempotency_key,
            tenant_id=ctx.tenant_id or "",
            agent_id=ctx.agent_id,
            federation_id=ctx.federation_id,
        )
    except DialogueDisabledError as e:
        # 票 43：同 /dialogue 主路——配置拒绝译 409，不入 422 滥用口径
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/dialogue/tasks/{task_id}")
def dialogue_task_status_route(task_id: str, ctx: Principal = Depends(get_current_user)):
    """潜移（ADR-0033）：查询异步对话摄取任务的状态与结果。"""
    from lantai.services.async_ingest_service import get_task_status

    # 归属（票 .scratch/mcp-identity-gaps/01b）：service 层补了 principal
    # 形参（MCP dialogue_task_status 收窄），HTTP 侧同源受益——A 不能
    # 拿 B 的 task_id 读到 B 的提取结果
    res = get_task_status(task_id, principal=ctx)
    if res.get("status") == "not_found":
        raise HTTPException(404, "任务未找到")
    return res


class SessionDistillReq(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    store: bool = False  # true = 提炼并经完整闸门管线落库；false = 只提炼不落库


@router.post("/session/distill")
def session_distill_route(req: SessionDistillReq, ctx: Principal = Depends(get_current_user)):
    """咀华（v022 票据 04，上游 session distill）：会话精华萃取。

    只提炼不落库可安全重跑（排查「这次怎么没精华」不用把已结束的会话
    再结束一遍）；store=true 时经 add_memory 走完整闸门管线进向量库，
    且要求调用者泳道集含 distill（写入路由同款检查，整改票 03）。"""
    if req.store and "distill" not in set(ctx.allowed_lanes or []):
        raise HTTPException(403, "distill 泳道未授权：当前密钥不能落库精华")
    try:
        from lantai.services.distill_service import distill_session

        return distill_session(req.session_id, store=req.store, principal=ctx)
    except ValueError as e:
        raise HTTPException(422, str(e))
