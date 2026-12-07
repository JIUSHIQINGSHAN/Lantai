"""autodream 蒸馏测试：聚类 / 规划纯函数 + 端到端待审落库（不 mock 内部逻辑）。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import lantai.models.tables  # noqa: F401  注册全部表
import lantai.storage.db as db_module
from lantai.core.ids import new_id
from lantai.core.time import utcnow
from lantai.evolution.autodream import (
    cluster_memories,
    plan_distillation,
    run_autodream_once,
)
from lantai.models.tables import MemoryItem, MemoryProposal


@pytest.fixture()
def autodream_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)

    def session_factory() -> Session:
        return Session(engine)

    with patch.object(db_module, "get_session", session_factory):
        yield session_factory, engine


def _mem(content: str, lane: str = "fact", days: int = 0) -> MemoryItem:
    now = utcnow()
    return MemoryItem(
        id=new_id("mem"),
        memory_type="semantic",
        namespace="default",
        key=content[:20],
        content=content,
        lane=lane,
        status="active",
        importance=0.5,
        decay_score=1.0,
        created_at=now - timedelta(days=days),
        updated_at=now - timedelta(days=days),
        last_used_at=now - timedelta(days=days),
    )


def test_cluster_memories_pure():
    """纯函数：同 lane + 共享关键词归簇；跨 lane 不混；min_size 过滤。"""
    items = [
        _mem("服务A 端口 8080", lane="fact"),
        _mem("服务A 端口 9090", lane="fact"),
        _mem("服务A 端口 9090", lane="rule"),  # 同关键词但不同 lane → 不混
        _mem("用户喜欢咖啡", lane="preference"),
        _mem("咖啡是每日习惯", lane="preference"),
        _mem("独条记忆没有同伴", lane="fact"),
    ]
    clusters = cluster_memories(items, min_size=2)
    flat = sorted(tuple(sorted(m.content for m in c)) for c in clusters)
    # 注意：flat 按元组整体排序，『咖』U+5496 < 『服』U+670D，故咖啡簇在前
    assert flat == [
        ("咖啡是每日习惯", "用户喜欢咖啡"),
        ("服务A 端口 8080", "服务A 端口 9090"),
    ]


def _fixed_mem(mid: str, content: str) -> MemoryItem:
    m = _mem(content)
    m.id = mid
    m.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    return m


def test_pr98_shanghai_beijing_regression():
    """PR 原始五条合成输入：泛词不能带入无关猫咪和数据库记忆。"""
    items = [
        _fixed_mem("a", "用户住在上海，喜欢咖啡"),
        _fixed_mem("b", "用户住在北京，通勤很长"),
        _fixed_mem("c", "项目使用 Postgres 数据库"),
        _fixed_mem("d", "用户讨厌数据库迁移的繁琐"),
        _fixed_mem("e", "用户的猫叫咪咪，用户很爱它"),
    ]
    clusters = cluster_memories(items)
    assert [[m.id for m in c] for c in clusters] == [["c", "d"]]
    assert cluster_memories(list(reversed(items))) == clusters


@pytest.mark.parametrize(
    "texts",
    [
        ["咖啡", "咖啡 牛奶", "牛奶"],
        ["咖啡 牛奶", "咖啡", "牛奶"],
    ],
)
def test_cluster_does_not_merge_through_keyword_bridges(texts):
    items = [_fixed_mem(str(i), text) for i, text in enumerate(texts)]
    assert [[m.id for m in c] for c in cluster_memories(items)] == [["0", "1"]]


@pytest.mark.parametrize(
    ("left", "right", "conflict"),
    [
        ("用户住在上海，喜欢咖啡", "用户住在北京，通勤很长", True),
        ("用户住在上海", "用户居住在北京", True),
        ("用户住在上海", "用户住在上海，喜欢咖啡", False),
        ("用户住在上海", "用户工作地是北京", False),
        ("张三住在上海", "李四住在北京", False),
        ("服务A 端口 8080", "服务A 端口 9090", True),
        ("服务A 端口 8080", "服务B 端口 9090", False),
        ("服务A 端口 8080", "服务A 端口 8080 再次确认", False),
        ("服务A 端口 8080", "服务A 端口 9090 再次确认", True),
        ("服务A 端口 8080", "服务A 端口 8080运行正常", False),
        ("服务A 端口 8080", "服务A 端口 未确认", False),
        ("公司域名是 example.com", "公司域名改为 new-example.com", True),
        ("公司域名是 example.com", "公司邮箱是 hi@example.com", False),
        ("用户喜欢咖啡", "用户讨厌咖啡", True),
        ("用户喜欢咖啡", "用户喜欢茶", False),
        ("用户喜欢咖啡", "用户讨厌牛奶", False),
        ("用户的工作地是上海", "用户工作地是北京", True),
        ("服务A版本是1.0", "服务A版本是2.0", True),
        ("公司邮箱是 hi@example.com", "公司邮箱是 other@example.com", True),
        ("公司域名是 EXAMPLE.COM", "公司域名是 example.com", False),
        ("公司域名是 example.com", "公司域名是 example.com 再次确认", False),
        ("服务A版本是1.0", "服务A版本是1.0 运行正常", False),
        ("", "未知的自由文本", False),
    ],
)
def test_text_pair_conflict_is_pure_and_symmetric(left, right, conflict):
    from lantai.evolution.autodream import text_pair_conflicts

    assert text_pair_conflicts(left, right) is conflict
    assert text_pair_conflicts(right, left) is conflict


def test_conflicting_plan_is_skipped_without_a_patch():
    plan = plan_distillation([_fixed_mem("a", "用户住在上海"), _fixed_mem("b", "用户住在北京")])
    assert plan["status"] == "skipped"
    assert plan["reason"] == "conflict-in-cluster"
    assert plan["evidence_ids"] == ["a", "b"]
    assert "proposed_patch" not in plan


def test_plan_checks_conflict_between_non_seed_members():
    plan = plan_distillation(
        [
            _fixed_mem("a", "咖啡"),
            _fixed_mem("b", "用户住在上海，咖啡"),
            _fixed_mem("c", "用户住在北京，咖啡"),
        ]
    )
    assert plan["status"] == "skipped"
    assert plan["evidence_ids"] == ["a", "b", "c"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_conflict_skips_entire_cluster_before_daily_limit(autodream_env, monkeypatch, dry_run):
    from lantai.core.settings import settings

    monkeypatch.setattr(settings, "AUTODREAM_MAX_DAILY", 1)
    session_factory, _ = autodream_env
    with session_factory() as s:
        s.add_all(
            [
                _fixed_mem("a", "用户住在上海，咖啡"),
                _fixed_mem("b", "用户住在北京，咖啡"),
                _fixed_mem("c", "咖啡"),  # 全簇跳过，不只删除冲突那两条
                _fixed_mem("d", "发布会需要彩排"),
                _fixed_mem("e", "发布会预算已经批准"),
            ]
        )
        s.commit()
    result = run_autodream_once(dry_run=dry_run)
    assert result["clusters"] == 2
    assert result["plans"] == 1
    assert result["skipped"] == ["conflict-in-cluster"]
    with session_factory() as s:
        props = s.exec(select(MemoryProposal)).all()
        if dry_run:
            assert props == []
        else:
            assert len(props) == 1
            assert props[0].status == "pending"
            assert props[0].evidence_ids == ["d", "e"]
        assert len(s.exec(select(MemoryItem)).all()) == 5


def test_plan_distillation_pure():
    """纯函数：新值在前、去重、evidence 溯源、置信度随簇大小递增。"""
    cluster = [
        _mem("公司域名是 example.com", days=60),
        _mem("公司域名是 example.com", days=30),  # 重复内容 → 去重
        _mem("公司域名是 example.com，证书自动续期", days=0),
    ]
    plan = plan_distillation(cluster)
    assert plan["proposal_type"] == "add"
    assert plan["evidence_ids"] == [m.id for m in cluster]
    content = plan["proposed_patch"]["content"]
    assert content.startswith("- 公司域名是 example.com，证书自动续期")  # 新记录在前
    assert content.count("example.com") == 2  # 重复的一条被去重
    assert plan["confidence"] == 0.8  # 0.5 + 0.15 * (3-1)
    assert plan["proposed_patch"]["lane"] == "fact"


def test_run_autodream_dry_run_writes_nothing(autodream_env):
    """dry-run：规划但不落库（宁 miss 不脏写：不写不算错，写才是风险）。"""
    session_factory, _ = autodream_env
    with session_factory() as s:
        s.add_all([_mem("服务A 端口 8080"), _mem("服务A 端口 8080，支持健康检查")])
        s.commit()
    result = run_autodream_once(dry_run=True)
    assert result["clusters"] >= 1
    assert result["plans"] >= 1
    assert result["created"] == 0
    with session_factory() as s:
        assert s.exec(select(MemoryProposal)).all() == []


def test_run_autodream_apply_pending(autodream_env):
    """apply：落 pending 提案，绝不自动应用（宁 miss 不脏写）。"""
    session_factory, _ = autodream_env
    with session_factory() as s:
        s.add_all([_mem("服务A 端口 8080"), _mem("服务A 端口 8080，支持健康检查")])
        s.commit()
    result = run_autodream_once(dry_run=False)
    assert result["created"] == 1
    with session_factory() as s:
        props = s.exec(select(MemoryProposal)).all()
        assert len(props) == 1
        assert props[0].status == "pending"
        assert props[0].decided_by == "autodream"
        assert props[0].applied_at is None
        assert len(props[0].evidence_ids) == 2


def test_run_autodream_proposal_inherits_owner(autodream_env):
    """蒸馏提案必须继承簇的记忆归属（票 .scratch/readside-gaps/02）。

    现状：提案落库时 user_id=NULL。`list_proposals` 按 viewer 收窄之后，
    这条提案**谁都看不到**——autodream 的设计前提是「交人工闸门裁决」，
    属主看不到就等于闸门永远裁不到它，autodream 白干。
    这不是「少列一点」的宁 miss，是把人的判断权整个绕过去了。
    """
    session_factory, _ = autodream_env

    def _owned_mem(content: str, user_id: str, days: int) -> MemoryItem:
        m = _mem(content, days=days)
        m.user_id = user_id
        m.tenant_id = "t1"
        return m

    with session_factory() as s:
        s.add_all(
            [
                _owned_mem("服务A 端口 8080", "user-old", 3),
                _owned_mem("服务A 端口 8080，支持健康检查", "user-new", 1),
            ]
        )
        s.commit()
    result = run_autodream_once(dry_run=False)
    assert result["created"] == 1
    with session_factory() as s:
        prop = s.exec(select(MemoryProposal)).one()
        # 同 plan_distillation 的「新值优先」继承口径：key/content/lane 取
        # 簇内最新记忆，归属也取它——判据只有一处，不另造规则
        assert prop.user_id == "user-new", (
            f"提案没继承归属（user_id={prop.user_id!r}）——属主在 /proposals 里看不到它"
        )
        assert prop.tenant_id == "t1"


def test_scheduled_worker_creates_pending_and_records_run(autodream_env):
    """周期入口（Fog：7 天周期）：真实库落 pending 提案 + record_run 可观测。

    调度器接线（interval days=7）见 test_scheduler.py TestAutodreamScheduling。
    """
    session_factory, engine = autodream_env
    with session_factory() as s:
        s.add_all(
            [
                _mem("服务A 端口 8080", days=3),
                _mem("服务A 端口 8080，支持健康检查", days=2),
                _mem("服务A 端口 8080 再次确认", days=1),
            ]
        )
        s.commit()
    from lantai.workers.autodream_worker import run_autodream_scheduled

    out = run_autodream_scheduled()
    assert out["created"] >= 1
    with session_factory() as s:
        props = s.exec(
            select(MemoryProposal).where(
                MemoryProposal.decided_by == "autodream", MemoryProposal.status == "pending"
            )
        ).all()
        assert props
    from lantai.core.scheduler import get_last_run

    assert get_last_run("autodream") is not None
