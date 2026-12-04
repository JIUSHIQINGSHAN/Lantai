"""Tests for the optional bounded multi-hypothesis query plan."""

from lantai.core.settings import settings
from lantai.retrieval import intent


def test_query_plan_is_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", False)

    def fail_chat_json(*args, **kwargs):
        raise AssertionError("disabled query planning must not call the LLM")

    monkeypatch.setattr(intent, "chat_json", fail_chat_json)

    plan = intent.build_query_plan("原始查询")

    assert plan["hypotheses"] == ["原始查询"]
    assert plan["intent"] == settings.DEFAULT_INTENT
    assert plan["candidate_n"] == settings.INTENT_CANDIDATE_SIZES[settings.DEFAULT_INTENT]


def test_query_plan_keeps_original_and_deduplicates_hypotheses(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(settings, "LIGHTMEM_MAX_HYPOTHESES", 3)

    captured = {}

    def fake_chat_json(system, user, timeout=None):
        captured["timeout"] = timeout
        captured["user"] = user
        return {
            "intent": "procedural",
            "hypotheses": ["原始查询", "换一种说法", "换一种说法", "额外问题"],
        }

    monkeypatch.setattr(intent, "chat_json", fake_chat_json)

    plan = intent.build_query_plan("原始查询", timeout=0.7)

    assert captured == {"timeout": 0.7, "user": "原始查询"}
    assert plan["hypotheses"] == ["原始查询", "换一种说法", "额外问题"]
    assert plan["intent"] == "procedural"
    assert plan["candidate_n"] == settings.INTENT_CANDIDATE_SIZES["procedural"]


def test_query_plan_invalid_provider_output_falls_back_to_original(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(intent, "chat_json", lambda *args, **kwargs: {"hypotheses": [None, 3]})

    plan = intent.build_query_plan("原始查询")

    assert plan["hypotheses"] == ["原始查询"]
    assert plan["intent"] == settings.DEFAULT_INTENT


def test_query_plan_malformed_intent_falls_back_to_original(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(
        intent,
        "chat_json",
        lambda *args, **kwargs: {"intent": [], "hypotheses": ["不可信的改写"]},
    )

    plan = intent.build_query_plan("原始查询")

    assert plan["hypotheses"] == ["原始查询"]
    assert plan["intent"] == settings.DEFAULT_INTENT


def test_query_plan_provider_failure_falls_back_to_original(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)

    def fail_chat_json(*args, **kwargs):
        raise TimeoutError("planner timeout")

    monkeypatch.setattr(intent, "chat_json", fail_chat_json)

    plan = intent.build_query_plan("原始查询", timeout=0.2)

    assert plan["hypotheses"] == ["原始查询"]
    assert "temporal_hints" not in plan


def test_query_plan_respects_hypothesis_limit(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(settings, "LIGHTMEM_MAX_HYPOTHESES", 2)
    monkeypatch.setattr(
        intent,
        "chat_json",
        lambda *args, **kwargs: {
            "intent": "fact_lookup",
            "hypotheses": ["甲", "乙", "丙"],
        },
    )

    plan = intent.build_query_plan("原始查询")

    assert plan["hypotheses"] == ["原始查询", "甲"]
    assert len(plan["hypotheses"]) <= settings.LIGHTMEM_MAX_HYPOTHESES


def test_classify_intent_contract_is_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(
        intent,
        "chat_json",
        lambda *args, **kwargs: {
            "intent": "exploratory",
            "hypotheses": ["扩展查询"],
        },
    )

    result = intent.classify_intent("查询")

    assert result == {
        "intent": "exploratory",
        "candidate_n": settings.INTENT_CANDIDATE_SIZES["exploratory"],
    }
