"""Batch proposals and paired replay do not write before acceptance."""

import pytest

from lantai.core.acl import Principal
from lantai.models.tables import MemoryItem
from lantai.services.kaogong_service import run_kaogong_cycle


def test_batch_preview_never_changes_memory(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            MemoryItem(
                id="batch-one",
                content="合成记录",
                user_id="batch-owner",
                use_count=5,
                helpful_count=0,
                importance=0.8,
            )
        )
        session.commit()
        result = run_kaogong_cycle(session, Principal(user_id="batch-owner"), dry_run=True)
        assert result["dry_run"] is True
        assert result["details"][0]["new_importance"] == 0.1
        session.expire_all()
        assert session.get(MemoryItem, "batch-one").importance == 0.8


def test_guarded_cycle_applies_the_previewed_batch(param_env, monkeypatch):
    from lantai.core.settings import settings

    factory, _ = param_env
    monkeypatch.setattr(settings, "KAOGONG_PAIRED_ACCEPTANCE_ENABLED", True)
    principal = Principal(user_id="batch-owner")
    with factory() as session:
        for mid in ("z-inserted-first", "a-preview-first"):
            session.add(
                MemoryItem(
                    id=mid,
                    content="合成记录",
                    user_id="batch-owner",
                    use_count=5,
                    helpful_count=0,
                    importance=0.8,
                )
            )
        session.commit()
        preview = run_kaogong_cycle(session, principal, limit=1, dry_run=True)
        result = run_kaogong_cycle(session, principal, limit=1)
        assert [d["memory_id"] for d in result["details"]] == [
            d["memory_id"] for d in preview["details"]
        ]
        session.expire_all()
        assert session.get(MemoryItem, "a-preview-first").importance == 0.1
        assert session.get(MemoryItem, "z-inserted-first").importance == 0.8


@pytest.mark.parametrize("raise_error", [False, True])
def test_rejected_or_failed_validation_rolls_back_whole_cycle(param_env, raise_error):
    from lantai.cognition.kaogong import KaogongEngine

    factory, _ = param_env
    with factory() as session:
        session.add(
            MemoryItem(
                id="rollback-one",
                content="合成记录",
                user_id="batch-owner",
                use_count=5,
                helpful_count=0,
                importance=0.8,
            )
        )
        session.commit()

        def validate(staged):
            assert staged.get(MemoryItem, "rollback-one").importance == 0.1
            if raise_error:
                raise RuntimeError("synthetic replay failure")
            return {"accepted": False, "reason": "synthetic regression"}

        engine = KaogongEngine(session, Principal(user_id="batch-owner"))
        if raise_error:
            with pytest.raises(RuntimeError, match="synthetic replay failure"):
                engine.run_cycle(before_commit=validate)
        else:
            result = engine.run_cycle(before_commit=validate)
            assert result["demoted"] == 0
            assert result["batch_acceptance"]["accepted"] is False
        session.expire_all()
        assert session.get(MemoryItem, "rollback-one").importance == 0.8
        # A later unrelated commit must not resurrect a rejected proposal.
        session.commit()
    with factory() as fresh:
        assert fresh.get(MemoryItem, "rollback-one").importance == 0.8


def test_real_replay_rejects_loss_of_previously_used_memory(tmp_path, monkeypatch):
    from datetime import timedelta

    from lantai.core.settings import settings
    from lantai.core.time import utcnow
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.models.tables import RetrievalEvent
    from lantai.retrieval.hybrid import hybrid_search
    from lantai.storage import db
    from lantai.storage.fts import sync_fts
    from lantai.storage.vector_store import get_vector_store

    principal = Principal(user_id="batch-owner")
    text = "合成设备维护记录"
    with staged_deterministic_env(tmp_path):
        monkeypatch.setattr(settings, "KAOGONG_PAIRED_ACCEPTANCE_ENABLED", True)
        with db.get_session() as session:
            for i in range(6):
                target = i == 5
                item = MemoryItem(
                    id=f"recall-{i}",
                    content=text,
                    user_id=principal.user_id,
                    use_count=0 if target else 5,
                    helpful_count=0 if target else 5,
                    decay_class="procedural" if target else "episodic",
                    decay_score=0.3 if target else 1.0,
                    created_at=utcnow() - timedelta(days=120),
                )
                session.add(item)
                sync_fts(session, item.id, text)
            session.add(
                RetrievalEvent(
                    id="batch-event",
                    trace_id="synthetic",
                    query_text=text,
                    query_norm_hash="synthetic",
                    param_snapshot_hash="synthetic",
                    user_id=principal.user_id,
                    used_ids=["recall-5"],
                )
            )
            session.commit()
            get_vector_store().add(
                [f"recall-{i}" for i in range(6)],
                embed_for_eval([text] * 6),
                [{"user_id": principal.user_id, "lane": "general"} for _ in range(6)],
            )
            hits = hybrid_search(text, session=session, principal=principal, use_rerank=False)
            assert "recall-5" in {hit["memory"]["id"] for hit in hits}
            result = run_kaogong_cycle(session, principal)
            assert result["batch_acceptance"]["accepted"] is False
            assert result["batch_acceptance"]["regressions"] == 1
            assert result["promoted_longterm"] == 0
            session.expire_all()
            assert all(session.get(MemoryItem, f"recall-{i}").tier == "working" for i in range(6))


def test_paired_acceptance_rejects_regression_and_reports_noise():
    from lantai.eval.batch_acceptance import paired_acceptance

    base = [{"q1": True, "q2": True}, {"q1": True, "q2": True}]
    after = [{"q1": False, "q2": True}, {"q1": False, "q2": True}]
    result = paired_acceptance(base, after)
    assert result["accepted"] is False
    assert result["regressions"] == 1 and result["flips"] == 0
    assert paired_acceptance(base, base)["accepted"] is True
    assert paired_acceptance([], [])["accepted"] is False
