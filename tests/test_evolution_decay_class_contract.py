"""进化写入点按角色落 decay_class（巡检 2026-12-02，ADR-0100 第 5 条的写侧缺口）。

ADR-0100 第 5 条把检索打分改成「持久化的非空 decay_class 优先，空才回退角色策略」。
可 `MemoryItem.decay_class` 列默认值是 ``"episodic"``——从不为空。进化链路
（`EvolutionEngine.propose_beliefs/rules/principles`、`evaluate_and_evolve`）构造
MemoryItem 时只给 role、不给 decay_class，于是 RULE/PRINCIPLE 落成 episodic，
检索按 30 天半衰期衰减；合入前同一行按角色策略是 procedural（恒 1.0）。

修法：这四个写入点按 `get_cognitive_policy(role).decay_class` 显式落值，检索侧
不动（继续以持久化值为准）。
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine

from lantai.cognition.evolution import EvolutionEngine
from lantai.core import time as time_module
from lantai.memory.policies import get_cognitive_policy
from lantai.models.tables import CognitivePattern, CognitiveRole, MemoryItem
from lantai.retrieval import hybrid
from lantai.services.evolution import evaluate_and_evolve
from lantai.storage.fts import sync_fts

FIXED_NOW = datetime(2026, 11, 1, tzinfo=UTC)
QUERY = "contractprobe"


@pytest.fixture
def mem_db():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _belief() -> MemoryItem:
    return MemoryItem(
        id="mem-bel",
        content="发布前必须跑全量测试",
        role=CognitiveRole.BELIEF,
        confidence=0.9,
        status="active",
    )


def _rule() -> MemoryItem:
    return MemoryItem(
        id="mem-rule",
        content="发布前必须跑全量测试",
        role=CognitiveRole.RULE,
        confidence=1.0,
        decay_class="episodic",
    )


def test_propose_beliefs_stamps_role_decay_class():
    pat = CognitivePattern(
        id="pat-1",
        pattern_type="recurrence",
        description="发布前必须跑全量测试",
        source_ids=["m1", "m2"],
        occurrence_count=3,
        independent_source_count=3,
        confidence=0.9,
    )
    # 走真实评分路径（mock_score 路径在 master 上自己会 UnboundLocalError，另记建议），
    # 门槛放到 0 只为拿到产出
    proposals = EvolutionEngine().propose_beliefs([pat], promotion_threshold=0.0)
    assert len(proposals) == 1
    assert proposals[0].role == CognitiveRole.BELIEF
    assert proposals[0].decay_class == "semantic"


def test_propose_beliefs_mock_score_keeps_evidence_trace():
    pattern = CognitivePattern(
        id="pat-mock-score",
        pattern_type="recurrence",
        description="发布前必须跑全量测试",
        source_ids=[],
        occurrence_count=3,
        independent_source_count=3,
        confidence=0.9,
    )
    proposals = EvolutionEngine().propose_beliefs([pattern], mock_score=0.95)
    assert len(proposals) == 1
    assert proposals[0].promotion_trace["components"]["evidence_quality"] == 0.6


def test_propose_rules_stamps_role_decay_class():
    proposals = EvolutionEngine().propose_rules([_belief()], mock_score=0.95)
    assert len(proposals) == 1
    assert proposals[0].role == CognitiveRole.RULE
    assert proposals[0].decay_class == "procedural"


def test_propose_principles_stamps_role_decay_class(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'principle.db'}")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            rule = _rule()
            session.add(rule)
            session.commit()
            proposals = EvolutionEngine(db=session).propose_principles([rule])
            assert len(proposals) == 1
            principle = proposals[0]
            assert principle.role == CognitiveRole.PRINCIPLE
            assert principle.status == "candidate"
            assert principle.confidence == pytest.approx(0.915)
            assert principle.decay_class == "procedural"
            principle_id = principle.id
            trace = principle.promotion_trace
            assert trace["score"] == pytest.approx(0.915)
            assert trace["promoted_from"] == "rule"
            assert trace["components"] == {
                "confidence": 1.0,
                "evidence_quality": 0.9,
                "independent_support": 0.9,
                "usefulness": 0.8,
            }
            session.add(principle)
            session.commit()

        with Session(engine) as session:
            persisted = session.get(MemoryItem, principle_id)
            assert persisted is not None
            assert persisted.role == CognitiveRole.PRINCIPLE
            assert persisted.status == "candidate"
            assert persisted.decay_class == "procedural"
            assert persisted.confidence == pytest.approx(0.915)
            assert persisted.content == "发布前必须跑全量测试"
            assert persisted.source_ids == ["mem-rule"]
            assert persisted.promotion_trace == trace
            assert persisted.valid_from is not None
            original = session.get(MemoryItem, "mem-rule")
            assert original is not None
            assert original.role == CognitiveRole.RULE
            assert original.confidence == 1.0
            assert original.decay_class == "episodic"
    finally:
        engine.dispose()


def test_evaluate_and_evolve_stamps_role_decay_class(mem_db):
    obs = MemoryItem(id="obs-1", content="wal 模式读并发好", confidence=0.8)
    mem_db.add(obs)
    mem_db.commit()
    belief = evaluate_and_evolve(mem_db, [obs], "wal 模式适合读多写少")
    assert belief.role == CognitiveRole.BELIEF
    assert belief.decay_class == "semantic"


@pytest.mark.parametrize("role", list(CognitiveRole))
def test_every_role_policy_decay_class_is_a_known_class(role):
    # 对照：写入点照抄的策略值本身必须是检索认得的类，否则检索会按 30 天兜底。
    from lantai.memory.decay_class import DECAY_CLASS_HALFLIFE

    assert get_cognitive_policy(role).decay_class in DECAY_CLASS_HALFLIFE


# ---------------------------------------------------------------- 端到端：进化产出的规则
# 激活后在真实 hybrid_search 里的衰减。合入 ADR-0100 前 role=RULE 恒按 procedural
# 打分；合入后检索只看持久化值，所以写侧必须落对。


@pytest.fixture
def retrieval_env(param_env):
    session_factory, _ = param_env
    memory_ids: list[str] = []

    class VectorStore:
        def search(self, *args, **kwargs):
            return [{"id": mid, "distance": 0.1} for mid in memory_ids]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(time_module, "utcnow", lambda: FIXED_NOW)
        mp.setattr(hybrid, "get_vector_store", VectorStore)
        yield session_factory, memory_ids


def test_evolved_rule_keeps_procedural_decay_in_retrieval(retrieval_env):
    session_factory, memory_ids = retrieval_env
    belief = _belief()
    belief.content = f"{QUERY} 发布前必须跑全量测试"
    (rule,) = EvolutionEngine().propose_rules([belief], mock_score=0.95)
    # 模拟审批激活：只改状态，其余字段原样保留（审批路径不碰 decay_class）
    rule.status = "active"
    rule.created_at = FIXED_NOW - timedelta(days=180)
    rule.last_used_at = FIXED_NOW - timedelta(days=180)
    rule.decay_score = 1.0
    rule.valid_from = None
    rule_id, rule_content = rule.id, rule.content
    with session_factory() as session:
        session.add(rule)
        session.commit()
        sync_fts(session, rule_id, rule_content)
        session.commit()
    memory_ids.append(rule_id)

    params = hybrid.RetrievalParams(
        w_vector=0.0,
        w_bm25=0.0,
        w_fts=0.0,
        w_decay=1.0,
        reranker_enabled=False,
        supersedes_enabled=False,
        echo_suppress_enabled=False,
        mmr_enabled=False,
        errsig_bonus=0.0,
        episode_credit_enabled=False,
        hierarchical_layer="all",
    )
    with session_factory() as session:
        results = hybrid.hybrid_search(
            QUERY, session=session, params=params, use_rerank=False, explain=True
        )

    assert [r["memory"]["id"] for r in results] == [rule_id]
    explain = results[0]["explain"]
    assert explain["decay_class"] == "procedural"
    assert explain["decay_multiplier"] == 1.0
    # RULE 的角色加成 1.3 不受影响
    assert results[0]["score"] == pytest.approx(1.3)
