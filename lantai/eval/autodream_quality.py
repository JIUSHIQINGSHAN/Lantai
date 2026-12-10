"""离线合成中文评测；仅创建独立内存 SQLite，不连接应用默认数据库。

运行：python -m lantai.eval.autodream_quality
标签与分母见 docs/benchmarks/autodream-quality.md。baseline 冻结 PR #98 修复前
的泛词/链式并集/无冲突闸行为；两版本共享语料与指标尺子，零网络调用。
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import jieba
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.core.acl import Principal
from lantai.evolution.autodream import cluster_cohesion, cluster_memories, plan_distillation
from lantai.models.tables import MemoryItem, MemoryProposal


@dataclass(frozen=True)
class QualityCase:
    """局部序号标签：groups 内允许聚合，conflicts 为明确同槽异值对。"""

    case_id: str
    texts: tuple[str, ...]
    groups: tuple[tuple[int, ...], ...]
    conflicts: tuple[tuple[int, int], ...] = ()


CASES = (
    QualityCase(
        "pr98",
        (
            "用户住在上海，喜欢咖啡",
            "用户住在北京，通勤很长",
            "项目使用 Postgres 数据库",
            "用户讨厌数据库迁移的繁琐",
            "用户的猫叫咪咪，用户很爱它",
        ),
        ((0,), (1,), (2,), (3,), (4,)),
        ((0, 1),),
    ),
    QualityCase("bridge", ("咖啡", "咖啡 牛奶", "牛奶"), ((0, 1), (2,))),
    QualityCase("seed-fork", ("咖啡 牛奶", "咖啡", "牛奶"), ((0, 1), (2,))),
    QualityCase("port-conflict", ("服务A 端口 8080", "服务A 端口 9090"), ((0, 1),), ((0, 1),)),
    QualityCase(
        "home-conflict", ("用户住在上海，咖啡", "用户住在北京，咖啡"), ((0, 1),), ((0, 1),)
    ),
    QualityCase(
        "domain-conflict",
        ("公司域名是 example.com", "公司域名改为 new-example.com"),
        ((0, 1),),
        ((0, 1),),
    ),
    QualityCase("taste-conflict", ("用户喜欢咖啡", "用户讨厌咖啡"), ((0, 1),), ((0, 1),)),
    QualityCase(
        "launch", ("发布会需要提前彩排", "发布会预算已经批准", "发布会结束后要写复盘"), ((0, 1, 2),)
    ),
    QualityCase("coffee", ("用户喜欢咖啡", "咖啡是每日习惯"), ((0, 1),)),
    QualityCase("backup", ("备份每天执行", "备份需要加密"), ((0, 1),)),
    QualityCase("same-port", ("服务A 端口 8080", "服务A 端口 8080，支持健康检查"), ((0, 1),)),
    QualityCase("different-slot", ("用户住在上海，工作地通勤很长", "用户工作地是北京"), ((0, 1),)),
    QualityCase("different-entity", ("张三住在上海，咖啡", "李四住在北京，咖啡"), ((0, 1),)),
    QualityCase("duplicate", ("公司域名是 example.com", "公司域名是 example.com"), ((0, 1),)),
    QualityCase("generic-user", ("用户饲养鹦鹉", "用户购买键盘"), ((0,), (1,))),
    QualityCase("generic-project", ("项目需要彩排", "项目使用数据库"), ((0,), (1,))),
)

# 固定为 9395e9b 的原始停用词，不从当前 _STOP 推导，防止基线随实现漂移。
_LEGACY_STOP = frozenset(
    [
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
    ]
)


def _legacy_clusters(items: list[MemoryItem]) -> list[list[MemoryItem]]:
    clusters: list[list[MemoryItem]] = []
    keys: list[set[str]] = []
    for item in sorted(items, key=lambda m: (m.created_at, m.id)):
        words = {
            w
            for w in jieba.lcut(item.content)
            if len(w) >= 2 and w.strip() and w not in _LEGACY_STOP
        }
        for index, cluster in enumerate(clusters):
            if cluster[0].lane == item.lane and keys[index] & words:
                cluster.append(item)
                keys[index] |= words
                break
        else:
            clusters.append([item])
            keys.append(words)
    return [c for c in clusters if len(c) >= 2]


def _legacy_plan(cluster: list[MemoryItem]) -> dict:
    """冻结旧提案的证据、条数置信度、去重和归属口径，无冲突闸。"""
    ordered = sorted(cluster, key=lambda m: (m.created_at, m.id))
    newest = ordered[-1]
    contents = list(
        dict.fromkeys(m.content.strip() for m in reversed(ordered) if m.content.strip())
    )
    return {
        "proposal_type": "add",
        "evidence_ids": [m.id for m in ordered],
        "reason": "autodream legacy synthetic baseline",
        "proposed_patch": {
            "memory_type": "semantic",
            "key": newest.key,
            "content": "\n".join(f"- {c}" for c in contents),
            "lane": newest.lane,
            "structure": {},
        },
        "confidence": round(min(1.0, 0.5 + 0.15 * (len(ordered) - 1)), 4),
        "user_id": newest.user_id,
        "tenant_id": newest.tenant_id,
    }


def _evaluate(cases: tuple[QualityCase, ...], *, legacy: bool) -> dict:
    viewer = Principal(user_id="synthetic", tenant_id="synthetic")
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    cluster_rows, proposal_rows = [], []
    bad = conflict_total = leaked = true_total = recalled = 0
    try:
        with Session(engine) as session:
            for case in cases:
                ids = [f"{case.case_id}-{i}" for i in range(len(case.texts))]
                stamp = datetime(2026, 1, 1, tzinfo=UTC)
                session.add_all(
                    MemoryItem(
                        id=mid,
                        namespace=case.case_id,
                        content=text,
                        key=mid,
                        memory_type="semantic",
                        lane="fact",
                        status="active",
                        user_id=viewer.user_id,
                        tenant_id=viewer.tenant_id,
                        created_at=stamp,
                        updated_at=stamp,
                        last_used_at=stamp,
                    )
                    for mid, text in zip(ids, case.texts, strict=True)
                )
                session.commit()
                # 即使是合成评测也按显式 viewer / namespace / tenant 收窄。
                items = list(
                    session.exec(
                        select(MemoryItem).where(
                            MemoryItem.namespace == case.case_id,
                            MemoryItem.user_id == viewer.user_id,
                            MemoryItem.tenant_id == viewer.tenant_id,
                            MemoryItem.status == "active",
                        )
                    ).all()
                )
                allowed = [frozenset(ids[i] for i in group) for group in case.groups]
                conflicts = [frozenset((ids[a], ids[b])) for a, b in case.conflicts]
                truth = [g for g in allowed if len(g) >= 2 and not any(p <= g for p in conflicts)]
                conflict_total += len(conflicts)
                true_total += len(truth)
                emitted: list[frozenset[str]] = []
                clusters = _legacy_clusters(items) if legacy else cluster_memories(items)
                for cluster in clusters:
                    evidence = frozenset(m.id for m in cluster)
                    bad += not any(evidence <= group for group in allowed)
                    plan = _legacy_plan(cluster) if legacy else plan_distillation(cluster)
                    skipped = plan.get("status") == "skipped"
                    cluster_rows.append(
                        {
                            "case_id": case.case_id,
                            "evidence_ids": sorted(evidence),
                            "status": "skipped" if skipped else "pending",
                            "reason": plan["reason"] if skipped else None,
                            "confidence": None if skipped else plan["confidence"],
                            "cohesion": cluster_cohesion(cluster),
                        }
                    )
                    if skipped:
                        continue
                    emitted.append(evidence)
                    session.add(
                        MemoryProposal(
                            id=f"proposal-{case.case_id}-{len(emitted)}",
                            **{k: v for k, v in plan.items() if k != "cohesion"},
                            status="pending",
                            decided_by="autodream",
                        )
                    )
                session.commit()
                leaked += sum(any(pair <= group for group in emitted) for pair in conflicts)
                recalled += sum(group in emitted for group in truth)
            proposals = session.exec(select(MemoryProposal).order_by(MemoryProposal.id)).all()
            proposal_rows = [
                {
                    "evidence_ids": p.evidence_ids,
                    "status": p.status,
                    "user_id": p.user_id,
                    "tenant_id": p.tenant_id,
                    "applied_at": p.applied_at,
                }
                for p in proposals
            ]
    finally:
        engine.dispose()
    from lantai.eval.intervals import wilson

    return {
        "bad_merge_rate_ci": list(wilson(bad, len(cluster_rows))) if cluster_rows else None,
        "conflict_leak_rate_ci": list(wilson(leaked, conflict_total)) if conflict_total else None,
        "recall_of_true_clusters_ci": list(wilson(recalled, true_total)) if true_total else None,
        "low_power": min(len(cluster_rows), conflict_total, true_total) < 30,
        "bad_merge_rate": round(bad / len(cluster_rows), 4) if cluster_rows else 0.0,
        "bad_merge_count": bad,
        "cluster_count": len(cluster_rows),
        "conflict_leak_rate": round(leaked / conflict_total, 4) if conflict_total else 0.0,
        "conflict_leak_count": leaked,
        "labeled_conflict_pair_count": conflict_total,
        "recall_of_true_clusters": round(recalled / true_total, 4) if true_total else 0.0,
        "recalled_true_clusters": recalled,
        "true_cluster_count": true_total,
        "pending_count": len(proposal_rows),
        "clusters": cluster_rows,
        "proposals": proposal_rows,
    }


def run_quality_evaluation(cases: tuple[QualityCase, ...] = CASES, *, repeats: int = 1) -> dict:
    from lantai.eval.intervals import summarize_repeats

    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    runs = [_run_quality_once(cases) for _ in range(repeats)]
    if repeats == 1:
        return runs[0]
    return {
        **runs[0],
        "repeat_runs": runs,
        "repeat_summary": {
            arm: {
                metric: summarize_repeats([run[arm][metric] for run in runs])
                for metric in ("bad_merge_rate", "conflict_leak_rate", "recall_of_true_clusters")
            }
            for arm in ("baseline", "current")
        },
    }


def _run_quality_once(cases: tuple[QualityCase, ...]) -> dict:
    """同一份固定标签集测旧/新算法，输出仅含合成编号与指标，不含正文。"""
    from lantai.eval.intervals import compare_intervals

    baseline = _evaluate(cases, legacy=True)
    current = _evaluate(cases, legacy=False)
    return {
        "corpus_version": "autodream-zh-v1",
        "evaluation_scope": "offline_synthetic_rule_quality",
        "model_quality_evaluated": False,
        "tokenizer": f"jieba-{jieba.__version__}",
        "sample_count": sum(len(case.texts) for case in cases),
        "baseline": baseline,
        "current": current,
        "comparison": {
            metric: compare_intervals(current[f"{metric}_ci"], baseline[f"{metric}_ci"])
            for metric in ("bad_merge_rate", "conflict_leak_rate", "recall_of_true_clusters")
        },
    }


def main() -> None:
    """Run the offline evaluation and emit its UTF-8 JSON report."""
    import json
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from argparse import ArgumentParser

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    print(json.dumps(run_quality_evaluation(repeats=args.repeats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
