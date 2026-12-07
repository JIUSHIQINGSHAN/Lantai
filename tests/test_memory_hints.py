"""Pure environment classification and shared, non-displacing injection hints."""

from datetime import UTC, datetime

import pytest


@pytest.mark.parametrize(
    ("content", "decay_class", "expected"),
    [
        ("项目当前使用 Python 3.14，服务运行在 /srv/app", "semantic", True),
        ("服务目前已停止，端口是8767", "episodic", True),
        ("项目路径为 /srv/app", "semantic", True),
        ("当前任务进度为3/5", "semantic", True),
        ("用户喜欢中文回答", "episodic", False),
        ("2024年首次部署使用 Python 3.12", "episodic", False),
        ("历史版本号为 1.2.3", "semantic", False),
        ("部署步骤：执行 /srv/app/start.sh，再检查端口", "procedural", False),
        ("版本号遵循语义版本规范", "semantic", False),
    ],
)
def test_environment_state_requires_state_evidence(content, decay_class, expected):
    from lantai.core.memory_hints import is_volatile_environment

    item = {"content": content, "decay_class": decay_class}
    before = dict(item)
    assert is_volatile_environment(item) is expected
    assert item == before


def test_hint_dates_never_impersonate_confirmation():
    from lantai.core.memory_hints import render_memory_hint

    base = {"content": "项目当前使用 Python 3.14"}
    now = datetime(2026, 12, 8, tzinfo=UTC)
    assert render_memory_hint({**base, "event_time": now}, now=now) == (
        "（发生于2026-12-08；环境状态，使用前请核实）"
    )
    assert "记录于2026-12-08" in render_memory_hint({**base, "created_at": now}, now=now)
    unknown = render_memory_hint({**base, "valid_from": now, "last_used_at": now}, now=now)
    assert "来源未知" in unknown
    assert "上次确认" not in unknown
    assert render_memory_hint({"content": "用户喜欢中文回答"}, now=now) == ""


def test_relative_and_volatile_hints_share_one_non_displacing_budget():
    from lantai.core.memory_hints import append_memory_hints, render_memory_hint

    now = datetime(2026, 12, 8, tzinfo=UTC)
    volatile = render_memory_hint({"content": "项目当前使用 Python 3.14"}, now=now)
    lines = [f"memory-{i}" for i in range(5)]
    result = append_memory_hints(lines, [volatile] * 5)
    assert sum("使用前请核实" in line for line in result) == 3
    assert all(result[i].startswith(lines[i]) for i in range(5))
    assert lines == [f"memory-{i}" for i in range(5)]
    assert sum(map(len, result)) - sum(map(len, lines)) <= 240
    exact = len("\n".join(lines))
    assert append_memory_hints(lines, [volatile] * 5, max_total_chars=exact) == lines


def test_relative_provenance_is_visible_and_uses_same_hint_slot():
    from lantai.core.memory_hints import append_memory_hints, render_memory_hint
    from lantai.core.time_precision import extract_relative_event_time

    event, _, relative = extract_relative_event_time(
        "明天", message_time=datetime(2026, 3, 1, 4, tzinfo=UTC), source="message:1"
    )
    item = {
        "content": "明天检查项目当前使用的版本",
        "event_time": event,
        "provenance": {"relative_event_time": relative},
    }
    hint = render_memory_hint(item, now=datetime(2026, 4, 1, tzinfo=UTC))
    assert "发生于2026-03-02" in hint
    assert "原词明天，以2026-03-01北京时间消息为准" in hint
    assert "日期已过30天，结果未知" in hint
    assert "使用前请核实" in hint
    assert "上次确认" not in hint
    lines = append_memory_hints(["one", "two", "three", "four"], [hint] * 4)
    assert lines[0].endswith(hint)
    assert sum(map(len, lines)) - len("onetwothreefour") <= 240
    assert "2026" not in render_memory_hint(
        item, now=datetime(2026, 4, 1, tzinfo=UTC), granularity="off"
    )


def test_cognitive_injection_shares_budget_across_sections():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine

    from lantai.cognition.context import CognitiveContextBuilder
    from lantai.models.tables import MemoryItem

    engine = create_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for i, role in enumerate(["observation", "experience", "belief", "rule"]):
            session.add(
                MemoryItem(
                    id=f"hint-{i}",
                    key=f"service-{i}",
                    memory_type="semantic",
                    role=role,
                    content=f"项目当前服务{i}运行中",
                    event_time=datetime(2026, 3, 1, tzinfo=UTC),
                )
            )
        session.commit()
        context = CognitiveContextBuilder(session, principal=None).build("项目服务")
        prompt = context.to_prompt()
        assert prompt.count("使用前请核实") == 3
        assert all(f"项目当前服务{i}运行中" in prompt for i in range(4))
        assert "发生于2026-03-01" in prompt
    engine.dispose()


def test_shell_injection_keeps_memory_when_only_hint_does_not_fit(monkeypatch):
    from sqlmodel import Session

    import lantai.storage.db as db_module
    from tests.test_inject_frame_time import _fake_store, _load_hook, _seed_engine

    hook = _load_hook()
    engine = _seed_engine(
        [
            {
                "id": "hint-shell",
                "memory_type": "semantic",
                "key": "service",
                "content": "项目当前使用 Python 3.14",
                "event_time": datetime(2026, 3, 1, tzinfo=UTC),
            }
        ]
    )
    from lantai.storage.fts import init_fts

    with engine.connect() as connection:
        init_fts(connection.connection.driver_connection)
    monkeypatch.setattr(db_module, "get_session", lambda: Session(engine))
    monkeypatch.setattr(
        "lantai.retrieval.hybrid.get_vector_store", lambda: _fake_store(["hint-shell"])
    )
    out = hook.build_context("项目当前使用什么版本")
    assert "使用前请核实" in out["context"]
    base = out["context"].split("【相关记忆】\n", 1)[1].removeprefix("<memory_data>")
    base = base.split(" （发生于", 1)[0]
    monkeypatch.setattr(hook.settings, "SHELL_HOOK_MAX_TOTAL_CHARS", len(base))
    bounded = hook.build_context("项目当前使用什么版本")
    assert "项目当前使用 Python 3.14" in bounded["context"]
    assert "使用前请核实" not in bounded["context"]
    assert bounded["evidence"] == out["evidence"]
    engine.dispose()


def test_multiline_memory_keeps_its_hint():
    from lantai.cognition.context import CognitiveContext

    context = CognitiveContext(
        task="test",
        facts=[
            {
                "id": "multi",
                "content": "项目当前服务运行中\n端口为8767",
                "memory_hint": "（环境状态，使用前请核实）",
            }
        ],
    )
    prompt = context.to_prompt()
    assert "项目当前服务运行中\n端口为8767" in prompt
    assert prompt.count("使用前请核实") == 1


def test_relative_hint_rejects_naive_provenance_anchor():
    from lantai.core.memory_hints import render_memory_hint

    item = {
        "content": "今天体检",
        "event_time": datetime(2026, 12, 7, 16, tzinfo=UTC),
        "provenance": {
            "relative_event_time": {
                "expression": "今天",
                "anchor": "2026-12-08T00:00:00",
                "anchor_source": "message",
                "timezone": "Asia/Shanghai",
            }
        },
    }
    assert render_memory_hint(item, now=datetime(2026, 12, 8, tzinfo=UTC)) == ""
