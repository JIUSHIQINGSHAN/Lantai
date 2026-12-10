"""mem: 会话指令 service（借鉴 TencentDB Agent Memory MemoryProxy mem-command）。

腾讯在代理层拦截 `mem:sync / mem:create-skill / mem:help`，让用户显式驱动记忆
维护；兰台以 MCP 命令式工具落地同构语义（mem_help / mem_sync / mem_create_skill）：

- mem_help：命令帮助（纯函数，零副作用）
- mem_sync：刷新注入资产 = scene 增量聚类补跑 + 今日 digest 快照重算
  （子步骤异常不阻断，宁 miss 不脏写）
- mem_create_skill：把会话主题显式沉淀为 Skill 资产（procedural 永不衰减、
  structure.steps 可被 shell_hook 以 ## Skill 块注入、进向量+FTS 可召回）

命令式 UX 价值：Agent 需要时主动触发维护动作，不依赖自动流程的时机。
"""

import hashlib
import time

from sqlalchemy import event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import SessionTransaction
from sqlmodel import Session, select

from lantai.core.ids import new_id
from lantai.core.logger import logger
from lantai.core.settings import settings
from lantai.core.time import utcnow
from lantai.llm.client import embed  # 外部依赖：允许 mock
from lantai.models.enums import MemoryTier
from lantai.models.tables import MemoryItem
from lantai.retrieval.hybrid import has_memory_item, index_memory_item
from lantai.security.injection_guard import assert_no_prompt_injection
from lantai.storage import db
from lantai.storage.fts import sync_fts

MEM_HELP_TEXT = """**支持的 mem: 命令（MCP 工具）：**

| 命令 | 说明 |
|------|------|
| `mem_help` | 显示本帮助 |
| `mem_sync` | 刷新注入资产：场景增量聚类补跑 + 今日 digest 重算 |
| `mem_create_skill` | 沉淀 Skill 资产：名称 + 描述 + 步骤（procedural 永不衰减） |

**示例（MCP tools/call）：**
- `mem_help`（无参数）
- `mem_sync`（无参数）
- `mem_create_skill` name="数据库迁移" description="迁移步骤与踩坑" steps=["备份库", "执行迁移", "验证"]"""


def mem_help() -> dict:
    """命令帮助（纯函数）：返回支持的命令表与示例。"""
    return {"ok": True, "command": "mem:help", "text": MEM_HELP_TEXT}


def mem_sync(principal=None) -> dict:
    """刷新会话注入资产（借鉴腾讯 mem:sync）。

    scene 增量聚类补跑（SCENE_LAYER_ENABLED 时）+ 今日 digest 快照重算；
    子步骤异常只记日志不阻断（宁 miss 不脏写）。
    返回 {"ok", "scene", "digest", "wiki", "took_ms"}。

    归属（票 `.scratch/mcp-identity-gaps/01b`）：digest 重算不带身份时是
    全库统计，MCP 的 `mem_sync` 于是让 A 刷一次就看到 B 当日写了多少
    记忆。`run_digest_once` 已有 `principal` 形参，这里透传。
    scene 补跑（`assign_unassigned`）**不传**——那是分类动作不是读，
    聚类本身按 namespace 分（跨用户聚类见票 02）。
    `principal=None`（scheduler / CLI）与改动前逐字一致。
    """
    started = time.monotonic()
    scene_res: dict = {}
    if settings.SCENE_LAYER_ENABLED:
        try:
            from lantai.services.scene_service import assign_unassigned

            scene_res = assign_unassigned()
        except Exception as exc:
            logger.warning("mem_sync scene 增量聚类失败（继续）: %s", exc)
            scene_res = {"ok": False, "error": str(exc)}
    else:
        scene_res = {
            "ok": True,
            "scanned": 0,
            "assigned": 0,
            "missed": 0,
            "skipped": "SCENE_LAYER_ENABLED=false",
        }
    try:
        from lantai.workers.digest_worker import run_digest_once

        digest_res = run_digest_once(principal=principal)
    except Exception as exc:
        logger.warning("mem_sync digest 重算失败（继续）: %s", exc)
        digest_res = {"ok": False, "error": str(exc)}
    wiki_res: dict = {}
    if settings.WIKI_ENABLED:
        try:
            from lantai.services.wiki_service import run_wiki_update_once

            wiki_res = run_wiki_update_once()
        except Exception as exc:
            logger.warning("mem_sync wiki 刷新失败（继续）: %s", exc)
            wiki_res = {"ok": False, "error": str(exc)}
    else:
        wiki_res = {"ok": True, "skipped": "WIKI_ENABLED=false"}
    return {
        "ok": True,
        "command": "mem:sync",
        "scene": scene_res,
        "digest": digest_res,
        "wiki": wiki_res,
        "took_ms": int((time.monotonic() - started) * 1000),
    }


def create_skill(
    name: str,
    description: str = "",
    steps: list[str] | None = None,
    tags: list[str] | None = None,
    principal=None,
    shared_scope: str = "private",
    session: Session | None = None,
) -> dict:
    """显式沉淀 Skill 资产（借鉴腾讯 mem:create-skill）。

    结构化直落（零 LLM）：memory_type="skill" + structure{name,description,steps}
    + decay_class="procedural"（永不衰减），进向量库 + FTS5，可被 shell_hook 以
    ## Skill 块注入。幂等：内容 sha256 作 key，重复沉淀返回既有记忆。
    校验失败（name/steps 非法）不落库（宁 miss 不脏写）。

    归属（票 `.scratch/mcp-identity-gaps/01b`）：此前落的 `MemoryItem`
    四元组一个都不填，`user_id` 恒 NULL——按 viewer 收窄的读侧（`fts.py`
    的 `AND m.user_id = ?`）把这类技能**全部滤掉**，等于沉淀了却检索不到。
    去重查询同步按归属收窄（票 readside-gaps/20 同款：A 提交与 B 的
    技能 sha256 相同的内容，返回的是 B 的 memory_id）。`principal=None`
    留 NULL，与改动前逐字一致。

    传入 session 时参与调用方事务，不自行提交；向量索引在外层提交成功后同步。
    """
    name = (name or "").strip()
    steps = [str(x).strip() for x in (steps or []) if str(x).strip()]
    if not name:
        return {"ok": False, "error": "name must be a non-empty string"}
    if not steps:
        return {"ok": False, "error": "steps must be a non-empty list"}
    description = (description or "").strip()
    content = f"{name}\n{description}\n" + "\n".join(
        f"{i + 1}. {step}" for i, step in enumerate(steps)
    )
    # 獬豸（v0.68 票 14）：create-skill 是 MCP 直调 + 自动资产化（crystal 两路）
    # 的单点汇流，name/description/steps 拼出的正文直落 skill MemoryItem 并
    # 全量索引——闸放单点（组合文本与落库正文逐字一致，无第四匹配面）。断言式：
    # ValueError 冒泡 → MCP -32602；自动调用方（crystal_service/crystal_promoter）
    # 在调用侧捕获转 skip+留痕，不让自动链路被异常打断。
    assert_no_prompt_injection(content)
    h = hashlib.sha256(content.encode("utf-8")).hexdigest()
    # 归属三元组（票 01b）。**不用 `scratchpad_service._owner_of`**——那个
    # 对 `principal=None` 返回 `(None, "default", None)`，会把本函数「None
    # 留 NULL」的既有行为改成落 "default"。这里要的是字面透传：有身份才落。
    if principal is None:
        tenant_id = user_id = agent_id = federation_id = None
    else:
        tenant_id = getattr(principal, "tenant_id", None)
        user_id = getattr(principal, "user_id", None)
        agent_id = getattr(principal, "agent_id", None)
        federation_id = getattr(principal, "federation_id", None)
    if shared_scope == "swarm_shared" and not federation_id:
        raise ValueError("shared skill requires a trusted federation_id")
    dedup_scope = [MemoryItem.user_id == user_id] if user_id else []
    dedup_scope.extend(
        [
            MemoryItem.tenant_id == tenant_id if tenant_id else MemoryItem.tenant_id.is_(None),
            MemoryItem.agent_id == agent_id if agent_id else MemoryItem.agent_id.is_(None),
            MemoryItem.federation_id == federation_id
            if federation_id
            else MemoryItem.federation_id.is_(None),
            MemoryItem.shared_scope == shared_scope,
        ]
    )
    if session is not None:
        return _create_skill_in_session(
            session,
            name,
            description,
            steps,
            tags,
            principal,
            shared_scope,
            content,
            h,
            tenant_id,
            user_id,
            agent_id,
            federation_id,
            dedup_scope,
        )
    with db.get_session() as owned_session:
        owned_session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        result = _create_skill_in_session(
            owned_session,
            name,
            description,
            steps,
            tags,
            principal,
            shared_scope,
            content,
            h,
            tenant_id,
            user_id,
            agent_id,
            federation_id,
            dedup_scope,
        )
        owned_session.commit()
        return result


def _create_skill_in_session(
    session,
    name,
    description,
    steps,
    tags,
    principal,
    shared_scope,
    content,
    digest,
    tenant_id,
    user_id,
    agent_id,
    federation_id,
    dedup_scope,
) -> dict:
    existing = session.exec(
        select(MemoryItem).where(
            MemoryItem.memory_type == "skill",
            MemoryItem.key == digest,
            MemoryItem.status == "active",
            *dedup_scope,
        )
    ).first()
    if existing:
        result = {"ok": True, "memory_id": existing.id, "dedup": True}
        _queue_skill_vector(session, existing, result, only_if_missing=True)
        return result
    memory = MemoryItem(
        id=new_id("mem"),
        memory_type="skill",
        key=digest,
        content=content,
        structure={"name": name, "description": description, "steps": steps},
        tags=tags or [],
        lane="general",
        tier=MemoryTier.LONG_TERM,
        confidence=1.0,
        importance=0.5,
        decay_class="procedural",  # 技能资产常青，永不衰减
        tenant_id=tenant_id,
        user_id=user_id,
        federation_id=federation_id,
        agent_id=agent_id,
        shared_scope=shared_scope or "private",
        valid_from=utcnow(),  # 主张自落库起生效（票 08：模型层默认 None，写入点显式声明）
    )
    # SQLite's legacy driver does not BEGIN for a SAVEPOINT. Start the outer
    # transaction explicitly so releasing the savepoint cannot commit a caller's work.
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        with session.begin_nested():
            session.add(memory)
            session.flush()
            sync_fts(session, memory.id, memory.content)
    except IntegrityError:
        existing = session.exec(
            select(MemoryItem).where(
                MemoryItem.memory_type == "skill",
                MemoryItem.key == digest,
                MemoryItem.status == "active",
                *dedup_scope,
            )
        ).first()
        if existing is None:
            raise
        result = {"ok": True, "memory_id": existing.id, "dedup": True}
        _queue_skill_vector(session, existing, result, only_if_missing=True)
        return result
    result = {"ok": True, "memory_id": memory.id, "dedup": False}
    _queue_skill_vector(session, memory, result)
    return result


def _queue_skill_vector(
    session: Session, memory: MemoryItem, result: dict, *, only_if_missing: bool = False
) -> None:
    """Defer nontransactional indexing until the owning SQLite commit succeeds."""
    result["vector_synced"] = None
    jobs = session.info.setdefault("skill_vector_jobs", {})
    transaction = session.get_nested_transaction() or session.get_transaction()
    jobs.setdefault(memory.id, []).append((memory, result, only_if_missing, transaction))
    if not session.info.get("skill_vector_listeners"):
        event.listen(session, "after_commit", _index_committed_skills)
        event.listen(session, "after_transaction_end", _discard_uncommitted_skills)
        event.listen(session, "after_soft_rollback", _discard_rolled_back_skill_vectors)
        session.info["skill_vector_listeners"] = True


def _discard_uncommitted_skills(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop("skill_vector_jobs", None)


def _discard_rolled_back_skill_vectors(
    session: Session, previous_transaction: SessionTransaction
) -> None:
    jobs = session.info.get("skill_vector_jobs", {})
    for identifier, entries in list(jobs.items()):
        survivors = []
        for entry in entries:
            transaction = entry[3]
            while transaction is not None and transaction is not previous_transaction:
                transaction = transaction.parent
            if transaction is None:
                survivors.append(entry)
        if survivors:
            jobs[identifier] = survivors
        else:
            jobs.pop(identifier)


def _index_committed_skills(session: Session) -> None:
    if session.in_nested_transaction():
        return
    jobs = session.info.pop("skill_vector_jobs", {})
    for entries in jobs.values():
        memory = entries[-1][0]
        only_if_missing = all(entry[2] for entry in entries)
        try:
            if inspect(memory).deleted or memory.status != "active":
                for _, result, _, _ in entries:
                    result["vector_synced"] = False
                    result["warnings"] = [
                        "skill was disabled before commit; vector indexing skipped"
                    ]
                continue
            if not only_if_missing or not has_memory_item(memory.id):
                index_memory_item(
                    memory.id,
                    embed([memory.content])[0],
                    {
                        "key": memory.key,
                        "memory_type": memory.memory_type,
                        "lane": memory.lane or "general",
                        "domain": memory.domain or "user",
                        "shared_scope": memory.shared_scope or "private",
                        "tenant_id": memory.tenant_id or "",
                        "federation_id": memory.federation_id or "",
                        "user_id": memory.user_id or "",
                        "session_id": memory.session_id or "",
                        "agent_id": memory.agent_id or "",
                    },
                )
            for _, result, _, _ in entries:
                result["vector_synced"] = True
        except Exception:
            logger.exception("skill vector sync failed after commit; retry repairs the index")
            for _, result, _, _ in entries:
                result["vector_synced"] = False
                result["warnings"] = [
                    "vector sync failed; skill remains searchable via FTS; retry to repair"
                ]
