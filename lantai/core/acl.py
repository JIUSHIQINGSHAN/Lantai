"""lane and domain ACL (TencentDB Memory Hub Fixed Binding + ACL)."""

from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import SQLModel

from lantai.core.settings import settings


@dataclass(frozen=True)
class Principal:
    """The identity and authorization context of the current requester."""

    tenant_id: str | None = None
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    role: str = "user"  # "admin", "system", "user"
    allowed_lanes: list[str] | None = None
    workspace_bound: bool = False
    federation_id: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role in ("admin", "system")


# Global fallback for unauthenticated requests / legacy codebase
SYSTEM_PRINCIPAL = Principal(role="system")

# 票 54：session_id 字符集立法。session_id 会写入围栏元数据属性
# （diben anchor-{sid} / zhaji zhaji-{sid} 的 item_id）与底本/札记归属键：
# fence.escape_attr 是结构主闸（属性位转义），此为写入口纵深第二层——
# 非法字符（引号/尖括号/空白）在入口即拒，不静默截断（宁 miss 不脏写）。
# MCP 面校验失败 ValueError → -32602；REST 面 pydantic pattern → 422。
SESSION_ID_PATTERN = r"^[A-Za-z0-9_\-.]{3,128}$"


def validate_optional_namespace(value: object) -> str | None:
    """Validate an optional exact namespace without normalizing its value."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("namespace must be a non-empty string or None")
    return value


def active_bindings() -> dict:
    return dict(settings.AGENT_LANE_BINDINGS or {})


def _federation_binding_key(
    tenant_id: str | None, user_id: str | None, agent_id: str | None
) -> str:
    return "|".join((tenant_id or "", user_id or "", agent_id or ""))


def resolve_federation_id(
    tenant_id: str | None,
    user_id: str | None,
    agent_id: str | None,
    requested_federation_id: str | None,
) -> str | None:
    """Resolve federation membership from deployment bindings, never self-assertion.

    A federation id is usable only when the deployment has a matching binding for
    the tenant/user/agent identity (or the explicit agent-id compatibility key).
    A caller-supplied id without a trusted binding is rejected fail-closed.
    """
    requested = (requested_federation_id or "").strip() or None
    bindings = dict(getattr(settings, "AGENT_FEDERATION_BINDINGS", {}) or {})
    if not bindings:
        if requested:
            raise HTTPException(status_code=403, detail="Agent federation is not bound")
        return None
    expected = bindings.get(_federation_binding_key(tenant_id, user_id, agent_id))
    if expected is None and agent_id:
        expected = bindings.get(agent_id)
    if expected is None:
        if requested:
            raise HTTPException(status_code=403, detail="Agent federation is not bound")
        return None
    expected = str(expected).strip()
    if requested and requested != expected:
        raise HTTPException(status_code=403, detail="Agent federation mismatch")
    return expected


def federation_visible(principal: Principal | None, federation_id: str | None) -> bool:
    """Whether a row's federation is visible to the current principal."""
    if bool(getattr(principal, "is_admin", False)) or is_system_viewer(principal):
        return True
    current = getattr(principal, "federation_id", None)
    return federation_id is None or federation_id == current


def federation_scope_clause(
    model: type[SQLModel], principal: Principal | None
) -> ColumnElement[bool] | None:
    """Return a fail-closed SQL predicate; NULL rows are legacy-compatible."""
    if bool(getattr(principal, "is_admin", False)) or is_system_viewer(principal):
        return None
    federation_id = getattr(principal, "federation_id", None)
    if federation_id:
        return (model.federation_id == federation_id) | model.federation_id.is_(None)
    return model.federation_id.is_(None)


def allowed_lanes(agent_id: str) -> list[str] | None:
    bindings = active_bindings()
    if not bindings:
        return None
    return bindings.get(agent_id) or []


def lane_allowed(agent_id: str, lane: str) -> bool:
    lanes = allowed_lanes(agent_id)
    if lanes is None:
        return True
    return lane in lanes


def filter_results_by_lanes(results: list, lanes: list[str] | None) -> list:
    if lanes is None:
        return results
    allowed = set(lanes)

    def _lane(r) -> str:
        if isinstance(r, dict) and isinstance(r.get("memory"), dict):
            return r["memory"].get("lane") or settings.RAW_MEMORY_DEFAULT_LANE
        return settings.RAW_MEMORY_DEFAULT_LANE

    return [r for r in results if _lane(r) in allowed]


def viewer_of(principal) -> str:
    """读侧收敛到的 user_id（票 `.scratch/readside-gaps/15`）。

    口径同 `memory_service.get_core_memory` / `work_item_service._viewer_of`：
    `principal=None`（内部调用 / MCP / 脚本）与未记录归属都收敛到
    `"default"`——与 `auth.py` DEV MODE 回落的 user_id 同值，
    不新造「默认属主」概念。

    这是本仓第三次写同一段收敛逻辑，故收到 `core/acl.py` 做单一真源。
    """
    return (
        (getattr(principal, "user_id", None) or "default") if principal is not None else "default"
    )


def read_lanes(principal) -> list[str] | None:
    """The principal's effective lane binding for read-side checks."""
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return None
    lanes = getattr(principal, "allowed_lanes", None)
    agent_id = getattr(principal, "agent_id", None)
    bindings = active_bindings()
    if agent_id and bindings:
        lanes = bindings.get(agent_id) or []
    return lanes


def memory_is_visible(
    principal,
    *,
    user_id: str | None,
    tenant_id: str | None = None,
    lane: str | None = None,
    allowed_lanes: list[str] | None = None,
) -> bool:
    """Read scope for a memory row, preserving legacy NULL attribution."""
    row_lane = lane or settings.RAW_MEMORY_DEFAULT_LANE
    if allowed_lanes is not None and row_lane not in allowed_lanes:
        return False
    if principal is None or bool(getattr(principal, "is_admin", False)):
        return True
    if (user_id or None) not in (None, viewer_of(principal)):
        return False
    principal_tenant = getattr(principal, "tenant_id", None)
    if tenant_id and principal_tenant and tenant_id != principal_tenant:
        return False
    lanes = read_lanes(principal)
    return lanes is None or row_lane in lanes


# 显式系统身份（票 `.scratch/mcp-identity-gaps/06`）：worker / scheduler
# 要"全表"时**显式传这个 user_id**，不再靠 `principal=None` 蒙混过关。
#
# 为什么需要它：`principal=None` 在 MCP 入口面的语义是「宿主没透传身份」，
# 在 worker 里却被当成"内部调用，不过滤"——同一个 None 两种解释，
# 于是无身份的 MCP 调用继承了 worker 的全表权限（票 04/05/06 连续三票
# 同一根因）。分开之后：
#   - worker/scheduler：`Principal(user_id=SYSTEM_VIEWER)` → 全表（刻意）
#   - MCP 无身份：`None` → 收敛到 `"default"`（只看到默认属主 + NULL 老行）
SYSTEM_VIEWER = "__system__"


def is_system_viewer(principal) -> bool:
    """是否为显式系统身份（worker/scheduler 全量批处理专用）。"""
    return viewer_of(principal) == SYSTEM_VIEWER


def vector_owner_filter(principal, extra: dict | None = None) -> dict | None:
    """Chroma `where` 的归属过滤（票 `.scratch/readside-gaps/15`）。

    `admin` / `principal=None` / **显式系统身份 `SYSTEM_VIEWER`** → `None`
    （不过滤）。否则 `user_id == viewer OR user_id == ""`——**空串是 NULL
    属主在向量库里的落点**（写入侧 `getattr(mem, "user_id", "") or ""`，
    见 `memory_service.index_memory_item` 的 8 键 metadata 契约）。

    **SYSTEM_VIEWER 分支是补的一致性洞**（票
    `.scratch/mcp-identity-gaps/11`）：SQL 侧六个 service
    （reflector / crystal / kaogong / persona / reflect_worker /
    worker_operation）早就把 `viewer == SYSTEM_VIEWER` 当"全表"放行，
    向量侧却漏了。后果不是"多看到东西"而是**worker 全量批处理被误滤**：
    显式系统身份的向量召回会变成
    `{"$or":[{user_id:"__system__"},{user_id:""}]}`——真实库没有
    `"__system__"` 属主的向量，于是只剩空串那半（恰是 NULL 属主那批），
    **有归属的语料全丢**。评测（eval 三处）与 genglou 集成测试正是
    被这一条挡住的：它们的向量 metadata 是手搓的、没有 `user_id` 键，
    `$or` 半边都匹配不上。

    **NULL 属主不等于「属于所有人」，但必须可见**：真实库 353 条向量里
    332 条是空串、636 行 memoryitem 是 `user_id IS NULL`。判「不可见」
    会让单人部署下的检索整体空转。所以是 `OR ""` 而不是 `== viewer`。

    **Chroma 的 `where` 只接受一个顶层算符**（`$and` / `$or` / 单键），
    多键并列直接 `ValueError: Expected where to have exactly one operator`。
    所以多个条件一律塞进 `$and`，不能像 SQL 那样并列写。

    `extra`：lane / domain 等附加条件，同样进 `$and`（调用方传单键 dict）。
    """
    if principal is not None and bool(getattr(principal, "is_admin", False)):
        base: dict | None = None
    elif principal is None or viewer_of(principal) == SYSTEM_VIEWER:
        # `principal=None`：worker/CLI 内部调用，全表（15 号票既有契约）。
        # `SYSTEM_VIEWER`：显式系统身份，全表（06 号票立项理由）。
        # 两者都不过滤，但**语义来源不同**——None 是"没声明身份"，
        # SYSTEM_VIEWER 是"声明了要全表"，故分开写不合并。
        base = None
    else:
        viewer = viewer_of(principal)
        base = {"$or": [{"user_id": viewer}, {"user_id": ""}]}
    if base is None:
        return extra

    conds = [base]
    federation_id = getattr(principal, "federation_id", None)
    if federation_id:
        # New vector rows carry the trusted federation; empty metadata is the
        # legacy shape and remains eligible for the SQL/FTS compatibility path.
        conds.append(
            {
                "$or": [
                    {"federation_id": federation_id},
                    {"federation_id": ""},
                ]
            }
        )
    if extra:
        conds.extend([{k: v} for k, v in extra.items()])
    return conds[0] if len(conds) == 1 else {"$and": conds}


def ensure_can_delete(
    principal,
    *,
    resource_user_id: str | None,
    resource_tenant_id: str | None = None,
    lane: str | None = None,
) -> None:
    """删除等破坏性操作的资源归属校验（P0 票04）。

    admin/system 全权。非 admin 要求：
    - lane 在主体 allowed_lanes 内（agent 绑定生效时以绑定 lanes 为准）
    - 租户匹配（资源与主体都非空时）
    - 用户匹配：资源标了 user_id 且与主体不同 → 403；资源无归属
      （user_id 为空，多为 v022 之前的历史行）→ 不视为越权，只受 lane 约束
    越权一律 403；资源不存在仍由路由按 404 语义处理（REST 常规，
    本 helper 只约束「存在但他人资源」的情形）。
    """
    if getattr(principal, "is_admin", False):
        return
    agent_id = getattr(principal, "agent_id", None)
    lanes = getattr(principal, "allowed_lanes", None)
    if agent_id and active_bindings():
        lanes = allowed_lanes(agent_id) or []
    if lane is not None and lanes is not None and lane not in lanes:
        raise HTTPException(status_code=403, detail="lane not allowed for this principal")
    p_tenant = getattr(principal, "tenant_id", None)
    if resource_tenant_id and p_tenant and resource_tenant_id != p_tenant:
        raise HTTPException(status_code=403, detail="resource belongs to another tenant")
    p_user = getattr(principal, "user_id", None)
    if resource_user_id and p_user and resource_user_id != p_user:
        raise HTTPException(status_code=403, detail="resource belongs to another user")


def verify_agent(
    x_agent_id: str | None = Header(None, alias="X-Agent-Id"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
    x_user_id: str | None = Header(None, alias="X-User-Id"),
    x_federation_id: str | None = Header(None, alias="X-Federation-Id"),
    x_session_id: str | None = Header(None, alias="X-Session-Id"),
) -> Principal:
    federation_id = resolve_federation_id(x_tenant_id, x_user_id, x_agent_id, x_federation_id)
    if not active_bindings():
        return Principal(
            tenant_id=x_tenant_id,
            user_id=x_user_id,
            agent_id=x_agent_id,
            federation_id=federation_id,
            session_id=x_session_id,
            allowed_lanes=None,
        )
    if not x_agent_id or x_agent_id not in active_bindings():
        raise HTTPException(status_code=403, detail="Agent not bound (ACL)")

    return Principal(
        tenant_id=x_tenant_id,
        user_id=x_user_id,
        agent_id=x_agent_id,
        federation_id=federation_id,
        session_id=x_session_id,
        allowed_lanes=allowed_lanes(x_agent_id),
    )
