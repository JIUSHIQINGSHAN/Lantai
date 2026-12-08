"""Lifecycle callbacks through the actual protocol and isolated SQLite."""

import importlib.util
import json
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.core.settings import settings
from lantai.models.tables import (
    DocumentChunk,
    MemoryCandidate,
    MemoryItem,
    MemoryProposal,
    RawDocument,
    RetrievalEvent,
)
from lantai.services.checkpoint_service import (
    get_checkpoint,
    get_latest_checkpoint,
    write_session_checkpoint,
)
from lantai.storage import db

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'lifecycle.db'}", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)

    def factory():
        return Session(engine)

    monkeypatch.setattr(db, "get_session", factory)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(settings, "API_KEY", "test-hook-key")
    monkeypatch.setattr(settings, "LANTAI_HOME", str(tmp_path))
    monkeypatch.setenv("LANTAI_HOME", str(tmp_path))
    monkeypatch.delenv("LANTAI_HOST", raising=False)
    plugin = load_module("a2_plugin", ROOT / "hermes-plugin/lantai-hook/__init__.py")
    hook = load_module("a2_shell_hook", ROOT / "scripts/shell_hook.py")
    frames = []

    def exchange(proc, line, timeout):
        frames.append(json.loads(line))
        return json.dumps(hook._handle_one(line.decode("utf-8"))).encode("utf-8")

    monkeypatch.setattr(plugin, "_ensure_proc", lambda: object())
    monkeypatch.setattr(plugin, "_wait_ready", lambda: True)
    monkeypatch.setattr(plugin, "_request_line", exchange)
    hooks = {}

    class Context:
        def register_hook(self, name, callback):
            hooks[name] = callback

    with monkeypatch.context() as registration:
        registration.setattr(
            plugin.threading, "Thread", lambda **kw: type("T", (), {"start": lambda _: None})()
        )
        plugin.register(Context())
    yield plugin, hook, hooks, factory, frames
    engine.dispose()


def seed_session(factory, sid):
    write_session_checkpoint(sid, {"cp_active_intent": f"work for {sid}"})
    with factory() as session:
        session.add(
            RawDocument(
                id=f"doc-{sid}",
                source_type="dialogue",
                source_id="hermes",
                url="",
                title="private original",
                content="private original",
                content_hash=sid,
            )
        )
        session.add(
            MemoryCandidate(
                id=f"cand-{sid}",
                document_id=f"doc-{sid}",
                session_id=sid,
                user_id="default",
                summary="private original",
                status="pending_review",
            )
        )
        session.add(
            DocumentChunk(
                id=f"chunk-{sid}", document_id=f"doc-{sid}", chunk_index=0, text="private original"
            )
        )
        session.add(
            RetrievalEvent(
                id=f"event-{sid}",
                session_id=sid,
                trace_id=sid,
                query_text="private original",
                query_norm_hash="private hash",
                param_snapshot_hash="params",
                used_ids=["m1"],
            )
        )
        session.commit()


def test_registered_delete_cleans_exact_session_without_flushing(lifecycle):
    plugin, _, hooks, factory, frames = lifecycle
    seed_session(factory, "sess-10")
    seed_session(factory, "sess-1")
    plugin._buffer_turn("sess-1", "must never be flushed")
    plugin._buffer_turn("sess-10", "keep this buffered")
    plugin._mark_checkpoint_injected("sess-1")

    hooks["on_session_delete"](session_id="sess-1", reason="delete", profile="default")
    hooks["on_session_delete"](session_id="sess-1", reason="delete", profile="default")

    assert get_checkpoint("sess-1") is None
    assert get_latest_checkpoint()["session_id"] == "sess-10"
    assert "sess-1" not in plugin._session_buffers
    assert "sess-1" not in plugin._session_turns
    assert "sess-1" not in plugin._checkpoint_injected
    assert plugin._session_buffers["sess-10"][0]["text"] == "keep this buffered"
    assert all(frame["type"] == "session_purge" for frame in frames)
    with factory() as session:
        assert session.get(MemoryCandidate, "cand-sess-1") is None
        assert session.get(RawDocument, "doc-sess-1") is None
        assert session.get(DocumentChunk, "chunk-sess-1") is None
        event = session.get(RetrievalEvent, "event-sess-1")
        assert (event.query_text, event.query_norm_hash, event.used_ids, event.receipt_status) == (
            "",
            "",
            [],
            "vetoed",
        )
        assert session.get(RawDocument, "doc-sess-10").content == "private original"
        assert session.get(MemoryCandidate, "cand-sess-10").status == "pending_review"
        assert session.get(RetrievalEvent, "event-sess-10").query_text == "private original"


@pytest.mark.parametrize("reason", ["archive", "empty_sweep", "unknown", ""])
def test_non_destructive_reasons_preserve_everything(lifecycle, reason):
    plugin, _, hooks, factory, frames = lifecycle
    seed_session(factory, "sess-keep")
    plugin._buffer_turn("sess-keep", "keep buffered")
    hooks["on_session_delete"](session_id="sess-keep", reason=reason, deleted_ids=["sess-keep"])
    assert frames == []
    assert get_checkpoint("sess-keep") is not None
    assert plugin._session_buffers["sess-keep"][0]["text"] == "keep buffered"
    with factory() as session:
        assert session.get(MemoryCandidate, "cand-sess-keep") is not None
        assert session.get(RawDocument, "doc-sess-keep").content == "private original"
        assert session.get(RetrievalEvent, "event-sess-keep").query_text == "private original"


@pytest.mark.parametrize("reason", ["delete", "prune", "ghost_prune", "profile_repair"])
def test_bulk_deletion_validates_and_deduplicates_exact_ids(lifecycle, reason):
    _, hook, hooks, factory, frames = lifecycle
    for sid in ["parent", "child", "neighbor"]:
        seed_session(factory, sid)
    hooks["on_session_delete"](
        session_id="parent",
        reason=reason,
        deleted_ids=["child", "parent", "child", None, 4, {}, " neighbor", "", "a\nb", "x" * 129],
    )
    assert [frame["session_id"] for frame in frames] == ["parent", "child"]
    assert get_checkpoint("parent") is None
    assert get_checkpoint("child") is None
    assert get_checkpoint("neighbor") is not None
    for sid in [None, 5, {}, "", " neighbor", "neighbor ", "a\nb", "x" * 129]:
        assert hook._handle_one(json.dumps({"type": "session_purge", "session_id": sid})) == {}
    assert get_checkpoint("neighbor") is not None


def test_shared_sources_and_formal_memory_are_retained_for_review(lifecycle):
    _, _, hooks, factory, _ = lifecycle
    seed_session(factory, "sess-delete")
    with factory() as session:
        session.add(
            MemoryCandidate(
                id="other-candidate",
                document_id="doc-sess-delete",
                session_id="other",
                status="pending_review",
                summary="shared original",
                user_id="default",
            )
        )
        session.add(
            MemoryItem(
                id="formal",
                session_id="sess-delete",
                user_id="default",
                content="allergy fact",
                source_ids=["doc-sess-delete"],
                tree_path="/already-organized",
            )
        )
        session.add(
            MemoryProposal(
                id="pending-proposal",
                candidate_id="cand-sess-delete",
                proposal_type="add",
                proposed_patch={"content": "private original"},
                evidence_ids=["doc-sess-delete"],
            )
        )
        session.commit()
    hooks["on_session_delete"](session_id="sess-delete", reason="delete")
    hooks["on_session_delete"](session_id="sess-delete", reason="delete")
    with factory() as session:
        assert session.get(RawDocument, "doc-sess-delete").content == "private original"
        assert session.get(MemoryCandidate, "other-candidate").summary == "shared original"
        memory = session.get(MemoryItem, "formal")
        assert (memory.content, memory.status) == ("allergy fact", "active")
        assert memory.provenance["deleted_source_sessions"] == ["sess-delete"]
        assert session.get(MemoryProposal, "pending-proposal").status == "rejected"
    from lantai.services.work_item_service import list_work_items

    items = list_work_items().items
    review = [item for item in items if item.source_id == "formal"]
    assert len(review) == 1
    assert review[0].reason == "来源会话已删除，等待人工复核"


def test_formal_memory_source_documents_are_never_cascade_deleted(lifecycle):
    _, _, hooks, factory, _ = lifecycle
    seed_session(factory, "origin")
    with factory() as session:
        session.add(
            MemoryItem(
                id="derived", user_id="default", content="preserved fact", source_ids=["doc-origin"]
            )
        )
        session.commit()
    hooks["on_session_delete"](session_id="origin", reason="delete")
    with factory() as session:
        assert session.get(RawDocument, "doc-origin") is not None
        assert session.get(MemoryItem, "derived").provenance["deleted_source_sessions"] == [
            "origin"
        ]


@pytest.mark.parametrize("status", ["fastpath", "gated"])
def test_unpromoted_candidates_are_removed_regardless_of_ingestion_status(lifecycle, status):
    _, _, hooks, factory, _ = lifecycle
    seed_session(factory, "unpromoted")
    with factory() as session:
        candidate = session.get(MemoryCandidate, "cand-unpromoted")
        candidate.status = status
        session.add(candidate)
        session.add(
            MemoryProposal(
                id="awaiting",
                candidate_id=candidate.id,
                proposal_type="add",
                status="approved",
                proposed_patch={"content": "private original"},
            )
        )
        session.commit()
    hooks["on_session_delete"](session_id="unpromoted", reason="delete")
    with factory() as session:
        assert session.get(MemoryCandidate, "cand-unpromoted") is None
        assert session.get(RawDocument, "doc-unpromoted") is None
        assert session.get(DocumentChunk, "chunk-unpromoted") is None
        assert session.get(MemoryProposal, "awaiting").status == "rejected"


@pytest.mark.parametrize("reference", ["candidate", "applied_proposal"])
def test_promoted_candidate_sources_remain_available(lifecycle, reference):
    _, _, hooks, factory, _ = lifecycle
    seed_session(factory, "promoted")
    with factory() as session:
        candidate = session.get(MemoryCandidate, "cand-promoted")
        candidate.status = "gated"
        session.add(candidate)
        session.add(
            MemoryItem(
                id="formal-promoted",
                session_id="promoted",
                user_id="default",
                content="preserved fact",
                source_ids=[candidate.id] if reference == "candidate" else [candidate.document_id],
            )
        )
        if reference == "applied_proposal":
            session.add(
                MemoryProposal(
                    id="already-applied",
                    candidate_id=candidate.id,
                    proposal_type="add",
                    status="applied",
                )
            )
        session.commit()
    hooks["on_session_delete"](session_id="promoted", reason="delete")
    with factory() as session:
        assert session.get(MemoryCandidate, "cand-promoted") is not None
        assert session.get(RawDocument, "doc-promoted") is not None
        assert session.get(DocumentChunk, "chunk-promoted") is not None
        memory = session.get(MemoryItem, "formal-promoted")
        assert memory.content == "preserved fact"
        assert memory.provenance["deleted_source_sessions"] == ["promoted"]


def test_unavailable_transport_is_replayed_after_restart(lifecycle, monkeypatch, tmp_path):
    plugin, _, hooks, factory, _ = lifecycle
    seed_session(factory, "offline")
    monkeypatch.setattr(plugin, "_ensure_proc", lambda: None)
    hooks["on_session_delete"](session_id="offline", reason="delete")
    pending = list((tmp_path / "pending-session-purges").glob("*.json"))
    assert len(pending) == 1
    assert json.loads(pending[0].read_text(encoding="utf-8")) == {"session_id": "offline"}
    from lantai.services.session_lifecycle_service import replay_pending_session_purges

    assert replay_pending_session_purges() == 1
    assert get_checkpoint("offline") is None
    assert list((tmp_path / "pending-session-purges").glob("*.json")) == []
    assert replay_pending_session_purges() == 0


def test_bulk_requests_survive_process_exit_during_first_transport(
    lifecycle, monkeypatch, tmp_path
):
    plugin, _, hooks, factory, _ = lifecycle
    for sid in ["first", "second", "third"]:
        seed_session(factory, sid)

    def interrupted_transport(*args, **kwargs):
        raise SystemExit("short-lived host exits")

    monkeypatch.setattr(plugin, "_request_line", interrupted_transport)
    with pytest.raises(SystemExit):
        hooks["on_session_delete"](
            session_id="first", reason="delete", deleted_ids=["second", "third"]
        )
    requests = [
        json.loads(path.read_text(encoding="utf-8"))["session_id"]
        for path in (tmp_path / "pending-session-purges").glob("*.json")
    ]
    assert set(requests) == {"first", "second", "third"}


@pytest.mark.parametrize("old_session_id", ["", "old-session"])
def test_compaction_reinjects_latest_checkpoint_once(lifecycle, old_session_id):
    plugin, _, hooks, factory, frames = lifecycle
    write_session_checkpoint("previous", {"cp_active_intent": "original checkpoint"})
    first = hooks["pre_llm_call"](session_id="long-session", user_message="x")
    assert "original checkpoint" in first["context"]
    assert hooks["pre_llm_call"](session_id="long-session", user_message="y") is None
    write_session_checkpoint("previous", {"cp_active_intent": "latest checkpoint"})
    frames.clear()
    assert (
        hooks["post_compaction"](session_id="long-session", old_session_id=old_session_id) is None
    )
    assert frames == []
    refreshed = hooks["pre_llm_call"](session_id="long-session", user_message="z")
    assert "latest checkpoint" in refreshed["context"]
    assert "original checkpoint" not in refreshed["context"]
    assert hooks["pre_llm_call"](session_id="long-session", user_message="q") is None
    assert frames == [{"type": "checkpoint"}]
    assert [entry["text"] for entry in plugin._session_buffers["long-session"]] == [
        "x",
        "y",
        "z",
        "q",
    ]
    assert get_checkpoint("long-session") is None


@pytest.mark.parametrize(
    "platform,origin",
    [
        ("cron", ""),
        ("subagent", ""),
        ("desktop", "process_notification"),
        ("cli", "delegation_result"),
    ],
)
def test_compaction_keeps_nonprimary_turns_readonly(lifecycle, platform, origin):
    plugin, _, hooks, _, frames = lifecycle
    plugin._plugin_ctx.turn_origin = lambda: origin
    write_session_checkpoint("previous", {"cp_active_intent": "user checkpoint"})
    for _ in range(2):
        hooks["post_compaction"](session_id="readonly", old_session_id="")
        result = hooks["pre_llm_call"](session_id="readonly", user_message="x", platform=platform)
        assert "user checkpoint" in result["context"]
        hooks["on_session_end"](session_id="readonly", platform=platform)
    assert frames == [{"type": "checkpoint"}, {"type": "checkpoint"}]
    assert plugin._session_buffers == {}
    assert get_latest_checkpoint()["session_id"] == "previous"


def test_compaction_invalid_id_does_not_rearm_other_session(lifecycle):
    plugin, _, hooks, _, frames = lifecycle
    plugin._mark_checkpoint_injected("valid")
    for sid in [None, [], "", " valid", "a\nb", "x" * 129]:
        hooks["post_compaction"](session_id=sid, old_session_id="valid")
    assert plugin._checkpoint_injected == {"valid"}
    assert frames == []


def test_compaction_checkpoint_can_retry_after_unavailable_transport(lifecycle, monkeypatch):
    plugin, _, hooks, _, _ = lifecycle
    write_session_checkpoint("previous", {"cp_active_intent": "latest after failure"})
    hooks["post_compaction"](session_id="retry-session")
    with monkeypatch.context() as offline:
        offline.setattr(plugin, "_ensure_proc", lambda: None)
        assert hooks["pre_llm_call"](session_id="retry-session", user_message="x") is None
    result = hooks["pre_llm_call"](session_id="retry-session", user_message="y")
    assert "latest after failure" in result["context"]
    assert hooks["pre_llm_call"](session_id="retry-session", user_message="z") is None


def test_vetoed_compaction_turn_does_not_consume_checkpoint(lifecycle):
    plugin, _, hooks, _, frames = lifecycle
    write_session_checkpoint("previous", {"cp_active_intent": "preserved user intent"})
    hooks["post_compaction"](session_id="veto-session")
    hooks["pre_llm_call"](session_id="veto-session", user_message="x", turn_id="blocked")
    hooks["on_session_end"](
        session_id="veto-session",
        turn_id="blocked",
        turn_exit_reason=plugin._PRE_LLM_BLOCK_EXIT_REASON,
    )
    assert get_checkpoint("veto-session") is None
    assert all(frame["type"] == "checkpoint" for frame in frames)
    result = hooks["pre_llm_call"](session_id="veto-session", user_message="y", turn_id="allowed")
    assert "preserved user intent" in result["context"]


@pytest.mark.parametrize(
    "platform,message", [("cli", ""), ("cli", [{"type": "image"}]), ("cron", "x")]
)
def test_veto_without_buffered_text_restores_checkpoint(lifecycle, platform, message):
    plugin, _, hooks, _, frames = lifecycle
    write_session_checkpoint("previous", {"cp_active_intent": "restore after veto"})
    hooks["post_compaction"](session_id="no-buffer")
    first = hooks["pre_llm_call"](
        session_id="no-buffer", user_message=message, turn_id="blocked", platform=platform
    )
    assert "restore after veto" in first["context"]
    hooks["on_session_end"](
        session_id="no-buffer",
        turn_id="blocked",
        platform=platform,
        turn_exit_reason=plugin._PRE_LLM_BLOCK_EXIT_REASON,
    )
    assert all(frame["type"] == "checkpoint" for frame in frames)
    assert get_checkpoint("no-buffer") is None
    second = hooks["pre_llm_call"](
        session_id="no-buffer", user_message="x", turn_id="allowed", platform=platform
    )
    assert "restore after veto" in second["context"]


def test_failed_cleanup_rolls_back_and_keeps_durable_request(lifecycle, tmp_path):
    _, _, hooks, factory, _ = lifecycle
    seed_session(factory, "rollback")
    with db.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER fail_raw_delete BEFORE DELETE ON rawdocument "
            "BEGIN SELECT RAISE(ABORT, 'synthetic delete failure'); END"
        )
    hooks["on_session_delete"](session_id="rollback", reason="delete")
    assert get_checkpoint("rollback") is not None
    with factory() as session:
        assert session.get(MemoryCandidate, "cand-rollback") is not None
        assert session.get(RawDocument, "doc-rollback") is not None
        assert session.get(RetrievalEvent, "event-rollback").query_text == "private original"
    assert len(list((tmp_path / "pending-session-purges").glob("*.json"))) == 1
    with db.engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER fail_raw_delete")
    from lantai.services.session_lifecycle_service import replay_pending_session_purges

    assert replay_pending_session_purges() == 1
    assert get_checkpoint("rollback") is None


def test_serve_startup_replays_before_first_checkpoint(lifecycle, monkeypatch, capsys):
    import io
    import sys

    plugin, hook, hooks, factory, _ = lifecycle
    seed_session(factory, "older")
    seed_session(factory, "latest-deleted")
    monkeypatch.setattr(plugin, "_ensure_proc", lambda: None)
    hooks["on_session_delete"](session_id="latest-deleted", reason="delete")
    monkeypatch.setattr(hook, "_prewarm", lambda: None)
    monkeypatch.setattr(sys, "argv", ["shell_hook.py", "--serve"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"type":"checkpoint"}\n'))
    hook.main()
    response = json.loads(capsys.readouterr().out)
    assert "work for older" in response["context"]
    assert "latest-deleted" not in response["context"]


def test_unauthenticated_serve_preserves_queue_and_returns_empty_frames(
    lifecycle, monkeypatch, capsys
):
    import io
    import sys

    plugin, hook, hooks, factory, _ = lifecycle
    seed_session(factory, "keep-until-authenticated")
    monkeypatch.setattr(plugin, "_ensure_proc", lambda: None)
    hooks["on_session_delete"](session_id="keep-until-authenticated", reason="delete")
    monkeypatch.setattr(settings, "API_KEY", "")
    monkeypatch.setattr(hook, "_prewarm", lambda: None)
    monkeypatch.setattr(sys, "argv", ["shell_hook.py", "--serve"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"type":"checkpoint"}\n'))
    hook.main()
    assert json.loads(capsys.readouterr().out) == {}
    assert get_checkpoint("keep-until-authenticated") is not None


def test_destructive_control_never_normalizes_identifiers(lifecycle):
    from lantai.services.session_lifecycle_service import purge_session

    _, _, _, factory, _ = lifecycle
    seed_session(factory, "exact")
    for value in [None, [], {}, 5, "", " exact", "exact ", "exact\n", "x" * 129, "bad\ud800"]:
        with pytest.raises(ValueError):
            purge_session(value)
    assert get_checkpoint("exact") is not None


def test_compaction_mark_is_claimed_once_for_concurrent_turns(lifecycle):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    plugin, _, hooks, _, frames = lifecycle
    write_session_checkpoint("previous", {"cp_active_intent": "concurrent latest checkpoint"})
    hooks["post_compaction"](session_id="concurrent")
    barrier = Barrier(2)

    def turn():
        barrier.wait(timeout=5)
        return hooks["pre_llm_call"](session_id="concurrent", user_message="x", platform="cron")

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: turn(), range(2)))
    assert sum(result is not None for result in results) == 1
    assert frames == [{"type": "checkpoint"}]
    assert plugin._session_buffers == {}
