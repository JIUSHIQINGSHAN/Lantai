"""Dialogue extraction has its own defaults and an invariant privacy instruction."""

import pytest

from lantai.ingestion.dialogue import prepare_dialogue
from lantai.parsing import extractor


@pytest.mark.parametrize(
    "overrides",
    [
        None,
        {
            "EXTRACT_SYS": "自定义提取",
            "EXTRACT_USER_TEMPLATE": "自定义内容：{content}",
        },
    ],
)
def test_dialogue_policy_reaches_model_even_with_overrides(param_env, monkeypatch, overrides):
    calls = []
    monkeypatch.setattr(
        extractor,
        "chat_json",
        lambda system, user, **kw: (
            calls.append((system, user))
            or {
                "summary": "合成对话",
                "extractor_confidence": 0.9,
            }
        ),
    )
    prepared = prepare_dialogue(
        "这段讨论谈到每周参加社区活动，以及给朋友推荐书籍。", prompt_overrides=overrides
    )
    assert prepared.initial_status == "new"
    system, user = calls[0]
    assert "禁止推断" in system
    for category in ("健康", "宗教", "政治", "性取向", "族裔"):
        assert category in system
    assert "明确自述" in system
    if overrides:
        assert "自定义提取" in system and "自定义内容" in user
    else:
        assert "对话" in user
        assert "article/paper" not in system


def test_article_extraction_keeps_article_defaults(param_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        extractor, "chat_json", lambda system, user, **kw: calls.append(system) or {}
    )
    extractor.extract_candidate("合成文章", "用于检验文章通道的合成材料")
    assert "article/paper" in calls[0]
    assert "禁止推断" not in calls[0]
