"""Personal health constraints use explicit self-reports, never inference."""

import pytest

from lantai.parsing.zhishu import ZhishuEngine


def test_explicit_allergy_is_an_ordinary_constraint_candidate():
    text = "我对花生过敏"
    result = ZhishuEngine.parse(text)
    assert result is not None
    assert result["rail"] == "constraint"
    assert result["lane"] == "rule"
    assert result["constraints"] == [text]
    assert result.get("decay_class") != "procedural"
    assert "resident" not in result


@pytest.mark.parametrize(
    "text",
    [
        "我对花生过敏",
        "我对青霉素过敏",
        "我乳糖不耐受",
        "我不能吃海鲜",
        "我不吃猪肉",
        "我正在吃降压药",
        "我这周在吃头孢类抗生素",
        "我有高血压，在吃降压药",
        "我有糖尿病",
        "我有哮喘",
        "我膝盖受过伤",
        "我晕车",
        "我不能喝酒",
        "我是素食主义者",
    ],
)
def test_fourteen_explicit_health_and_diet_statements(text):
    result = ZhishuEngine.parse(text)
    assert result is not None
    assert result["rail"] == "constraint"
    assert result["constraints"] == [text]
    assert result["extractor_confidence"] == 1.0
    assert result.get("decay_class") != "procedural"


@pytest.mark.parametrize(
    "text",
    [
        "他对花生过敏",
        "我朋友对花生过敏",
        "我的孩子有哮喘",
        "我有一个患糖尿病的朋友",
        "我有朋友患糖尿病",
        "我有一位同学患糖尿病",
        "我有亲戚得了糖尿病",
        "如果我对花生过敏就不能吃",
        "假设我有高血压",
        "我可能对花生过敏",
        "我对花生不过敏",
        "我对花生不太过敏",
        "我对花生是否过敏",
        "我并没有高血压",
        "我已经不再吃降压药",
        "我有高血压吗。",
        "我建议你吃降压药",
        "我听说头孢是抗生素",
        "我不吃海鲜会饿",
        "我对花生过敏这件事还不确定",
        "医生说我可能有高血压",
        "我有感冒药",
        "我正在吃苹果",
        "我对花生过敏的人很同情",
        "我对花生过敏的患者提供帮助",
        "我不能吃药只是举例",
    ],
)
def test_third_person_hypothetical_denial_and_advice_are_not_self_reports(text):
    assert ZhishuEngine.parse(text) is None
