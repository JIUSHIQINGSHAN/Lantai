from dataclasses import dataclass
from typing import Any

from lantai.core.time import ensure_aware
from lantai.models.tables import CognitiveRole, MemoryItem


@dataclass
class CognitivePolicy:
    role: CognitiveRole
    decay_class: str
    base_boost: float
    priority: int  # Higher priority wins conflicts


# Define default policies for each role
_POLICIES = {
    CognitiveRole.OBSERVATION: CognitivePolicy(
        role=CognitiveRole.OBSERVATION, decay_class="episodic", base_boost=1.0, priority=10
    ),
    CognitiveRole.EXPERIENCE: CognitivePolicy(
        role=CognitiveRole.EXPERIENCE, decay_class="episodic", base_boost=1.1, priority=20
    ),
    CognitiveRole.BELIEF: CognitivePolicy(
        role=CognitiveRole.BELIEF, decay_class="semantic", base_boost=1.2, priority=30
    ),
    CognitiveRole.RULE: CognitivePolicy(
        role=CognitiveRole.RULE, decay_class="procedural", base_boost=1.3, priority=40
    ),
    CognitiveRole.PRINCIPLE: CognitivePolicy(
        role=CognitiveRole.PRINCIPLE, decay_class="procedural", base_boost=1.5, priority=50
    ),
    CognitiveRole.SKILL: CognitivePolicy(
        role=CognitiveRole.SKILL, decay_class="procedural", base_boost=1.4, priority=45
    ),
}


def get_cognitive_policy(role: CognitiveRole | str) -> CognitivePolicy:
    """Get the cognitive policy for a given role."""
    if isinstance(role, str):
        try:
            role = CognitiveRole(role)
        except ValueError:
            role = CognitiveRole.OBSERVATION

    return _POLICIES.get(role, _POLICIES[CognitiveRole.OBSERVATION])


def role_decay_class(role: CognitiveRole | str) -> str:
    """写入点按角色落 decay_class 的唯一真源（巡检 2026-12-02）。

    ADR-0100 第 5 条起，检索打分以持久化的非空 ``MemoryItem.decay_class`` 为准，
    只有空值才回退角色策略；而该列默认值是 ``"episodic"``、永不为空。只给 role
    不给 decay_class 的写入点（进化链路）因此会把 RULE/PRINCIPLE 落成 episodic，
    按 30 天半衰期衰减。写入点改用本函数显式落值，与沉封豁免、三省、法门等
    只看 ``decay_class == "procedural"`` 的模块口径一致。
    """
    return get_cognitive_policy(role).decay_class


def resolve_conflict(item_a: MemoryItem, item_b: MemoryItem) -> MemoryItem:
    """
    Resolve a cognitive conflict between two MemoryItems.
    Returns the item that should win (supersede) the other.

    Resolution logic:
    1. Higher cognitive priority wins (e.g. Principle > Observation).
    2. If priorities are equal, newer wins (created_at).
    """
    policy_a = get_cognitive_policy(item_a.role)
    policy_b = get_cognitive_policy(item_b.role)

    if policy_a.priority > policy_b.priority:
        return item_a
    elif policy_b.priority > policy_a.priority:
        return item_b

    # Priorities are equal, compare recency
    # Assume item_a and item_b have created_at
    # 时区防护（票 `.scratch/review-fixes-2026-10/10`）：混来源 naive/aware
    # 直接比较会 TypeError。ensure_aware 把 naive 按 UTC 解释、aware 归一 UTC，
    # 只取本地值比较——不回写 ORM 属性（读路径突变纪律）。
    time_a = ensure_aware(item_a.created_at)
    time_b = ensure_aware(item_b.created_at)

    if time_a >= time_b:
        return item_a
    else:
        return item_b
