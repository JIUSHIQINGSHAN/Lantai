"""API Key 鉴权依赖 + 部署绑定安全检查

双密钥并存（与 README / Docker 部署口径一致）：
- 环境变量 `API_KEY`：请求头 `X-API-Key` 恒时比较，命中即 admin Principal；
- 库内 `api_keys`：请求头 `Authorization: Bearer`，命中即该 user/lane Principal；
- DEV MODE 仅允许：回环绑定 + 未配置 API_KEY + 库内无任何 key（本机开发）。
非回环或已配置 API_KEY 时禁止 DEV MODE 回退。
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import select

from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.core.settings import settings
from lantai.models.tables import ApiKey
from lantai.storage import db as db_module

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 与历史 DEV MODE 一致的默认 lane 集合
# distill（v022 咀华泳道）对默认密钥/DEV 可写可召回；显式受限 Bearer 密钥不受影响
DEFAULT_LANES = [
    "general",
    "fact",
    "rule",
    "experience",
    "preference",
    "chat",
    "default",
    "distill",
    "hermes",
    "user",
    "project",
    "working",
]


def is_loopback_host(host: str | None = None) -> bool:
    return (host if host is not None else settings.HOST) in LOOPBACK_HOSTS


def assert_secure_binding() -> None:
    """非回环地址必须配置 API_KEY，否则拒绝启动（lifespan 调用）。"""
    if not is_loopback_host() and not settings.API_KEY:
        raise RuntimeError(
            f"Refusing to start: HOST={settings.HOST} is not loopback "
            "but API_KEY is empty. Set API_KEY or bind to 127.0.0.1."
        )


def match_env_api_key(x_api_key: str | None) -> bool:
    """X-API-Key 与环境变量 API_KEY 恒时比较；未配置 API_KEY 时恒 False。"""
    if not settings.API_KEY or not x_api_key:
        return False
    return hmac.compare_digest(x_api_key.encode("utf-8"), settings.API_KEY.encode("utf-8"))


def db_has_api_key() -> bool:
    with db_module.get_session() as s:
        return s.exec(select(ApiKey)).first() is not None


def dev_mode_allowed() -> bool:
    """DEV MODE 仅：回环 + 无环境 API_KEY + 库内无 key。"""
    if not is_loopback_host():
        return False
    if settings.API_KEY:
        return False
    try:
        return not db_has_api_key()
    except Exception:
        logger.exception("dev_mode_allowed: db check failed, deny DEV MODE")
        return False


@dataclass(frozen=True)
class Principal:
    tenant_id: str | None = None
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    role: str = "user"
    allowed_lanes: list[str] | None = None
    workspace_bound: bool = False
    federation_id: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role in ("admin", "system")


class SecurityContext(BaseModel):
    user_id: str
    allowed_lanes: list[str]


def hash_key(raw_key: str) -> str:
    """Hash an API key using SHA-256 for secure storage."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def create_api_key(
    user_id: str,
    allowed_lanes: list[str] | None = None,
    *,
    tenant_id: str | None = None,
    agent_id: str | None = None,
) -> tuple[str, ApiKey]:
    """Create a new API key and return the raw key and the DB object."""
    if tenant_id is not None or agent_id is not None:
        if not all(
            isinstance(value, str) and value and value.strip() == value
            for value in (tenant_id, user_id, agent_id)
        ):
            raise ValueError("Workspace keys require tenant_id, user_id and agent_id")
    raw_key = f"sk-{secrets.token_urlsafe(32)}"
    api_key = ApiKey(
        id=new_id("apikey"),
        key_hash=hash_key(raw_key),
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        allowed_lanes=allowed_lanes if allowed_lanes is not None else ["default"],
    )
    return raw_key, api_key


def get_current_user(request: Request) -> Principal:
    """统一鉴权：X-API-Key（环境 API_KEY）→ Bearer（库内 key）→ 受限 DEV MODE。"""
    auth_header = request.headers.get("Authorization")
    x_api_key = request.headers.get("X-API-Key")

    tenant_id = request.headers.get("X-Tenant-Id")
    claimed_user_id = request.headers.get("X-User-Id")
    agent_id = request.headers.get("X-Agent-Id")
    federation_id = request.headers.get("X-Federation-Id")
    session_id = request.headers.get("X-Session-Id")

    def make_principal(
        user_id: str,
        lanes: list[str],
        role: str = "user",
        *,
        key_tenant: str | None = None,
        key_agent: str | None = None,
    ) -> Principal:
        request.state.user_id = user_id
        from lantai.core.acl import active_bindings
        from lantai.core.acl import allowed_lanes as acl_allowed_lanes

        bound = key_tenant is not None and key_agent is not None
        if (key_tenant is None) != (key_agent is None):
            raise HTTPException(403, "Incomplete workspace key binding")
        if bound and (
            (tenant_id is not None and tenant_id != key_tenant)
            or (claimed_user_id is not None and claimed_user_id != user_id)
            or (agent_id is not None and agent_id != key_agent)
        ):
            raise HTTPException(403, "Workspace identity does not match API key")
        effective_agent = key_agent if bound else agent_id
        if role not in ("admin", "system") and effective_agent and active_bindings():
            if effective_agent not in active_bindings():
                raise HTTPException(status_code=403, detail="Agent not bound (ACL)")
            allowed = acl_allowed_lanes(effective_agent) or []
            # 绑定工作区密钥只收窄；旧未绑定密钥保留部署泳道覆盖契约。
            lanes = [lane for lane in lanes if lane in allowed] if bound else allowed

        from lantai.core.acl import resolve_federation_id

        trusted_federation_id = (
            None
            if role in ("admin", "system")
            else resolve_federation_id(
                key_tenant if bound else tenant_id,
                user_id,
                effective_agent,
                federation_id,
            )
        )
        if trusted_federation_id and not bound:
            raise HTTPException(status_code=403, detail="Agent identity is not bound to API key")
        return Principal(
            tenant_id=key_tenant if bound else tenant_id,
            user_id=user_id,
            agent_id=effective_agent,
            federation_id=trusted_federation_id,
            session_id=session_id,
            role=role,
            allowed_lanes=lanes,
            workspace_bound=bound,
        )

    # A: 环境变量 API_KEY（X-API-Key）→ admin
    if match_env_api_key(x_api_key):
        return make_principal("api_key", list(DEFAULT_LANES), role="admin")

    # B: 库内 Bearer key（有凭证则严格校验，失败即 401，不落入 DEV）
    if auth_header:
        if not auth_header.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Invalid Authorization header format")

        raw_key = auth_header[len("Bearer ") :]
        key_hash = hash_key(raw_key)

        with db_module.get_session() as s:
            api_key = s.exec(select(ApiKey).where(ApiKey.key_hash == key_hash)).first()
            if not api_key or not api_key.is_active:
                raise HTTPException(status_code=401, detail="Invalid API Key")

            return make_principal(
                api_key.user_id,
                api_key.allowed_lanes,
                key_tenant=api_key.tenant_id,
                key_agent=api_key.agent_id,
            )

    # C: 受限 DEV MODE（仅回环 + 无 API_KEY + 空库）
    if dev_mode_allowed():
        logger.warning("No API Keys found. Entering DEV MODE with fallback context.")
        return make_principal("default", list(DEFAULT_LANES))

    if settings.API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Missing credentials: provide X-API-Key or Authorization Bearer",
        )
    raise HTTPException(status_code=401, detail="Missing Authorization header")


def require_admin(principal: Principal = Depends(get_current_user)) -> Principal:
    """Admin 面守卫（票 19 自 `routes_admin.py` 收敛单一真源——三个路由模块
    与 admin 面共用，防「每个模块各自手写守卫」的改一处漏一家族病）。

    严格 `role == "admin"`，与 `Principal.is_admin`（含 `"system"`，service
    层口径）是**两个并存的语义**：admin 面从严，system 角色不放行。
    已知契约（`docs/compose/spec/p0-auth-entry.md:68` Out-of-Scope P1 登记）：
    admin 仅 env key（`ApiKey` 表无 role 列，库内 Bearer 与 DEV MODE 恒
    user）→ 非 env-key 部署形态对 admin 面一律 403；角色真正可赋值是登记
    在案的延后项，不在各守卫挂载点的裁量范围。
    """
    if principal.role != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return principal
