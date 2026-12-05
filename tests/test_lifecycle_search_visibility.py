"""Independent lifecycle baselines at the real hybrid retrieval boundary."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from lantai.cognition.lifecycle import KnowledgeLifecycleManager
from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.tables import MemoryEdge, MemoryItem
from lantai.retrieval.hybrid import RetrievalParams, hybrid_search
from lantai.storage.fts import sync_fts


@pytest.fixture(params=["vector", "keyword"])
def search_env(param_env, monkeypatch, request):
    """Only replace the external vector boundary; all SQL/scoring stays real."""
    import lantai.retrieval.hybrid as hybrid_module

    session_factory, _ = param_env
    candidate_ids = []

    class VectorCandidates:
        def search(self, *_args, **_kwargs):
            if request.param == "keyword":
                return []
            # Stale vector metadata must never bypass the trusted SQL/read scope.
            return [{"id": memory_id, "distance": 0.1} for memory_id in candidate_ids]

    params = RetrievalParams(
        reranker_enabled=False,
        supersedes_enabled=False,
        echo_suppress_enabled=False,
    )

    def seed(session, *items):
        session.add_all(items)
        session.commit()
        for item in items:
            candidate_ids.append(item.id)
            sync_fts(session, item.id, item.content)
        session.commit()

    with monkeypatch.context() as patch:
        patch.setattr(hybrid_module, "get_vector_store", VectorCandidates)
        patch.setattr(settings, "AGENT_LANE_BINDINGS", {})
        yield session_factory, params, seed


def _row(memory_id, **overrides):
    return MemoryItem(
        id=memory_id,
        content=overrides.pop("content", "AI lifecycle baseline"),
        memory_type="semantic",
        user_id=overrides.pop("user_id", "user-a"),
        tenant_id=overrides.pop("tenant_id", "tenant-a"),
        lane=overrides.pop("lane", "rule"),
        created_at=overrides.pop("created_at", datetime(2024, 1, 1, tzinfo=UTC)),
        **overrides,
    )


def _search(session, params, *, principal=None, **kwargs):
    return hybrid_search(
        "AI",
        top_k=20,
        session=session,
        principal=principal or Principal(user_id="user-a", tenant_id="tenant-a"),
        params=params,
        use_rerank=False,
        enable_shiyi=False,
        **kwargs,
    )


def _ids(results):
    if isinstance(results, tuple):
        results = results[0]
    return {result["memory"]["id"] for result in results}


@pytest.mark.parametrize("restriction", ["empty-principal", "bound-agent", "caller-intersection"])
def test_search_lane_scope_cannot_expand(search_env, monkeypatch, restriction):
    session_factory, params, seed = search_env
    principal = Principal(user_id="user-a", tenant_id="tenant-a", allowed_lanes=["rule"])
    kwargs = {}
    expected = {"rule"}
    if restriction == "empty-principal":
        principal = Principal(user_id="user-a", tenant_id="tenant-a", allowed_lanes=[])
        expected = set()
    elif restriction == "bound-agent":
        principal = Principal(user_id="user-a", tenant_id="tenant-a", agent_id="agent-a")
        monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"agent-a": ["rule"]})
    else:
        kwargs["lanes"] = ["general"]
        expected = set()
    with session_factory() as session:
        seed(session, _row("rule"), _row("general", lane="general"))
        assert _ids(_search(session, params, principal=principal, **kwargs)) == expected


def test_rest_default_lane_list_does_not_become_an_empty_authorization(search_env):
    from lantai.api.routes_search import search
    from lantai.models.schemas import SearchReq

    session_factory, _, seed = search_env
    with session_factory() as session:
        seed(session, _row("rule"), _row("general", lane="general"))
    request = SearchReq(query="AI", force=True, use_rerank=False)
    assert request.lanes == []
    response = search(request, ctx=Principal(user_id="user-a", tenant_id="tenant-a"))
    assert _ids(response["results"]) == {"rule", "general"}


@pytest.mark.parametrize("trace", [False, True])
@pytest.mark.parametrize("lightmem", [False, True])
def test_history_preserves_versions_and_explains_soft_matches(
    search_env, monkeypatch, trace, lightmem
):
    session_factory, params, seed = search_env
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    old_text = "AI lifecycle baseline: old preference"
    with session_factory() as session:
        seed(
            session,
            _row(
                "old",
                content=old_text,
                lifecycle_status="superseded",
                superseded_by="new",
                version=1,
                valid_from=datetime(2024, 1, 1, tzinfo=UTC),
                valid_to=datetime(2025, 1, 1, tzinfo=UTC),
            ),
            _row("new", version=2, valid_from=datetime(2025, 1, 1, tzinfo=UTC)),
            _row("unknown"),
        )
        results = _search(
            session,
            params,
            as_of=datetime(2024, 6, 1, tzinfo=UTC),
            explain=True,
            trace=trace,
        )
        if trace:
            results, steps = results
            assert steps
        by_id = {result["memory"]["id"]: result for result in results}
        assert set(by_id) == {"old", "new", "unknown"}
        old = by_id["old"]
        assert old["document"] == old["memory"]["content"] == old_text
        assert old["visibility"]["view"] == "as_of"
        assert old["visibility"]["version"] == 1
        assert old["visibility"]["matched_by"] == "validity"
        assert old["visibility"]["is_current"] is False
        assert "superseded" in old["visibility"]["non_current_reasons"]
        assert by_id["new"]["visibility"]["matched_by"] == "missed_soft"
        assert "outside_requested_time" in by_id["new"]["visibility"]["non_current_reasons"]
        assert by_id["unknown"]["visibility"]["temporal_unknown"] is True
        assert by_id["unknown"]["visibility"]["matched_by"] == "unknown_soft"
        assert old["explain"]["temporal"] == {
            "view": "as_of",
            "event_time": None,
            "event_time_precision": None,
            "valid_from": "2024-01-01T00:00:00.000000+00:00",
            "valid_to": "2025-01-01T00:00:00.000000+00:00",
            "matched_by": "validity",
        }


def test_current_results_distinguish_expired_superseded_and_unknown(search_env):
    session_factory, params, seed = search_env
    with session_factory() as session:
        seed(
            session,
            _row("active", version=3, valid_from=datetime(2024, 1, 1, tzinfo=UTC)),
            _row("superseded", lifecycle_status="superseded", superseded_by="active"),
            _row("expired", valid_to=datetime(2025, 1, 1, tzinfo=UTC)),
            _row("unknown"),
        )
        by_id = {result["memory"]["id"]: result for result in _search(session, params)}
        assert by_id["active"]["visibility"]["view"] == "current"
        assert by_id["active"]["visibility"]["version"] == 3
        assert by_id["active"]["visibility"]["is_current"] is True
        assert by_id["superseded"]["visibility"]["is_current"] is False
        assert "superseded" in by_id["superseded"]["visibility"]["non_current_reasons"]
        assert by_id["expired"]["visibility"]["is_current"] is False
        assert by_id["expired"]["visibility"]["non_current_reasons"] == ["expired"]
        assert by_id["unknown"]["visibility"]["temporal_unknown"] is True
        assert "expired" not in by_id["unknown"]["visibility"]["non_current_reasons"]


def test_recorded_view_does_not_apply_current_validity_to_the_requested_cutoff(search_env):
    session_factory, params, seed = search_env
    with session_factory() as session:
        seed(
            session,
            _row(
                "expired-at-present",
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
                valid_to=datetime(2025, 1, 1, tzinfo=UTC),
            ),
        )

        results = _search(session, params, as_of_recorded=datetime(2024, 6, 1, tzinfo=UTC))

    result = next(row for row in results if row["memory"]["id"] == "expired-at-present")
    assert result["visibility"]["view"] == "recorded"
    assert result["visibility"]["matched_by"] == ""
    assert result["visibility"]["non_current_reasons"] == ["expired"]


@pytest.mark.parametrize("historical", [False, True])
def test_status_and_identity_matrix_blocks_stale_candidates(search_env, historical):
    session_factory, params, seed = search_env
    principal = Principal(
        user_id="user-a",
        tenant_id="tenant-a",
        agent_id="agent-a",
        federation_id="fed-a",
        allowed_lanes=["rule"],
    )
    kwargs = {"as_of": datetime(2024, 6, 1, tzinfo=UTC)} if historical else {}
    with session_factory() as session:
        seed(
            session,
            _row("own"),
            _row("legacy", user_id=None, tenant_id=None),
            _row("shared", agent_id="agent-b", shared_scope="swarm_shared", federation_id="fed-a"),
            _row("other-user", user_id="user-b"),
            _row("other-tenant", tenant_id="tenant-b"),
            _row("other-agent", agent_id="agent-b"),
            _row("other-federation", federation_id="fed-b", shared_scope="swarm_shared"),
            _row("other-lane", lane="general"),
            _row("retracted", status="retracted"),
            _row("archived", status="archived"),
        )
        assert _ids(_search(session, params, principal=principal, **kwargs)) == {
            "own",
            "legacy",
            "shared",
        }


@pytest.mark.parametrize("view", ["current", "as_of", "window"])
def test_retired_memory_stops_recall_after_real_lifecycle_transition(search_env, view):
    session_factory, params, seed = search_env
    kwargs = {}
    if view == "as_of":
        kwargs["as_of"] = datetime(2024, 6, 1, tzinfo=UTC)
    elif view == "window":
        kwargs.update(
            time_from=datetime(2024, 6, 1, tzinfo=UTC),
            time_to=datetime(2024, 7, 1, tzinfo=UTC),
        )
    with session_factory() as session:
        current = _row("current", valid_from=datetime(2024, 1, 1, tzinfo=UTC))
        weakened = _row("weakened", valid_from=datetime(2024, 1, 1, tzinfo=UTC))
        retiring = _row("retiring", valid_from=datetime(2024, 1, 1, tzinfo=UTC))
        seed(session, current, weakened, retiring)
        lifecycle = KnowledgeLifecycleManager(session)
        lifecycle.weaken(weakened)
        lifecycle.weaken(retiring)
        session.commit()
        assert _ids(_search(session, params, **kwargs)) == {"current", "weakened", "retiring"}

        lifecycle.retire(retiring)
        session.commit()
        assert retiring.status == "active"
        assert retiring.lifecycle_status == "retired"
        assert _ids(_search(session, params, **kwargs)) == {"current", "weakened"}


def test_retired_like_candidate_does_not_consume_the_only_visible_slot(param_env, monkeypatch):
    import lantai.retrieval.intent as intent_module

    session_factory, _ = param_env
    params = RetrievalParams(
        fts_recall_top_k=1,
        reranker_multiplier=1,
        reranker_enabled=False,
        supersedes_enabled=False,
    )
    with monkeypatch.context() as patch:
        patch.setattr(settings, "DEFAULT_INTENT", "fact_lookup")
        patch.setattr(settings, "INTENT_CANDIDATE_SIZES", {"fact_lookup": 1})
        patch.setattr(intent_module, "chat_json", lambda *_a, **_kw: {"intent": "fact_lookup"})
        with session_factory() as session:
            retiring = _row("a-retiring")
            current = _row("z-current")
            # Leave FTS empty so the real bounded LIKE candidate query is used.
            session.add_all([retiring, current])
            session.commit()
            lifecycle = KnowledgeLifecycleManager(session)
            lifecycle.weaken(retiring)
            session.commit()
            assert _ids(_search(session, params)) == {"a-retiring"}

            lifecycle.retire(retiring)
            session.commit()
            assert _ids(_search(session, params)) == {"z-current"}


@pytest.mark.parametrize("lightmem", [False, True])
def test_explicit_window_does_not_apply_the_current_time_gate(search_env, monkeypatch, lightmem):
    session_factory, params, seed = search_env
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    with session_factory() as session:
        seed(session, _row("future", valid_from=datetime(2098, 1, 1, tzinfo=UTC)))
        results = _search(
            session,
            params,
            time_from=datetime(2099, 1, 1, tzinfo=UTC),
            time_to=datetime(2099, 2, 1, tzinfo=UTC),
        )
        assert _ids(results) == {"future"}
        assert results[0]["visibility"]["view"] == "window"
        assert results[0]["visibility"]["matched_by"] == "validity"


def test_window_rejects_known_disjoint_validity_but_keeps_truly_unknown_time(search_env):
    session_factory, params, seed = search_env
    with session_factory() as session:
        seed(
            session,
            _row("past", valid_to=datetime(2025, 1, 1, tzinfo=UTC)),
            _row("future", valid_from=datetime(2098, 1, 1, tzinfo=UTC)),
            _row("inside", valid_from=datetime(2026, 1, 1, tzinfo=UTC)),
            _row("unknown"),
        )
        results = _search(
            session,
            params,
            time_from=datetime(2026, 2, 1, tzinfo=UTC),
            time_to=datetime(2026, 3, 1, tzinfo=UTC),
        )
    assert _ids(results) == {"inside", "unknown"}
    by_id = {result["memory"]["id"]: result for result in results}
    assert by_id["inside"]["visibility"]["matched_by"] == "validity"
    assert by_id["unknown"]["visibility"]["matched_by"] == "unknown_soft"
    assert by_id["unknown"]["visibility"]["temporal_unknown"] is True


@pytest.mark.parametrize("principal_lanes", [None, ["rule"]])
def test_real_remedy_keeps_authoritative_version_and_state(param_env, monkeypatch, principal_lanes):
    session_factory, _ = param_env
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {})
    query = "K8S微服务重启总是生效"
    content = "Kubernetes生产集群中核心微服务容器重启策略统一配置为Always"
    with session_factory() as session:
        session.add(
            _row(
                "remedy",
                content=content,
                version=4,
                valid_from=datetime(2024, 1, 1, tzinfo=UTC),
                confidence=0.9,
            )
        )
        session.commit()
        principal = Principal(user_id="user-a", tenant_id="tenant-a", allowed_lanes=principal_lanes)
        assert hybrid_search(query, session=session, principal=principal) == []
        results, steps = hybrid_search(
            query,
            session=session,
            principal=principal,
            enable_shiyi=True,
            trace=True,
        )
        assert _ids(results) == {"remedy"}
        assert any("shiyi_remedy" in step["step"] for step in steps)
        assert results[0]["is_remedied"] is True
        assert results[0]["document"] == content
        assert results[0]["visibility"]["version"] == 4
        assert results[0]["visibility"]["is_current"] is True
        assert results[0]["visibility"]["matched_by"] == "validity"


@pytest.mark.parametrize("lightmem", [False, True])
def test_historical_valid_version_is_not_demoted_by_a_later_correction(
    search_env, monkeypatch, lightmem
):
    session_factory, params, seed = search_env
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    params = replace(params, supersedes_enabled=True)
    with session_factory() as session:
        seed(
            session,
            _row(
                "a-old",
                lifecycle_status="superseded",
                superseded_by="z-new",
                valid_from=datetime(2024, 1, 1, tzinfo=UTC),
                valid_to=datetime(2025, 1, 1, tzinfo=UTC),
            ),
            _row("z-new", valid_from=datetime(2025, 1, 1, tzinfo=UTC), decay_score=0.01),
        )
        session.add(
            MemoryEdge(
                id="correction-edge",
                source_memory_id="z-new",
                target_memory_id="a-old",
                relation="supersedes",
            )
        )
        session.commit()
        current = _search(session, params)
        assert current[0]["memory"]["id"] == "z-new"
        historical = _search(session, params, as_of=datetime(2024, 6, 1, tzinfo=UTC), explain=True)
        assert historical[0]["memory"]["id"] == "a-old"
        assert historical[0]["visibility"]["matched_by"] == "validity"
        assert historical[0]["explain"]["temporal"]["matched_by"] == "validity"
        window = _search(
            session,
            params,
            time_from=datetime(2024, 6, 1, tzinfo=UTC),
            time_to=datetime(2025, 6, 1, tzinfo=UTC),
            explain=True,
        )
        assert {row["memory"]["id"] for row in window} == {"a-old", "z-new"}
        assert window[0]["memory"]["id"] == "a-old"
        assert window[0]["visibility"]["view"] == "window"
        assert window[0]["explain"]["temporal"]["matched_by"] == "validity"
