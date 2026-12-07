"""Message-time anchored extraction; all date calculations execute without mocks."""

from datetime import UTC, datetime

import pytest

from tests.test_genglou_ingest import ingest_env


def test_relative_date_uses_message_local_day_not_ingestion_day():
    from lantai.core.time_precision import extract_relative_event_time

    event, precision, provenance = extract_relative_event_time(
        "明天上午9点去体检",
        message_time=datetime(2026, 12, 31, 16, 30, tzinfo=UTC),
        source="conversation:message-1",
    )
    assert event == datetime(2027, 1, 1, 16, tzinfo=UTC)
    assert precision == "day"
    assert provenance == {
        "expression": "明天",
        "anchor": "2026-12-31T16:30:00.000000+00:00",
        "anchor_source": "conversation:message-1",
        "timezone": "Asia/Shanghai",
    }


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("今天开会", 8),
        ("今晚早睡", 8),
        ("明晚聚餐", 9),
        ("昨天搬家", 7),
        ("昨晚停机", 7),
        ("前天复诊", 6),
        ("后天交付", 10),
    ],
)
def test_closed_vocabulary(text, day):
    from lantai.core.time_precision import extract_relative_event_time

    event, precision, _ = extract_relative_event_time(
        text, message_time=datetime(2026, 12, 8, 4, tzinfo=UTC), source="dialogue"
    )
    assert event.isoformat() == f"2026-12-{day - 1:02d}T16:00:00+00:00"
    assert precision == "day"


@pytest.mark.parametrize(
    "text",
    [
        "明天体检，今晚早睡",
        "明天或明天再决定",
        "明天或下周三",
        "5月6日体检",
        "明天和5月6日体检",
        "下周三答辩",
        "大后天出发",
        "明天或后日",
        "明天或次日",
        "明天或三天后体检",
        "明天或五月六日体检",
        "说明天气变化",
        "后天性疾病",
        "明天或一周后体检",
        "明天或月末体检",
        "明天或下旬体检",
    ],
)
def test_ambiguous_or_unsupported_dates_abstain(text):
    from lantai.core.time_precision import extract_relative_event_time

    assert extract_relative_event_time(
        text, message_time=datetime(2026, 12, 8, tzinfo=UTC), source="dialogue"
    ) == (None, "", {})
    from lantai.ingestion.dialogue import prepare_dialogue

    prepared = prepare_dialogue("记住：" + text, created_at=datetime(2026, 12, 8, tzinfo=UTC))
    assert "event_time" not in prepared.origin_extra


@pytest.mark.parametrize(
    ("anchor", "source"),
    [
        (None, "dialogue"),
        (datetime(2026, 12, 8), "dialogue"),
        (datetime(2026, 12, 8, tzinfo=UTC), ""),
    ],
)
def test_no_trusted_anchor_abstains(anchor, source):
    from lantai.core.time_precision import extract_relative_event_time

    assert extract_relative_event_time("明天体检", message_time=anchor, source=source) == (
        None,
        "",
        {},
    )


def test_dialogue_preparation_preserves_source_and_original_text():
    from lantai.ingestion.dialogue import prepare_dialogue

    prepared = prepare_dialogue(
        "记住：明天上午9点体检",
        created_at=datetime(2026, 12, 31, 16, 30, tzinfo=UTC),
        source="session-import",
        session_id="session-1",
    )
    assert prepared.text == "记住：明天上午9点体检"
    assert prepared.origin_extra["event_time"] == "2027-01-01T16:00:00.000000+00:00"
    assert prepared.origin_extra["relative_event_time"]["anchor_source"] == "session-import"


def test_dialogue_without_message_time_never_uses_database_clock():
    from lantai.ingestion.dialogue import prepare_dialogue

    prepared = prepare_dialogue("记住：明天上午9点体检")
    assert "event_time" not in prepared.origin_extra
    assert prepared.origin_extra["event_time_extract_failed"] is True


def test_dialogue_mixed_explicit_and_relative_dates_are_not_bound_to_one_event():
    from lantai.ingestion.dialogue import prepare_dialogue

    prepared = prepare_dialogue(
        "记住：2026年5月6日体检，明天复查", created_at=datetime(2026, 5, 1, tzinfo=UTC)
    )
    assert "event_time" not in prepared.origin_extra


@pytest.mark.parametrize(
    ("text", "expected", "precision"),
    [
        ("2026-05-06 体检", "2026-05-06T00:00:00+00:00", "day"),
        ("2026年5月6日体检", "2026-05-06T00:00:00+00:00", "day"),
        ("2026年毕业", "2026-01-01T00:00:00+00:00", "year"),
    ],
)
def test_existing_explicit_utc_dates_are_unchanged(text, expected, precision):
    from lantai.core.time_precision import extract_explicit_event_time
    from lantai.ingestion.dialogue import prepare_dialogue

    event, actual_precision = extract_explicit_event_time(text)
    assert (event.isoformat(), actual_precision) == (expected, precision)
    prepared = prepare_dialogue("记住：" + text, created_at=datetime(2026, 12, 8, tzinfo=UTC))
    assert datetime.fromisoformat(prepared.origin_extra["event_time"]).isoformat() == expected
    assert prepared.origin_extra["event_time_precision"] == precision


@pytest.mark.usefixtures("ingest_env")
def test_delayed_dialogue_import_keeps_relative_provenance_through_promotion():
    from sqlmodel import select

    from lantai.evolution.promoter import apply_proposal
    from lantai.evolution.proposer import propose_from_candidate
    from lantai.ingestion.dialogue import ingest_dialogue
    from lantai.models.tables import MemoryItem, RawDocument
    from lantai.storage import db

    text = "记住：明天上午9点体检"
    result = ingest_dialogue(
        text,
        source="session-import",
        session_id="session-1",
        created_at=datetime(2026, 3, 1, 4, tzinfo=UTC),
    )
    proposal = propose_from_candidate(
        result["candidate_id"], {"decision": "working_only", "novelty": 0.9, "conflicts": []}
    )
    assert apply_proposal(proposal.id)["ok"] is True
    with db.get_session() as session:
        memory = session.exec(select(MemoryItem)).one()
        assert memory.event_time == datetime(2026, 3, 1, 16, tzinfo=UTC)
        assert memory.event_time_precision == "day"
        assert (
            memory.provenance["relative_event_time"]["anchor"] == "2026-03-01T04:00:00.000000+00:00"
        )
        assert memory.provenance["origin_source"] == "session-import"
        assert session.exec(select(RawDocument)).one().content == text


@pytest.mark.usefixtures("ingest_env")
@pytest.mark.parametrize("kind", ["update", "merge"])
@pytest.mark.parametrize("mode", ["relative", "explicit", "none", "empty"])
def test_relative_update_keeps_date_and_source_paired(kind, mode):
    from lantai.core.time_precision import extract_relative_event_time
    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryItem, MemoryProposal
    from lantai.storage import db

    old_event, _, old_source = extract_relative_event_time(
        "今天", message_time=datetime(2026, 1, 1, tzinfo=UTC), source="old"
    )
    event, precision, source = extract_relative_event_time(
        "明天", message_time=datetime(2026, 3, 1, tzinfo=UTC), source="new"
    )
    relative = mode == "relative"
    dated = mode in ("relative", "explicit")
    if mode == "explicit":
        event = datetime(2027, 1, 10, tzinfo=UTC)
    content = {
        "relative": "明天体检",
        "explicit": "2027年1月10日体检",
        "none": "体检已取消",
        "empty": "",
    }[mode]
    with db.get_session() as session:
        session.add(
            MemoryItem(
                id="relative-target",
                key="exam",
                memory_type="semantic",
                content="今天体检",
                event_time=old_event,
                event_time_precision="day",
                provenance={"relative_event_time": old_source},
            )
        )
        session.add(
            MemoryProposal(
                id="relative-proposal",
                proposal_type=kind,
                target_memory_id="relative-target",
                proposed_patch={
                    "key": "exam",
                    "content": content,
                    **(
                        {"event_time": event.isoformat(), "event_time_precision": precision}
                        if dated
                        else {}
                    ),
                },
                provenance={"relative_event_time": source} if relative else {},
            )
        )
        session.commit()
    result = apply_proposal("relative-proposal")
    assert result["ok"] is not (mode == "empty" and kind == "update")
    with db.get_session() as session:
        memory = session.get(MemoryItem, "relative-target")
        if mode == "empty":
            assert memory.event_time == old_event
            assert memory.provenance["relative_event_time"] == old_source
        else:
            assert memory.event_time == (event if dated else None)
            assert memory.event_time_precision == ("day" if dated else "")
            assert memory.provenance.get("relative_event_time") == (source if relative else None)


@pytest.mark.usefixtures("ingest_env")
@pytest.mark.parametrize("kind", ["update", "merge"])
@pytest.mark.parametrize("corruption", ["naive", "event_mismatch", "ambiguous"])
def test_relative_update_rejects_invalid_pair_without_changing_memory(kind, corruption):
    from lantai.core.time_precision import extract_relative_event_time
    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryItem, MemoryProposal
    from lantai.storage import db

    event, precision, source = extract_relative_event_time(
        "明天", message_time=datetime(2026, 3, 1, tzinfo=UTC), source="new"
    )
    if corruption == "naive":
        source["anchor"] = "2026-03-01T00:00:00"
    with db.get_session() as session:
        session.add(
            MemoryItem(id="relative-target", key="exam", memory_type="semantic", content="原始记录")
        )
        session.add(
            MemoryProposal(
                id="relative-proposal",
                proposal_type=kind,
                target_memory_id="relative-target",
                proposed_patch={
                    "key": "exam",
                    "content": "明天或三天后体检" if corruption == "ambiguous" else "明天体检",
                    "event_time": "2026-01-01T00:00:00+00:00"
                    if corruption == "event_mismatch"
                    else event.isoformat(),
                    "event_time_precision": precision,
                },
                provenance={"relative_event_time": source},
            )
        )
        session.commit()
    assert not apply_proposal("relative-proposal")["ok"]
    with db.get_session() as session:
        assert session.get(MemoryItem, "relative-target").content == "原始记录"
        assert session.get(MemoryProposal, "relative-proposal").status == "rejected"


@pytest.mark.usefixtures("ingest_env")
@pytest.mark.parametrize("kind", ["update", "merge"])
@pytest.mark.parametrize("invalid", [123, "0001-01-01T00:00:00+14:00"])
def test_relative_to_explicit_update_rejects_invalid_datetime(kind, invalid):
    from lantai.core.time_precision import extract_relative_event_time
    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryItem, MemoryProposal
    from lantai.storage import db

    event, precision, source = extract_relative_event_time(
        "今天", message_time=datetime(2026, 3, 1, tzinfo=UTC), source="old"
    )
    with db.get_session() as session:
        session.add(
            MemoryItem(
                id="relative-target",
                key="exam",
                memory_type="semantic",
                content="今天体检",
                event_time=event,
                event_time_precision=precision,
                provenance={"relative_event_time": source},
            )
        )
        session.add(
            MemoryProposal(
                id="relative-proposal",
                proposal_type=kind,
                target_memory_id="relative-target",
                proposed_patch={
                    "key": "exam",
                    "content": "改为完整日期体检",
                    "event_time": invalid,
                    "event_time_precision": "day",
                },
            )
        )
        session.commit()
    assert not apply_proposal("relative-proposal")["ok"]
    with db.get_session() as session:
        memory = session.get(MemoryItem, "relative-target")
        assert memory.content == "今天体检"
        assert memory.event_time == event
        assert session.get(MemoryProposal, "relative-proposal").status == "rejected"
