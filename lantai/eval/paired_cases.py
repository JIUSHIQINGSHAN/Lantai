"""Small synthetic counterfactual pairs; descriptive names, no product changes."""

from __future__ import annotations

from copy import deepcopy


def build_pair_cases() -> list[dict]:
    """One intervention per pair, same query/identity/view and shared background.

    Expected evidence is explicitly declared, independent of retrieval output.
    The historical pair deliberately permits both values with an old-value marker.
    """
    old = "青禾项目的主数据库是 PostgreSQL 15。"
    new = "青禾项目的主数据库是 MySQL 9。"
    background = "青禾项目的编辑器是 VSCode。"
    seeds = [
        {"ref": "target", "content": old},
        {"ref": "background", "content": background, "positive_feedback": True},
    ]
    cases = []
    for kind in ("correct", "retract", "supersede", "value_swap"):
        a = {"seeds": deepcopy(seeds), "ops": []}
        b = deepcopy(a)
        if kind == "correct":
            b["ops"] = [{"kind": "correct", "ref": "target", "content": new}]
            expected_b = [new]
        elif kind == "retract":
            b["ops"] = [{"kind": "retract", "ref": "target"}]
            expected_b = []
        elif kind == "supersede":
            # Both worlds know the new record; only B has the explicit relation.
            for world in (a, b):
                world["seeds"].insert(1, {"ref": "replacement", "content": new})
            b["ops"] = [{"kind": "supersede", "ref": "target", "new_ref": "replacement"}]
            expected_b = [new]
        else:
            b["seeds"][0]["content"] = new
            expected_b = [new]
        cases.append(
            {
                "id": f"{kind}-current",
                "change_type": kind,
                "query": "青禾项目的主数据库是什么",
                "entity": "青禾项目",
                "slot": "主数据库",
                "view": "current",
                "a": a,
                "b": b,
                "expect_a": [old, new] if kind == "supersede" else [old],
                "expect_b": expected_b,
                "default_evidence": [old],
            }
        )
    history = deepcopy(cases[2])
    history.update(
        id="supersede-history",
        query="青禾项目的主数据库以前用什么，有什么变化",
        view="historical",
        expect_b=["[已更正：2026-01-02 起不再成立，仅作历史] " + old, new],
    )
    cases.append(history)
    return cases
