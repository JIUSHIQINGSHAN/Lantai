"""autodream 蒸馏（一年内档，提前）：后台记忆合成 → 待审提案。

对照 OpenAI 2026-06 Dreaming（后台记忆合成）与 Mem0 报告：「后台合成」是 2026
主战场；Raw Drawer 已落地，语料积累条件满足，按调研建议提前到 P1 之后立即衔接。

最小版 v1：规则聚类（jieba 关键词）+ 确定性合并（去重、新值在前），产出
MemoryProposal(status=pending, decided_by="autodream") 交人工闸门裁决——
宁 miss 不脏写：只建提案，绝不自动应用；低置信度入 skipped 报告（不静默丢弃）。
LLM 精炼总结留作后续增强（当前为确定性、可复现的规则蒸馏）。
"""

import re
from itertools import combinations

import jieba
from sqlmodel import select

from lantai.core.ids import new_id
from lantai.core.settings import settings
from lantai.models.enums import ProposalStatus
from lantai.models.tables import MemoryItem, MemoryProposal
from lantai.storage import db

_STOP = {
    "的",
    "了",
    "是",
    "在",
    "和",
    "与",
    "我",
    "你",
    "他",
    "她",
    "它",
    "有",
    "对",
    "把",
    "被",
    "这",
    "那",
    "也",
    "就",
    "都",
    "要",
    "会",
    "很",
    "等",
    "用",
    "为",
    "于",
    "到",
    "从",
    "及",
    "并",
    "或",
    "一个",
    "我们",
    "你们",
    "他们",
    "进行",
    "可以",
    "这个",
    "那个",
    "以及",
    "什么",
    "怎么",
    "用户",
    "项目",
    "没有",
}

# 只把明确的标量当成值；后接中文附言不属于端口/域名本身。
_SCALAR_VALUES = {
    "端口": r"\d{1,5}(?!\d)",
    "域名": r"(?:[a-z0-9-]+\.)+[a-z]{2,}",
    "邮箱": r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}",
    "版本": r"v?\d+(?:\.\d+)*(?:[-+][a-z0-9.-]+)?",
}


def _keywords(content: str) -> list[str]:
    return [w for w in jieba.lcut(content) if len(w) >= 2 and w.strip() and w not in _STOP]


def cluster_memories(items: list[MemoryItem], min_size: int = 2) -> list[list[MemoryItem]]:
    """确定性聚类：同 lane，且与簇内每条记忆共享至少一个有效关键词。

    贪心 + 按 (created_at, id) 排序保证可复现；簇 < min_size 丢弃。
    纯函数，零 DB（测试纪律：核心逻辑不 mock）。
    """
    ordered = sorted(items, key=lambda m: (m.created_at, m.id))
    clusters: list[list[MemoryItem]] = []
    cluster_lanes: list[str] = []
    cluster_keys: list[list[set[str]]] = []
    for m in ordered:
        kws = set(_keywords(m.content))
        target = None
        for idx, (cl, ck) in enumerate(zip(cluster_lanes, cluster_keys, strict=False)):
            if m.lane == cl and all(keys & kws for keys in ck):
                target = idx
                break
        if target is None:
            clusters.append([m])
            cluster_lanes.append(m.lane)
            cluster_keys.append([kws])
        else:
            clusters[target].append(m)
            cluster_keys[target].append(kws)
    return [c for c in clusters if len(c) >= min_size]


def _text_claims(text: str) -> dict[tuple[str, str], set[str]]:
    """仅识别显式主语的有限句式；不同主体/槽位不互相否定。"""
    claims: dict[tuple[str, str], set[str]] = {}
    for clause in re.split(r"[，,。；;！？!?\n]", text):
        clause = re.sub(r"\s+", "", clause).casefold()
        match = re.fullmatch(r"(.+?)(?:居住在|住在)(.+)", clause)
        if match:
            subject, value = match.groups()
            claims.setdefault((subject.removesuffix("的"), "residence"), set()).add(value)
            continue
        match = re.fullmatch(
            r"(.+?)(工作地|端口|域名|邮箱|版本)(?:改为|设为|为|是|[:：])?(.+)", clause
        )
        if match:
            subject, slot, value = match.groups()
            if slot in _SCALAR_VALUES:
                scalar = re.match(_SCALAR_VALUES[slot] + r"(?=$|[^\x00-\x7f])", value)
                if not scalar:
                    continue  # 如“端口未确认”，不是两个确定取值的矛盾
                value = scalar.group(0)
            claims.setdefault((subject.removesuffix("的"), slot), set()).add(value)
            continue
        match = re.fullmatch(r"(.+?)(喜欢|讨厌)(.+)", clause)
        if match:
            subject, polarity, value = match.groups()
            claims.setdefault((subject, f"preference:{value}"), set()).add(polarity)
    return claims


def text_pair_conflicts(left: str, right: str) -> bool:
    """纯文本同槽异值判定，顺序无关、无存储或模型调用。

    有限覆盖：显式主语的住址、工作地、端口、域名、邮箱、版本，以及同一
    对象的喜欢/讨厌。未知句式返回 False（未检出，不代表语义一致）；不推断
    代词、历史时态、蕴含关系或纠正胜负，命中也只交整簇跳过报告。
    """
    a, b = _text_claims(left), _text_claims(right)
    return any(len(a[slot] | b[slot]) > 1 for slot in a.keys() & b.keys())


def cluster_cohesion(cluster: list[MemoryItem]) -> float:
    """有效关键词两两 Jaccard 的均值；不足两条或无关键词对记 0。"""
    keys = [set(_keywords(m.content)) for m in cluster]
    scores = [len(a & b) / len(a | b) if a | b else 0.0 for a, b in combinations(keys, 2)]
    return round(sum(scores) / len(scores), 4) if scores else 0.0


def plan_distillation(cluster: list[MemoryItem]) -> dict:
    """规划一条蒸馏提案（纯函数，零 DB，零 LLM）。

    无冲突返回提案形状（proposal_type / evidence_ids / reason / proposed_patch /
    confidence / cohesion）；同槽异值返回 status=skipped，无 proposed_patch。
    宁 miss 不脏写：只规划，由 run_autodream_once 落成 pending 提案，应用与否
    交人工闸门。confidence 仍为旧规模分，不冒充语义一致性概率。
    """
    ordered = sorted(cluster, key=lambda m: (m.created_at, m.id))
    if any(text_pair_conflicts(a.content, b.content) for a, b in combinations(ordered, 2)):
        return {
            "status": "skipped",
            "reason": "conflict-in-cluster",
            "evidence_ids": [m.id for m in ordered],
            "cohesion": cluster_cohesion(ordered),
        }
    newest = ordered[-1]
    seen: set[str] = set()
    lines: list[str] = []
    for m in reversed(ordered):  # 新值在前（Chronos 语义）
        c = m.content.strip()
        if not c or c in seen:
            continue
        seen.add(c)
        lines.append(c)
    n = len(ordered)
    return {
        "proposal_type": "add",
        "evidence_ids": [m.id for m in ordered],
        "reason": f"autodream 蒸馏：{cluster[0].lane} 簇 {n} 条记忆聚合"
        f"（去重 {n - len(lines)} 条）",
        "proposed_patch": {
            "memory_type": "semantic",
            "key": newest.key or newest.content[:60],
            "content": "\n".join(f"- {c}" for c in lines),
            "lane": newest.lane,
            "structure": {},
        },
        "confidence": round(min(1.0, 0.5 + 0.15 * (n - 1)), 4),
        "cohesion": cluster_cohesion(ordered),
        # 归属继承（票 .scratch/readside-gaps/02）：蒸馏产物归簇内最新记忆的
        # 属主——与上面 key/content/lane「取 newest」是**同一条判据**，不另造
        # 规则。此前不落归属，提案 user_id=NULL；`list_proposals` 按 viewer
        # 收窄后它谁都看不到，autodream「交人工闸门裁决」的前提直接失效
        # （属主看不到 ≠ 少列一点，是人的判断权被绕过去了）。
        # 取 newest 而非首次出现的属主：簇内跨属主本就该拦在上游（聚类按
        # namespace 分），这里只保证「有主」且判据唯一。
        "user_id": newest.user_id,
        "tenant_id": newest.tenant_id,
    }


def run_autodream_once(
    namespace: str = "default", *, dry_run: bool = True, limit: int | None = None, principal=None
) -> dict:
    """执行一轮蒸馏：聚类 → 规划 → 落 pending 提案（dry_run 不写库）。

    归属（票 `.scratch/mcp-identity-gaps/01b`）：聚类输入按 viewer 收窄。
    此前 `select(MemoryItem)` 全表 active，MCP 的 `autodream_trigger` 于是
    **把 A 与 B 的记忆聚成同一个簇**，蒸馏出的提案 `content` 是两条记忆
    正文的拼接——A 一次调用就读到 B 的原文（`proposed_patch.content`）。
    口径同票 05 的 `_overview_scope`：`user_id == viewer OR IS NULL`
    （NULL 老行可见——单人部署下 629/650 行 NULL，判不可见等于蒸馏空转）。
    `principal=None`（内部 worker）与 admin 全量。

    落库提案的属主仍由 `plan_distillation` 继承簇内最新记忆的属主（票
    readside-gaps/02）——那一步不变，这里只保证**簇不跨用户**。

    返回 {"clusters", "plans", "created", "skipped"}；plans 仅计无冲突计划。
    冲突在 dry-run / 写入模式都进 skipped，且不占每日提案名额；低置信度
    沿用写入时进入 skipped 的口径（宁 miss 不脏写）。
    """
    if not settings.AUTODREAM_ENABLED:
        return {"clusters": 0, "plans": 0, "created": 0, "skipped": ["AUTODREAM_ENABLED=false"]}
    scope = None
    if principal is not None and not bool(getattr(principal, "is_admin", False)):
        from lantai.core.acl import viewer_of

        scope = (MemoryItem.user_id == viewer_of(principal)) | MemoryItem.user_id.is_(None)
    with db.get_session() as s:
        q = select(MemoryItem).where(
            MemoryItem.status == "active",
            MemoryItem.namespace == namespace,
        )
        if scope is not None:
            q = q.where(scope)
        if limit:
            q = q.limit(limit)
        items = s.exec(q).all()
    clusters = cluster_memories(items, min_size=settings.AUTODREAM_MIN_CLUSTER)
    plans: list[dict] = []
    skipped: list[str] = []
    for cluster in clusters:
        plan = plan_distillation(cluster)
        if plan.get("status") == "skipped":
            skipped.append(plan["reason"])
        else:
            plans.append(plan)
    created = 0
    if not dry_run:
        with db.get_session() as s:
            for p in plans[: settings.AUTODREAM_MAX_DAILY]:
                if p["confidence"] < settings.AUTODREAM_MIN_CONFIDENCE:
                    skipped.append(f"low-conf:{p['confidence']}")
                    continue
                s.add(
                    MemoryProposal(
                        id=new_id("prop"),
                        proposal_type=p["proposal_type"],
                        evidence_ids=p["evidence_ids"],
                        reason=p["reason"],
                        proposed_patch=p["proposed_patch"],
                        confidence=p["confidence"],
                        status=ProposalStatus.PENDING,
                        decided_by="autodream",
                        # 归属继承（票 readside-gaps/02）：见 plan_distillation
                        user_id=p.get("user_id"),
                        tenant_id=p.get("tenant_id"),
                    )
                )
                created += 1
            s.commit()
    return {"clusters": len(clusters), "plans": len(plans), "created": created, "skipped": skipped}
