"""Real entry-point baselines for one correction and late-arrival sequence.

REST and the shell hook deliberately differ from raw hybrid recall: they guard
an explicit supersede chain. Expired journal evidence keeps the existing soft
policy and must not be mistaken for the current authoritative preference.
Only external vector/model boundaries use replacements from ``param_env``.
"""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lantai.api.routes_search import search as rest_search
from lantai.cognition.late_correction import apply_supersede_correction
from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.schemas import SearchReq
from lantai.models.tables import MemoryItem
from lantai.services.record_ops_service import archive_memory, retract_memory
from lantai.services.shiyi_service import remedy_pipeline_service, remedy_recall_service
from lantai.storage.fts import sync_fts

QUERY = "Remember my entrysequence tea preference now?"
OLD_TEXT = "entrysequence tea preference is black tea."
NEW_TEXT = "entrysequence tea preference is green tea."
LATE_TEXT = "Historical entrysequence journal from March: tea preference was black tea."
JANUARY = datetime(2024, 1, 1, tzinfo=UTC)
MARCH = datetime(2024, 3, 1, tzinfo=UTC)
JUNE = datetime(2024, 6, 1, tzinfo=UTC)
RECORDED_CUTOFF = datetime(2024, 6, 10, tzinfo=UTC)
AUGUST = datetime(2024, 8, 1, tzinfo=UTC)
ENTRY_PRINCIPAL = Principal(user_id="entry-user")


def _memory(memory_id, content, **overrides):
    return MemoryItem(
        id=memory_id,
        content=content,
        key=memory_id,
        memory_type="semantic",
        user_id=overrides.pop("user_id", "entry-user"),
        lane="preference",
        confidence=0.9,
        created_at=overrides.pop("created_at", JANUARY),
        event_time=overrides.pop("event_time", JANUARY),
        event_time_precision="second",
        valid_from=overrides.pop("valid_from", JANUARY),
        **overrides,
    )


@pytest.fixture(params=["vector", "keyword"])
def entry_env(param_env, monkeypatch, request):
    import lantai.retrieval.hybrid as hybrid_module

    session_factory, _ = param_env
    candidate_ids = []

    class VectorCandidates:
        def search(self, *_args, **_kwargs):
            if request.param == "keyword":
                return []
            # Keep even retracted ids: SQL state must defeat a stale index.
            return [{"id": memory_id, "distance": 0.1} for memory_id in candidate_ids]

    def seed(*items):
        with session_factory() as session:
            session.add_all(items)
            session.commit()
            for item in items:
                candidate_ids.append(item.id)
                sync_fts(session, item.id, item.content)
            session.commit()

    spec = importlib.util.spec_from_file_location(
        "lifecycle_sequence_hook", Path(__file__).resolve().parents[1] / "scripts/shell_hook.py"
    )
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    with monkeypatch.context() as patch:
        patch.setattr(hybrid_module, "get_vector_store", VectorCandidates)
        patch.setattr(settings, "AGENT_LANE_BINDINGS", {})
        patch.setattr(settings, "SHELL_HOOK_SUPERSEDED_GUARD", True)
        patch.setattr(settings, "LANTAI_HOOK_USER_ID", "entry-user")
        patch.setattr(settings, "LANTAI_HOOK_ROLE", "user")
        patch.setattr(settings, "SHELL_HOOK_TIMEOUT", 30)
        yield session_factory, seed, hook


def _rest(**temporal):
    return rest_search(
        SearchReq(query=QUERY, force=True, top_k=10, use_rerank=False, **temporal),
        explain=True,
        ctx=ENTRY_PRINCIPAL,
    )


def _results_by_id(response):
    return {row["memory"]["id"]: row for row in response["results"]}


def _injected_by_id(hook):
    return {row["id"]: row["content"] for row in hook.build_context(QUERY).get("evidence", [])}


def test_correction_late_journal_and_withdrawal_through_public_entries(entry_env, monkeypatch):
    session_factory, seed, hook = entry_env
    seed(_memory("preference-old", OLD_TEXT))
    assert set(_results_by_id(_rest())) == {"preference-old"}
    assert _injected_by_id(hook) == {"preference-old": OLD_TEXT}

    seed(
        _memory(
            "preference-new",
            NEW_TEXT,
            event_time=JUNE,
            created_at=datetime(2024, 6, 5, tzinfo=UTC),
            version=2,
        )
    )
    with session_factory() as session:
        correction = apply_supersede_correction(
            session.get(MemoryItem, "preference-old"),
            session.get(MemoryItem, "preference-new"),
            session=session,
            reason="explicit preference change",
        )
        session.commit()
    assert correction["ok"] is True
    assert correction["valid_to_anchor"] == "2024-06-01T00:00:00.000000+00:00"
    assert set(_results_by_id(_rest())) == {"preference-new"}
    assert _injected_by_id(hook) == {"preference-new": NEW_TEXT}

    # An explicitly historical log arrives after the correction. Its event and
    # recording dates differ; this is not another present-tense preference.
    seed(
        _memory(
            "late-journal",
            LATE_TEXT,
            event_time=MARCH,
            created_at=AUGUST,
            valid_to=JUNE,
        )
    )
    current = _results_by_id(_rest())
    assert "preference-old" not in current
    assert current["preference-new"]["visibility"]["is_current"] is True
    assert current["late-journal"]["visibility"]["is_current"] is False
    assert current["late-journal"]["visibility"]["non_current_reasons"] == ["expired"]
    injected = _injected_by_id(hook)
    assert injected["preference-new"] == NEW_TEXT
    assert "preference-old" not in injected

    monkeypatch.setattr(settings, "TEMPORAL_ASOF_STRICT", True)
    historical = _results_by_id(_rest(as_of=MARCH.isoformat()))
    assert set(historical) == {"preference-old", "late-journal"}
    assert historical["preference-old"]["document"] == OLD_TEXT
    assert historical["preference-old"]["memory"]["content"] == OLD_TEXT
    assert historical["preference-old"]["visibility"]["version"] == 1
    assert historical["preference-old"]["visibility"]["matched_by"] == "validity"
    assert historical["preference-old"]["memory"]["superseded_by"] is None
    assert historical["late-journal"]["document"] == LATE_TEXT
    recorded = _results_by_id(
        _rest(as_of=MARCH.isoformat(), as_of_recorded=RECORDED_CUTOFF.isoformat())
    )
    assert set(recorded) == {"preference-old"}
    assert recorded["preference-old"]["document"] == OLD_TEXT
    # The recording cutoff does not replay correction metadata. The response
    # still hides the successor whose validity starts after this historical view.
    assert recorded["preference-old"]["memory"]["superseded_by"] is None

    with session_factory() as session:
        old = session.get(MemoryItem, "preference-old")
        assert old.superseded_by == "preference-new"
        assert old.lifecycle_status == "superseded"
        assert old.valid_to.replace(tzinfo=UTC) == JUNE
        assert retract_memory("preference-new", reason="withdraw preference", session=session)["ok"]
        assert archive_memory("preference-old", reason="archive history", session=session)["ok"]
        assert archive_memory("late-journal", reason="archive journal", session=session)["ok"]
    assert _rest()["results"] == []
    assert _rest(as_of=MARCH.isoformat())["results"] == []
    assert _injected_by_id(hook) == {}


@pytest.mark.parametrize("entry", ["recall", "pipeline"])
def test_real_remedy_cannot_revive_state_or_cross_identity(param_env, monkeypatch, entry):
    session_factory, _ = param_env
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {})
    principal = Principal(
        user_id="remedy-user",
        tenant_id="remedy-tenant",
        agent_id="remedy-agent",
        federation_id="remedy-fed",
    )
    query = "K8S微服务重启总是生效"
    content = "Kubernetes生产集群中核心微服务容器重启策略统一配置为Always"
    scopes = {
        "allowed": {},
        "retracted": {"status": "retracted"},
        "archived": {"status": "archived"},
        "other-user": {"user_id": "foreign-user"},
        "other-tenant": {"tenant_id": "foreign-tenant"},
        "peer-private": {"agent_id": "peer-agent"},
        "foreign-fed": {"federation_id": "foreign-fed", "shared_scope": "swarm_shared"},
    }
    with session_factory() as session:
        for memory_id, overrides in scopes.items():
            scope = {
                "user_id": principal.user_id,
                "tenant_id": principal.tenant_id,
                "agent_id": principal.agent_id,
                "federation_id": principal.federation_id,
                **overrides,
            }
            session.add(_memory(memory_id, content, **scope))
        session.commit()

    assert (
        remedy_pipeline_service(query=query, top_k=20, principal=principal, allow_shiyi=False)[
            "results"
        ]
        == []
    )

    def remedy():
        if entry == "recall":
            response = remedy_recall_service(query=query, limit=20, principal=principal)
            return {row["id"] for row in response["remedied_items"]}
        response = remedy_pipeline_service(query=query, top_k=20, principal=principal)
        assert response["is_remedied"] is bool(response["results"])
        return set(_results_by_id(response))

    assert remedy() == {"allowed"}
    with session_factory() as session:
        assert retract_memory("allowed", reason="withdraw only legal answer", session=session)["ok"]
    assert remedy() == set()
