"""Current and historical visibility, including atomic fact attachments."""

import json
from datetime import UTC, datetime

import pytest

from lantai.cognition.late_correction import apply_supersede_correction
from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.tables import FactAtomic, FactEntity, MemoryEdge, MemoryItem
from lantai.retrieval.hybrid import RetrievalParams, hybrid_search
from lantai.services.record_ops_service import archive_memory, retract_memory
from tests.support.search_visibility import ORIGIN, seed_memory
from tests.support.search_visibility import visibility_env as _visibility_env

visibility_env = _visibility_env

CHANGE = datetime(2026, 6, 1, tzinfo=UTC)
RECORDED = datetime(2026, 6, 5, tzinfo=UTC)
PAST = datetime(2026, 3, 1, tzinfo=UTC)


def _fact(env, fact_id, source_id, **overrides):
    values = {
        "id": fact_id,
        "statement": "Alice visible fact " + fact_id,
        "predicate": "position",
        "object": "CTO",
        "source_memory_id": source_id,
        "confidence": 0.9,
        "user_id": "default",
        "created_at": ORIGIN,
        "valid_from": ORIGIN.isoformat(),
    }
    values.update(overrides)
    with env[0]() as session:
        session.add(FactAtomic(**values))
        session.add(FactEntity(fact_id=fact_id, entity_name="Alice", role="subject"))
        session.commit()


def _correct(env, old_id, new_id):
    with env[0]() as session:
        old = session.get(MemoryItem, old_id)
        new = session.get(MemoryItem, new_id)
        result = apply_supersede_correction(old, new, session=session, actor="test")
        assert result["ok"]
        session.commit()
        session.refresh(old)
        assert old.lifecycle_status == "superseded"
        assert old.superseded_by == new_id


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("namespace", ["work", "other"])
def test_successor_facts_require_same_requested_space(
    visibility_env, monkeypatch, lightmem, namespace
):
    seed_memory(visibility_env, "old", "Alice previous record")
    seed_memory(
        visibility_env,
        "new",
        "successor record",
        namespace=namespace,
        event_time=CHANGE,
        created_at=RECORDED,
        indexed=False,
    )
    _fact(visibility_env, "successor-fact", "new")
    _correct(visibility_env, "old", "new")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search("Alice", namespace="work", top_k=1, use_rerank=False)
    assert [r["memory"]["id"] for r in results] == ["old"]
    attached = [f["id"] for r in results for f in r.get("atomic_facts", [])]
    assert attached == (["successor-fact"] if namespace == "work" else [])


@pytest.mark.parametrize("lightmem", [False, True])
def test_recorded_view_checks_facts_own_created_at(visibility_env, monkeypatch, lightmem):
    seed_memory(visibility_env, "source", "Alice source")
    _fact(visibility_env, "known-then", "source")
    _fact(visibility_env, "late-fact", "source", created_at=RECORDED)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "Alice",
        namespace="work",
        use_rerank=False,
        as_of=PAST,
        as_of_recorded=PAST,
    )
    assert [r["memory"]["id"] for r in results] == ["source"]
    assert [f["id"] for f in results[0].get("atomic_facts", [])] == ["known-then"]
    assert "late-fact" not in json.dumps(results)


@pytest.mark.parametrize("lightmem", [False, True])
def test_fact_source_must_pass_historical_view(visibility_env, monkeypatch, lightmem):
    seed_memory(visibility_env, "old", "Alice old record")
    seed_memory(
        visibility_env,
        "future",
        "future successor",
        event_time=CHANGE,
        created_at=RECORDED,
        indexed=False,
    )
    _correct(visibility_env, "old", "future")
    # Deliberately stale extraction metadata must not override the source's view.
    _fact(visibility_env, "future-source-fact", "future")
    _fact(visibility_env, "historic-fact", "old", valid_to=CHANGE.isoformat())
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "Alice",
        namespace="work",
        use_rerank=False,
        as_of=PAST,
        params=RetrievalParams(temporal_asof_strict=True),
    )
    assert [r["memory"]["id"] for r in results] == ["old"]
    assert [f["id"] for f in results[0].get("atomic_facts", [])] == ["historic-fact"]


@pytest.mark.parametrize("lightmem", [False, True])
def test_event_window_does_not_attach_unverifiable_facts(visibility_env, monkeypatch, lightmem):
    seed_memory(
        visibility_env, "source", "Alice source", event_time=PAST, event_time_precision="day"
    )
    _fact(visibility_env, "no-event-clock", "source")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "Alice",
        namespace="work",
        use_rerank=False,
        time_from=datetime(2026, 2, 28, tzinfo=UTC),
        time_to=datetime(2026, 3, 2, tzinfo=UTC),
    )
    assert [r["memory"]["id"] for r in results] == ["source"]
    assert "atomic_facts" not in results[0]


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("operation", [archive_memory, retract_memory])
def test_lifecycle_operations_do_not_resurrect_in_history_or_facts(
    visibility_env, monkeypatch, lightmem, operation
):
    seed_memory(visibility_env, "visible", "Alice visible")
    seed_memory(visibility_env, "stopped", "Alice stopped")
    _fact(visibility_env, "visible-fact", "visible")
    _fact(visibility_env, "stopped-fact", "stopped")
    with visibility_env[0]() as session:
        result = operation("stopped", session=session, reason="visibility contract")
        assert result["ok"]
        assert session.get(MemoryItem, "stopped").status in {"archived", "retracted"}
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    for view in ({}, {"as_of": PAST, "as_of_recorded": PAST}):
        results = hybrid_search("Alice", namespace="work", use_rerank=False, **view)
        assert [r["memory"]["id"] for r in results] == ["visible"]
        assert [f["id"] for f in results[0]["atomic_facts"]] == ["visible-fact"]
        assert "stopped" not in json.dumps(results)


@pytest.mark.parametrize("lightmem", [False, True])
def test_identity_boundaries_apply_to_results_and_fact_payloads(
    visibility_env, monkeypatch, lightmem
):
    common = {"user_id": "user", "tenant_id": "tenant", "agent_id": "agent"}
    seed_memory(visibility_env, "visible", "Alice visible", **common)
    _fact(visibility_env, "visible-fact", "visible", **common)
    for field in common:
        source_id = "other-" + field
        seed_memory(
            visibility_env, source_id, "Alice secret " + source_id, **{**common, field: "other"}
        )
        _fact(visibility_env, source_id + "-fact", "visible", **{**common, field: "other"})
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "Alice",
        namespace="work",
        use_rerank=False,
        principal=Principal(**common),
    )
    assert [r["memory"]["id"] for r in results] == ["visible"]
    assert [f["id"] for f in results[0]["atomic_facts"]] == ["visible-fact"]
    assert "other-" not in json.dumps(results)


def test_lightmem_graph_respects_relationship_recorded_view_before_rerank(
    visibility_env, monkeypatch
):
    from lantai.retrieval import hybrid

    seed_memory(visibility_env, "seed")
    seed_memory(visibility_env, "known", "permitted graph association", indexed=False)
    seed_memory(visibility_env, "late", "late graph association", indexed=False)
    with visibility_env[0]() as session:
        for target, created_at in (
            ("known", PAST),
            ("late", PAST.replace(microsecond=1)),
        ):
            session.add(
                MemoryEdge(
                    id="edge-" + target,
                    source_memory_id="seed",
                    target_memory_id=target,
                    relation="supports",
                    confidence=0.9,
                    created_at=created_at,
                )
            )
        session.commit()
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured = []

    def external_rerank(query, documents, top_k, **kwargs):
        captured.extend(documents)
        return [{"index": i, "score": 0.9} for i in range(len(documents))]

    monkeypatch.setattr(hybrid, "rerank", external_rerank)
    results = hybrid_search(
        "visibility beacon",
        top_k=4,
        namespace="work",
        as_of_recorded=PAST,
        params=RetrievalParams(reranker_enabled=True),
    )

    assert set(captured) == {"visibility beacon", "permitted graph association"}
    assert {item["memory"]["id"] for item in results} == {"seed", "known"}
