"""Hand-counted, offline controls; no claim about a real model's behavior."""


def test_offline_date_and_hint_comparisons():
    from lantai.eval.time_hint_comparison import evaluate_time_hints

    report = evaluate_time_hints()
    dates = report["dates"]
    assert dates["supported"] == 8
    assert dates["abstentions"] == 13
    assert dates["correct"] == 21
    assert dates["coverage"] == 1.0
    assert dates["misbindings"] == 0
    groups = report["hints"]
    assert groups["none"]["missed_reviews"] == 12
    assert groups["all"]["extra_reviews"] == 12
    assert groups["targeted"]["missed_reviews"] == 0
    assert groups["targeted"]["extra_reviews"] == 0
    assert groups["targeted"]["correct_answers"] == 24
    assert all(result["max_added_chars"] <= 120 for result in groups.values())
    print(report)
