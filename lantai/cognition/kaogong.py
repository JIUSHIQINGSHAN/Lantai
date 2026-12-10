"""考功（Kaogong · 唐代吏部「考功司」，掌官吏功过品级考评）：长程价值演化与多维功过评定引擎 (ADR-0078)。

职责：
1. 建立结构化考功契约 KaogongResult（分值、因子分解、原层级/新层级、重要度演化、裁决理由等）；
2. 针对系统存量记忆开展多因子价值考评（采纳率、使用密度、时效衰减影响、冲突隐患综合评定）；
3. 执行生命周期状态机升降级流转（promote_longterm / demote_deprecate / keep_neutral）；
4. 全面集成樊篱防注入安全围栏（wrap_as_data）；
5. 落实行级租户与属主安全隔离（宁漏不越权、宁 miss 不脏写）。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, func
from sqlmodel import Session, select

from lantai.core.acl import SYSTEM_VIEWER, is_system_viewer, viewer_of
from lantai.core.auth import Principal
from lantai.core.logger import logger
from lantai.core.time import iso_utc, utcnow
from lantai.llm.fence import wrap_as_data
from lantai.models.tables import MemoryItem, MemoryUsageFeedback
from lantai.storage import db
from lantai.storage.cas import atomic_update

# 全局最新考功报告快照缓存
_LATEST_KAOGONG_REPORT: dict[str, Any] = {
    "evaluated": 0,
    "promoted_longterm": 0,
    "demoted": 0,
    "kept": 0,
    "details": [],
    "answer_use": [],
    "evaluated_at": None,
}


@dataclass
class KaogongResult:
    """考功价值评定结果契约。"""

    memory_id: str
    action: str  # promote_longterm | demote_deprecate | keep_neutral
    score: float
    use_count: int
    helpful_count: int
    helpful_ratio: float
    score_factors: dict[str, float] = field(default_factory=dict)
    old_tier: str = "working"
    new_tier: str = "working"
    old_importance: float = 0.5
    new_importance: float = 0.5
    reason: str = ""
    fenced_content: str = ""

    def to_dict(self, *, fenced: bool = True) -> dict[str, Any]:
        return {
            "id": self.memory_id,
            "memory_id": self.memory_id,
            "action": self.action,
            "score": round(self.score, 4),
            "use_count": self.use_count,
            "helpful_count": self.helpful_count,
            "helpful_ratio": round(self.helpful_ratio, 4),
            "score_factors": {k: round(v, 4) for k, v in self.score_factors.items()},
            "old_tier": self.old_tier,
            "new_tier": self.new_tier,
            "old_importance": round(self.old_importance, 4),
            "new_importance": round(self.new_importance, 4),
            "reason": self.reason,
            "fenced_content": self.fenced_content if fenced else "",
        }


class KaogongEngine:
    """考功（Kaogong）长程价值演化与多维功过评定引擎。"""

    def __init__(self, session: Session | None = None, principal: Principal | None = None):
        self.session = session
        self.principal = principal

    def _check_access(
        self,
        *,
        owner_id: str | None,
        tenant_id: str | None,
    ) -> bool:
        """行级安全隔离校验（宁漏不越权）。"""
        if getattr(self.principal, "is_admin", False) or is_system_viewer(self.principal):
            return True

        viewer = viewer_of(self.principal)
        if viewer == SYSTEM_VIEWER:
            return True

        current_tenant = getattr(self.principal, "tenant_id", None)
        if tenant_id and current_tenant and tenant_id != current_tenant:
            return False

        return owner_id is None or owner_id == viewer

    def _owned_scope(self):
        """MemoryItem 租户行级安全过滤条件。"""
        if getattr(self.principal, "is_admin", False) or is_system_viewer(self.principal):
            return None
        viewer = viewer_of(self.principal)
        if viewer == SYSTEM_VIEWER:
            return None
        cond = (MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None))
        tenant = getattr(self.principal, "tenant_id", None)
        if tenant:
            cond = cond & ((MemoryItem.tenant_id == tenant) | (MemoryItem.tenant_id.is_(None)))
        return cond

    @staticmethod
    def evaluate_item(memory: MemoryItem) -> KaogongResult:
        """多因子价值综合评定纯函数（不触发写副作用，宁 miss 不脏写）。"""
        mem_id = memory.id or ""
        use_count = memory.use_count or 0
        helpful_count = memory.helpful_count or 0
        old_tier = memory.tier or "working"
        old_importance = memory.importance if memory.importance is not None else 0.5
        content_text = memory.content or ""

        # 1. 样本不足：use_count < 3（宁 miss 不脏写，保持原状）
        if use_count < 3:
            fenced = wrap_as_data(content_text, item_id=mem_id, score=old_importance)
            return KaogongResult(
                memory_id=mem_id,
                action="keep_neutral",
                score=old_importance,
                use_count=use_count,
                helpful_count=helpful_count,
                helpful_ratio=(helpful_count / use_count) if use_count > 0 else 0.0,
                score_factors={
                    "helpful_score": (helpful_count / use_count) if use_count > 0 else 0.0,
                    "density_score": min(use_count / 10.0, 1.0),
                    "decay_penalty": 0.0,
                    "composite_score": old_importance,
                },
                old_tier=old_tier,
                new_tier=old_tier,
                old_importance=old_importance,
                new_importance=old_importance,
                reason=f"样本不足（use_count={use_count} < 3），保持原状",
                fenced_content=fenced,
            )

        helpful_ratio = helpful_count / use_count
        density_score = min(use_count / 10.0, 1.0)
        # 综合考功分：85% 采纳表现 + 15% 引用活跃度（突出价值功过）
        composite_score = min(max(0.85 * helpful_ratio + 0.15 * density_score, 0.0), 1.0)
        score_factors = {
            "helpful_score": helpful_ratio,
            "density_score": density_score,
            "decay_penalty": 0.0,
            "composite_score": composite_score,
        }

        # 2. 上考：高频高采纳（ratio >= 0.8）-> 晋升长期语义层，重要度提升
        if helpful_ratio >= 0.8:
            new_importance = min(1.0, old_importance + 0.1)
            reason = f"考功上考：高频高采纳（{helpful_count}/{use_count} = {helpful_ratio:.1%}），晋升长期语义层"
            fenced = wrap_as_data(content_text, item_id=mem_id, score=new_importance)
            return KaogongResult(
                memory_id=mem_id,
                action="promote_longterm",
                score=composite_score,
                use_count=use_count,
                helpful_count=helpful_count,
                helpful_ratio=helpful_ratio,
                score_factors=score_factors,
                old_tier=old_tier,
                new_tier="longterm",
                old_importance=old_importance,
                new_importance=new_importance,
                reason=reason,
                fenced_content=fenced,
            )

        # 3. 下考：高频低效（ratio <= 0.2）-> 降权至 0.1
        if helpful_ratio <= 0.2:
            new_importance = 0.1
            reason = f"考功下考：高频低效（{helpful_count}/{use_count} = {helpful_ratio:.1%}），降权至 0.1"
            fenced = wrap_as_data(content_text, item_id=mem_id, score=new_importance)
            return KaogongResult(
                memory_id=mem_id,
                action="demote_deprecate",
                score=composite_score,
                use_count=use_count,
                helpful_count=helpful_count,
                helpful_ratio=helpful_ratio,
                score_factors=score_factors,
                old_tier=old_tier,
                new_tier=old_tier,
                old_importance=old_importance,
                new_importance=new_importance,
                reason=reason,
                fenced_content=fenced,
            )

        # 4. 中考：平稳保持
        reason = (
            f"考功中考：采纳率平稳（{helpful_count}/{use_count} = {helpful_ratio:.1%}），保持原状"
        )
        fenced = wrap_as_data(content_text, item_id=mem_id, score=old_importance)
        return KaogongResult(
            memory_id=mem_id,
            action="keep_neutral",
            score=composite_score,
            use_count=use_count,
            helpful_count=helpful_count,
            helpful_ratio=helpful_ratio,
            score_factors=score_factors,
            old_tier=old_tier,
            new_tier=old_tier,
            old_importance=old_importance,
            new_importance=old_importance,
            reason=reason,
            fenced_content=fenced,
        )

    def evaluate_memory_id(self, memory_id: str) -> KaogongResult:
        """对指定 ID 的单条记忆进行考评并落库持久化。"""
        mem_id = (memory_id or "").strip()
        if not mem_id:
            raise ValueError("memory_id 不能为空")

        if self.session is not None:
            return self._evaluate_memory_id(self.session, mem_id)
        with db.get_session() as s:
            return self._evaluate_memory_id(s, mem_id)

    def _evaluate_memory_id(self, s: Session, mem_id: str) -> KaogongResult:
        mem = s.get(MemoryItem, mem_id)
        if not mem:
            raise ValueError(f"记忆记录未找到: {mem_id}")

        if not self._check_access(owner_id=mem.user_id, tenant_id=mem.tenant_id):
            raise PermissionError(f"无权操作此记忆（行级租户/属主隔离）: {mem_id}")

        res = self.evaluate_item(mem)
        if res.action == "promote_longterm":
            mem.tier = "longterm"
            mem.decay_class = "semantic"
            mem.importance = res.new_importance
            s.add(mem)
            s.commit()
            s.refresh(mem)
        elif res.action == "demote_deprecate":
            mem.importance = res.new_importance
            s.add(mem)
            s.commit()
            s.refresh(mem)

        return res

    def run_cycle(
        self, limit: int = 100, *, before_commit: Callable[[Session], dict] | None = None
    ) -> dict[str, Any]:
        """批量对库内 active 记忆执行考功巡检与落库。

        **写副作用身份闸（票 `.scratch/v0.64-next-window-2026-11/09`，N-03
        残留）**：`principal=None` = 调用方身份未知（MCP `user_id` 不透传），
        按「宁 miss 不脏写」不落笔——空转返回 `skipped_no_principal` 标注。
        此前 `_owned_scope` 的 `user_id IS NULL` 半边会把 NULL 属主行放进
        候选（真实库 391/635 条 verbatim 全 NULL），`_check_access(
        owner_id=None)=True` 放行，高频低效 NULL 行被无身份调用降权写回
        （实测 0.5→0.1）。系统身份（SYSTEM_VIEWER/admin）与具名用户行为
        不变；调用面普查（票面）：REST×2 ctx 必有身份、MCP×1 None 可达、
        无 scheduler/worker 调用——空转不伤定时任务。
        """
        if self.principal is None:
            return {
                "evaluated": 0,
                "promoted_longterm": 0,
                "demoted": 0,
                "kept": 0,
                "details": [],
                "answer_use": [],
                "evaluated_at": iso_utc(utcnow()),
                "skipped_no_principal": True,
            }
        if self.session is not None:
            return self._run_cycle(self.session, limit, before_commit=before_commit)
        with db.get_session() as s:
            return self._run_cycle(s, limit, before_commit=before_commit)

    def _run_cycle(
        self, s: Session, limit: int, *, before_commit: Callable[[Session], dict] | None = None
    ) -> dict[str, Any]:
        global _LATEST_KAOGONG_REPORT
        q = select(MemoryItem).where(MemoryItem.status == "active").order_by(MemoryItem.id)
        scope = self._owned_scope()
        if scope is not None:
            q = q.where(scope)
        if before_commit is not None and (s.new or s.dirty or s.deleted):
            raise ValueError("批量验收需要没有未提交修改的独立会话")
        items = s.exec(q.limit(limit)).all()

        promoted_count = 0
        demoted_count = 0
        kept_count = 0
        details: list[dict[str, Any]] = []

        savepoint = s.begin_nested() if before_commit is not None else None
        acceptance = None
        try:
            for mem in items:
                if not self._check_access(owner_id=mem.user_id, tenant_id=mem.tenant_id):
                    continue
                res = self.evaluate_item(mem)
                if res.action == "promote_longterm":
                    # 票 23：判定类写路径——条件 UPDATE 写时重验扫描期
                    # importance/tier/status（判定输入），扫描到落笔之间被并发
                    # 反馈/保活改过的行跳过本次落笔（宁 miss 不脏写，红测 F6）；
                    # 快照绝对值覆写会把刚被表扬的记忆打成低分。
                    claimed = atomic_update(
                        s,
                        MemoryItem,
                        mem.id,
                        {
                            "tier": "longterm",
                            "decay_class": "semantic",
                            "importance": res.new_importance,
                        },
                        MemoryItem.importance == mem.importance,
                        MemoryItem.tier == mem.tier,
                        MemoryItem.status == "active",
                        MemoryItem.use_count == mem.use_count,
                        MemoryItem.helpful_count == mem.helpful_count,
                        MemoryItem.decay_class == mem.decay_class,
                        MemoryItem.user_id == mem.user_id,
                        MemoryItem.tenant_id == mem.tenant_id,
                    )
                    if claimed:
                        promoted_count += 1
                        details.append(res.to_dict(fenced=True))
                    else:
                        kept_count += 1
                elif res.action == "demote_deprecate":
                    claimed = atomic_update(
                        s,
                        MemoryItem,
                        mem.id,
                        {"importance": res.new_importance},
                        MemoryItem.tier == mem.tier,
                        MemoryItem.importance == mem.importance,
                        MemoryItem.status == "active",
                        MemoryItem.use_count == mem.use_count,
                        MemoryItem.helpful_count == mem.helpful_count,
                        MemoryItem.decay_class == mem.decay_class,
                        MemoryItem.user_id == mem.user_id,
                        MemoryItem.tenant_id == mem.tenant_id,
                    )
                    if claimed:
                        demoted_count += 1
                        details.append(res.to_dict(fenced=True))
                    else:
                        kept_count += 1
                else:
                    kept_count += 1

            if before_commit is not None:
                s.expire_all()
                acceptance = before_commit(s)
                if not acceptance.get("accepted"):
                    savepoint.rollback()
                    s.expire_all()
                    return {
                        "evaluated": len(items),
                        "promoted_longterm": 0,
                        "demoted": 0,
                        "kept": len(items),
                        "details": [],
                        "answer_use": [],
                        "evaluated_at": iso_utc(utcnow()),
                        "batch_acceptance": acceptance,
                    }
            s.commit()
        except BaseException:
            if savepoint is not None and savepoint.is_active:
                savepoint.rollback()
                s.expire_all()
            raise
        # Observational counts are report-only: never feed the scoring inputs above.
        answer_use = [
            {"memory_id": mid, "observed_count": count, "used_signal": used}
            for mid, count, used in s.exec(
                select(
                    MemoryUsageFeedback.memory_id,
                    func.count(MemoryUsageFeedback.id),
                    func.sum(case((MemoryUsageFeedback.used.is_(True), 1), else_=0)),
                )
                .where(
                    MemoryUsageFeedback.memory_id.in_([mem.id for mem in items]),
                    MemoryUsageFeedback.id.startswith("use_", autoescape=True),
                )
                .group_by(MemoryUsageFeedback.memory_id)
                .order_by(MemoryUsageFeedback.memory_id)
            ).all()
        ]
        report = {
            "evaluated": len(items),
            "promoted_longterm": promoted_count,
            "demoted": demoted_count,
            "kept": kept_count,
            "details": details,
            "answer_use": answer_use,
            "evaluated_at": iso_utc(utcnow()),
        }
        if acceptance is not None:
            report["batch_acceptance"] = acceptance
        _LATEST_KAOGONG_REPORT = deepcopy(report)
        logger.info(
            "考功：巡检完成（总计 %d，晋升长期 %d，降权 %d，保持 %d）",
            len(items),
            promoted_count,
            demoted_count,
            kept_count,
        )
        return report

    def get_report(self) -> dict[str, Any]:
        """获取最新考功评定审计报告。若尚无报告则执行一次。"""
        if _LATEST_KAOGONG_REPORT.get("evaluated_at") is None:
            return self.run_cycle()
        return deepcopy(_LATEST_KAOGONG_REPORT)
