"""Exercise principle promotion with real scores and the default threshold."""

import pytest

from lantai.cognition.evolution import EvolutionEngine
from lantai.models.tables import CognitiveRole, MemoryItem


@pytest.mark.parametrize(
    ("use_count", "helpful_count", "expected_usefulness", "expected_score"),
    [(0, 0, 0.8, 0.915), (5, 5, 1.0, 0.935)],
    ids=["without-feedback", "with-helpful-feedback"],
)
def test_propose_principles_real_score_smoke(
    use_count: int,
    helpful_count: int,
    expected_usefulness: float,
    expected_score: float,
) -> None:
    rule = MemoryItem(
        id="principle-smoke-rule",
        content="Verify changes before release",
        role=CognitiveRole.RULE,
        confidence=1.0,
        status="active",
        source_ids=["principle-smoke-source"],
        use_count=use_count,
        helpful_count=helpful_count,
    )

    proposals = EvolutionEngine().propose_principles([rule])

    assert len(proposals) == 1
    principle = proposals[0]
    assert principle.role == CognitiveRole.PRINCIPLE
    assert principle.status == "candidate"
    assert principle.confidence == pytest.approx(expected_score)
    assert principle.content == rule.content
    assert principle.source_ids == [rule.id, "principle-smoke-source"]
    assert principle.promotion_trace["score"] == pytest.approx(expected_score)
    assert principle.promotion_trace["promoted_from"] == "rule"
    assert principle.promotion_trace["components"] == {
        "confidence": 1.0,
        "evidence_quality": 0.9,
        "independent_support": 0.9,
        "usefulness": expected_usefulness,
    }
    assert principle.promotion_trace["promoted_at"]
    assert principle.valid_from is not None
    assert principle.decay_class == "procedural"


def test_propose_principles_below_real_score_threshold_has_no_candidate() -> None:
    rule = MemoryItem(
        id="principle-smoke-below-threshold",
        content="Verify changes before release",
        role=CognitiveRole.RULE,
        confidence=0.9,
    )

    assert EvolutionEngine().propose_principles([rule]) == []
