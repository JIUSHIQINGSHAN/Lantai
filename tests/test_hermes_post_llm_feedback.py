"""Real hook -> wire parser -> SQLite attribution/feedback smoke tests."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import select

from lantai.models.tables import (
    ActionOutcome,
    FailureRecord,
    MemoryItem,
    MemoryUsageFeedback,
    RetrievalEvent,
)
from lantai.observability.retrieval_log import log_retrieval

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def plugin():
    spec = importlib.util.spec_from_file_location(
        "lantai_b2_plugin", ROOT / "hermes-plugin/lantai-hook/__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def wire(plugin, param_env, monkeypatch):
    factory, _ = param_env
    from scripts import shell_hook

    with factory() as session:
        session.add_all(
            [
                MemoryItem(id="peanut", content="我对花生过敏", importance=0.7),
                MemoryItem(id="tea", content="我喜欢龙井茶", importance=0.7),
            ]
        )
        session.commit()
    event_id = log_retrieval(
        "适合吃什么？",
        [{"memory": {"id": mid}, "score": 0.9} for mid in ("peanut", "tea")],
        latency_ms=1,
        session_id="s1",
    )
    frames = []

    def exchange(proc, line, timeout):
        frame = json.loads(line)
        frames.append(frame)
        if frame.get("type") in {"dialogue", "checkpoint_write"}:
            return b"{}"
        return json.dumps(shell_hook._dispatch_one(line.decode())).encode()

    monkeypatch.setattr(plugin, "_ensure_proc", lambda: object())
    monkeypatch.setattr(plugin, "_wait_ready", lambda: True)
    monkeypatch.setattr(plugin, "_request_line", exchange)
    monkeypatch.setattr(plugin, "_call_checkpoint", lambda: None)
    monkeypatch.setattr(
        plugin,
        "_call_hook",
        lambda *a, **kw: {
            "context": "我对花生过敏；我喜欢龙井茶",
            "event_id": event_id,
            "evidence": [{"id": "peanut"}, {"id": "tea"}],
        },
    )
    return factory, event_id, frames


def test_actual_use_is_separate_from_injection_and_never_penalizes(plugin, wire):
    factory, event_id, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(
        session_id="s1", turn_id="t1", assistant_response="请避开花生，选择其他食物。"
    )
    assert frames == [], "post callback must only buffer, before veto is known"
    plugin._on_session_end(session_id="s1", turn_id="t1")
    with factory() as session:
        observations = session.exec(select(MemoryUsageFeedback)).all()
        assert {fb.memory_id: fb.used for fb in observations} == {"peanut": True, "tea": False}
        for mid in ("peanut", "tea"):
            memory = session.get(MemoryItem, mid)
            assert memory.injection_count == 1
            assert memory.use_count == memory.helpful_count == 0
            assert memory.importance == pytest.approx(0.7)
        assert session.exec(select(FailureRecord)).all() == []
    use_frame = next(f for f in frames if f.get("type") == "use_check")
    assert use_frame["event_id"] == event_id
    assert use_frame["evidence_ids"] == ["peanut", "tea"]
    # Replay through the real protocol, not a mock of attribution or persistence.
    from scripts.shell_hook import _dispatch_one

    _dispatch_one(json.dumps(use_frame))
    with factory() as session:
        assert len(session.exec(select(MemoryUsageFeedback)).all()) == 2


def test_kaogong_report_shows_observation_without_using_it_as_score(plugin, wire):
    from lantai.cognition.kaogong import KaogongEngine

    factory, _, _ = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(session_id="s1", turn_id="t1", assistant_response="避开花生。")
    plugin._on_session_end(session_id="s1", turn_id="t1")
    report = KaogongEngine(principal=SimpleNamespace(is_admin=True)).run_cycle()
    assert report["answer_use"] == [
        {"memory_id": "peanut", "observed_count": 1, "used_signal": 1},
        {"memory_id": "tea", "observed_count": 1, "used_signal": 0},
    ]
    assert report["demoted"] == report["promoted_longterm"] == 0
    with factory() as session:
        assert session.get(MemoryItem, "peanut").importance == pytest.approx(0.7)
        memory = session.get(MemoryItem, "tea")
        memory.user_id = "other"
        session.add(memory)
        session.commit()
    restricted = KaogongEngine(principal=SimpleNamespace(user_id="default")).run_cycle()
    assert [row["memory_id"] for row in restricted["answer_use"]] == ["peanut"]


def test_explicit_positive_feedback_does_not_invent_user_rejection(plugin, wire):
    factory, _, _ = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(
        session_id="s1",
        turn_id="t1",
        assistant_response="避开花生。",
        feedback={"peanut": {"helped": True}},
    )
    plugin._on_session_end(session_id="s1", turn_id="t1")
    with factory() as session:
        memory = session.get(MemoryItem, "peanut")
        assert memory.use_count == memory.helpful_count == 1
        assert memory.importance == pytest.approx(0.8)
        assert session.exec(select(FailureRecord)).all() == []
        assert session.exec(select(ActionOutcome)).all() == []


@pytest.mark.parametrize("flags", [{"helped": False}, {"user_accepted": False}])
def test_only_explicit_negative_feedback_penalizes(plugin, wire, flags):
    factory, _, _ = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(
        session_id="s1",
        turn_id="t1",
        assistant_response="请避开花生。",
        feedback={"peanut": flags, "outside": {"helped": True}},
    )
    plugin._on_session_end(session_id="s1", turn_id="t1")
    from scripts.shell_hook import _dispatch_one

    frame = next(frame for frame in wire[2] if frame.get("type") == "use_check")
    _dispatch_one(json.dumps(frame))
    with factory() as session:
        memory = session.get(MemoryItem, "peanut")
        assert memory.use_count == 1
        assert memory.importance == pytest.approx(0.65)
        assert len(session.exec(select(FailureRecord)).all()) == 1
        assert session.get(MemoryItem, "tea").use_count == 0


def test_veto_after_post_never_records_answer_or_feedback(plugin, wire):
    factory, event_id, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(
        session_id="s1",
        turn_id="t1",
        assistant_response="花生拦截提示",
        feedback={"peanut": {"helped": False}},
    )
    plugin._on_session_end(
        session_id="s1", turn_id="t1", turn_exit_reason="blocked_by_plugin_pre_llm_call"
    )
    plugin._on_post_llm_call(session_id="s1", turn_id="t1", assistant_response="花生迟到回复")
    plugin._on_session_end(session_id="s1", turn_id="t1")
    assert [frame["type"] for frame in frames] == ["retrieval_veto"]
    with factory() as session:
        assert session.get(RetrievalEvent, event_id).receipt_status == "vetoed"
        assert session.exec(select(MemoryUsageFeedback)).all() == []
        assert session.get(MemoryItem, "peanut").injection_count == 0
    from lantai.observability.retrieval_log import record_answer_use

    assert record_answer_use(event_id, ["peanut"], "花生")["ok"] is False


def test_response_budget_cannot_evict_event_needed_for_veto(plugin, wire):
    factory, event_id, frames = wire
    plugin._on_pre_llm_call(user_message="问" * 190_000, session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(session_id="s1", turn_id="t1", assistant_response="答" * 20_000)
    plugin._on_session_end(
        session_id="s1", turn_id="t1", turn_exit_reason="blocked_by_plugin_pre_llm_call"
    )
    assert [frame["type"] for frame in frames] == ["retrieval_veto"]
    with factory() as session:
        assert session.get(RetrievalEvent, event_id).query_text == ""
        assert session.get(RetrievalEvent, event_id).query_norm_hash == ""


@pytest.mark.parametrize("platform", ["cron", "subagent"])
def test_readonly_platform_all_three_callbacks_write_nothing(plugin, wire, platform):
    factory, _, frames = wire
    plugin._on_pre_llm_call(
        user_message="适合吃什么？", session_id="s1", turn_id="t1", platform=platform
    )
    plugin._on_post_llm_call(
        session_id="s1",
        turn_id="t1",
        assistant_response="花生",
        platform=platform,
        feedback={"peanut": {"helped": False}},
    )
    plugin._on_session_end(session_id="s1", turn_id="t1", platform=platform)
    assert frames == []
    with factory() as session:
        assert session.exec(select(MemoryUsageFeedback)).all() == []


@pytest.mark.parametrize("origin", ["process_notification", "delegation_result"])
def test_notification_cannot_attach_to_pending_primary_turn(plugin, wire, origin):
    factory, _, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._plugin_ctx = SimpleNamespace(turn_origin=lambda: origin)
    # Even an accidentally reused turn ID must not taint a primary turn.
    plugin._on_post_llm_call(
        session_id="s1",
        turn_id="t1",
        assistant_response="花生",
        platform="cli",
        feedback={"peanut": {"helped": False}},
    )
    plugin._on_session_end(session_id="s1", turn_id="t1", platform="cli")
    assert frames == []
    plugin._plugin_ctx = None
    plugin._on_session_end(session_id="s1", turn_id="t1")
    assert not any(frame.get("type") == "use_check" for frame in frames)
    with factory() as session:
        assert session.exec(select(MemoryUsageFeedback)).all() == []


@pytest.mark.parametrize(
    "post",
    [
        {"session_id": "other", "turn_id": "t1"},
        {"session_id": "s1", "turn_id": "other"},
        {"session_id": "s1"},
        {"turn_id": "t1"},
        {"session_id": [], "turn_id": "t1"},
    ],
)
def test_missing_or_mismatched_turn_does_not_guess(plugin, wire, post):
    factory, _, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(assistant_response="花生", **post)
    plugin._on_session_end(session_id="s1", turn_id="t1")
    assert not any(frame.get("type") == "use_check" for frame in frames)
    with factory() as session:
        assert session.exec(select(MemoryUsageFeedback)).all() == []


@pytest.mark.parametrize("answer", [None, "", "   ", [], {"text": "花生"}])
def test_missing_or_nontext_answer_skips_observation(plugin, wire, answer):
    _, _, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(session_id="s1", turn_id="t1", assistant_response=answer)
    plugin._on_session_end(session_id="s1", turn_id="t1")
    assert not any(frame.get("type") == "use_check" for frame in frames)


def test_post_does_not_create_buffer_for_sessionless_turn(plugin, wire):
    plugin._on_post_llm_call(turn_id="t1", assistant_response="花生")
    plugin._on_session_end()
    assert plugin._session_buffers == {}
    assert wire[2] == []


def test_response_is_attached_to_exact_turn_with_multiple_pending(plugin, wire, monkeypatch):
    factory, _, frames = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    other_event = log_retrieval("其他事情", [], latency_ms=1, session_id="s1")
    monkeypatch.setattr(plugin, "_call_hook", lambda *a, **kw: {"event_id": other_event})
    plugin._on_pre_llm_call(user_message="接下来聊其他事情", session_id="s1", turn_id="t2")
    plugin._on_post_llm_call(session_id="s1", turn_id="t1", assistant_response="花生")
    plugin._on_session_end(
        session_id="s1", turn_id="t2", turn_exit_reason="blocked_by_plugin_pre_llm_call"
    )
    checks = [frame for frame in frames if frame.get("type") == "use_check"]
    assert len(checks) == 1 and checks[0]["response"] == "花生"
    with factory() as session:
        assert {fb.memory_id: fb.used for fb in session.exec(select(MemoryUsageFeedback))} == {
            "peanut": True,
            "tea": False,
        }


def test_answer_after_first_thousand_characters_is_still_checked(plugin, wire):
    factory, _, _ = wire
    plugin._on_pre_llm_call(user_message="适合吃什么？", session_id="s1", turn_id="t1")
    plugin._on_post_llm_call(
        session_id="s1", turn_id="t1", assistant_response="说明。" * 400 + "避开花生。"
    )
    plugin._on_session_end(session_id="s1", turn_id="t1")
    with factory() as session:
        fb = session.exec(
            select(MemoryUsageFeedback).where(MemoryUsageFeedback.memory_id == "peanut")
        ).one()
        assert fb.used is True


@pytest.mark.parametrize(
    ("content", "answer", "expected"),
    [
        ("内存为３２ＧＢ", "建议保留32GB内存。", True),
        ("我用Python", "使用Python处理数据。", True),
        ("我用Rust", "a crust is bread", False),
        ("人数是3", "还有3人参加。", True),
        ("内存32GB", "内存是132GB", False),
        ("我喜欢编程", "我喜欢旅行", False),
    ],
)
def test_real_lexical_attribution_boundaries(wire, content, answer, expected):
    from lantai.observability.retrieval_log import backfill_used_ids, record_answer_use

    factory, event_id, _ = wire
    with factory() as session:
        memory = session.get(MemoryItem, "peanut")
        memory.content = content
        session.add(memory)
        session.commit()
    backfill_used_ids(event_id, ["peanut"])
    result = record_answer_use(event_id, ["peanut"], answer)
    assert result["used_ids"] == (["peanut"] if expected else [])


@pytest.mark.parametrize("state", ["pending", "missed", "vetoed"])
def test_service_refuses_unacknowledged_events(wire, state):
    from lantai.observability.retrieval_log import record_answer_use

    factory, event_id, _ = wire
    with factory() as session:
        event = session.get(RetrievalEvent, event_id)
        event.receipt_status = state
        session.add(event)
        session.commit()
    assert record_answer_use(event_id, ["peanut"], "花生")["ok"] is False
    with factory() as session:
        assert session.exec(select(MemoryUsageFeedback)).all() == []


def test_service_ignores_uninjected_ids_and_archived_memories(wire):
    from lantai.observability.retrieval_log import backfill_used_ids, record_answer_use

    factory, event_id, _ = wire
    backfill_used_ids(event_id, ["peanut"])
    assert record_answer_use(event_id, ["tea", "outside"], "龙井茶")["used_ids"] == []
    with factory() as session:
        memory = session.get(MemoryItem, "peanut")
        memory.status = "archived"
        session.add(memory)
        session.commit()
    assert record_answer_use(event_id, ["peanut"], "花生")["used_ids"] == []
    with factory() as session:
        assert session.exec(select(MemoryUsageFeedback)).all() == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": None},
        {"evidence_ids": []},
        {"evidence_ids": "peanut"},
        {"evidence_ids": [False]},
        {"response": None},
        {"response": []},
        {"response": "x" * 200_001},
        {"feedback": []},
        {"feedback": {"outside": {"helped": True}}},
        {"feedback": {"peanut": {"helped": "false"}}},
    ],
)
def test_invalid_use_check_never_becomes_query(overrides):
    from lantai.integrations.host_protocol import parse_host_request

    frame = {
        "type": "use_check",
        "event_id": "event",
        "evidence_ids": ["peanut"],
        "response": "花生",
        "query": "must not retrieve",
    }
    frame.update(overrides)
    assert parse_host_request(json.dumps(frame)) is None
