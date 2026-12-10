"""Resident core delivery through real SQLite and the public context builder."""

import pytest
from sqlmodel import Session, SQLModel, create_engine

from lantai.cognition.context import CognitiveContextBuilder
from lantai.cognition.shishi import ShishiEngine
from lantai.core.acl import Principal
from lantai.core.settings import settings


def test_sealed_core_reaches_host_frame_with_explicit_namespace(param_env, monkeypatch):
    import importlib.util
    from pathlib import Path

    factory, _ = param_env
    principal = Principal(user_id="synthetic-resident")
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "synthetic", raising=False)
    monkeypatch.setattr(settings, "LANTAI_HOOK_USER_ID", principal.user_id)
    with factory() as session:
        ShishiEngine(session, principal=principal).seal_core_memory(
            "policy", "合成用户不吃花生。", namespace="synthetic"
        )
    path = Path(__file__).parents[1] / "scripts" / "shell_hook.py"
    spec = importlib.util.spec_from_file_location("resident_test_hook", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    for query in ("你好", "安排周末活动"):
        frame = hook.build_context(query)
        assert "合成用户不吃花生。" in frame["context"]
        assert frame["core_profile_receipt"]["delivered"] is True
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "")
    assert "合成用户不吃花生。" not in hook.build_context("你好").get("context", "")


@pytest.mark.parametrize("failure", ["timeout", "exception"])
@pytest.mark.parametrize("host", ["hermes", "codex", "claude-code"])
def test_sealed_core_and_receipt_survive_query_worker_failure(
    param_env, monkeypatch, failure, host
):
    import importlib.util
    import json
    from pathlib import Path
    from threading import Event

    factory, _ = param_env
    owner = Principal(user_id="synthetic-resident")
    content = "合成用户不吃花生。"
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "synthetic")
    monkeypatch.setattr(settings, "LANTAI_HOOK_USER_ID", owner.user_id)
    monkeypatch.setattr(settings, "API_KEY", "synthetic-hook-key")
    monkeypatch.setattr(settings, "SHELL_HOOK_TIMEOUT", 0.02)
    monkeypatch.setenv("LANTAI_HOST", host)
    with factory() as session:
        ShishiEngine(session, principal=owner).seal_core_memory(
            "policy", content, namespace="synthetic"
        )
    path = Path(__file__).parents[1] / "scripts" / "shell_hook.py"
    spec = importlib.util.spec_from_file_location("resident_failure_hook", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    release, finished = Event(), Event()

    def interrupted_query(*args):
        try:
            if failure == "exception":
                raise TimeoutError("synthetic query worker failure")
            release.wait(5)
            return {}
        finally:
            finished.set()

    # Fault injection at the query worker; the fallback reads and verifies the real seal.
    monkeypatch.setattr(hook, "build_context", interrupted_query)
    try:
        frame = hook._handle_one(json.dumps({"query": "帮我安排一顿晚饭"}))
        context = (
            frame.get("hookSpecificOutput", {}).get("additionalContext", "")
            if host in {"codex", "claude-code"}
            else frame.get("context", "")
        )
        assert content in context
        assert frame["core_profile_receipt"]["delivered"] is True
        assert frame["core_profile_receipt"]["tokens_upper_bound"] <= 512
        assert "event_id" not in frame
    finally:
        release.set()
        assert finished.wait(2), "synthetic query worker did not finish"


@pytest.mark.parametrize(
    "variant", ["tampered", "other-user", "other-tenant", "ownerless", "other-namespace"]
)
def test_host_frame_never_bypasses_sealed_core_filter(param_env, monkeypatch, variant):
    import importlib.util
    from pathlib import Path

    from sqlmodel import select

    from lantai.models.tables import CoreMemoryBlock

    factory, _ = param_env
    # The legacy resident path reads the default namespace with default identity.
    # A seal rejected by the new path must not leak through that second reader.
    owner = Principal(user_id="default")
    content = "合成封存约束不应越界送出"
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "default")
    monkeypatch.setattr(
        settings, "LANTAI_HOOK_USER_ID", "default" if variant != "other-user" else "other"
    )
    with factory() as session:
        ShishiEngine(session, principal=owner).seal_core_memory(
            "policy", content, namespace="default"
        )
        row = session.exec(select(CoreMemoryBlock)).one()
        if variant == "tampered":
            row.content = content + "遭篡改"
        elif variant == "other-tenant":
            row.tenant_id = "other-tenant"
        elif variant == "ownerless":
            row.user_id = None
        elif variant == "other-namespace":
            monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "other")
        session.add(row)
        session.commit()
    path = Path(__file__).parents[1] / "scripts" / "shell_hook.py"
    spec = importlib.util.spec_from_file_location("resident_scope_hook", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    frame = hook.build_context("你好")
    assert content not in frame.get("context", "")
    assert frame["core_profile_receipt"]["delivered"] is False


def test_core_slot_budget_counts_complete_rendered_utf8(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    principal = Principal(user_id="synthetic-resident")
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_MAX_TOKENS", 140)
    try:
        with Session(engine) as session:
            ShishiEngine(session, principal=principal).seal_core_memory(
                "policy", "约束" * 40, namespace="synthetic"
            )
            context = CognitiveContextBuilder(
                session, principal=principal, namespace="synthetic"
            ).build("聊聊")
            # UTF-8 bytes is a conservative bound for byte-based tokenizers;
            # bytes/4 is an estimate, not an upper bound, especially for CJK.
            assert context.shishi_digest is None
            assert context.core_profile_receipt["truncated"] is True
            assert context.core_profile_receipt["tokens_upper_bound"] <= 140
    finally:
        engine.dispose()


def test_sealed_constraint_reaches_every_context_without_a_keyword(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    principal = Principal(user_id="synthetic-resident")
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "CORE_PROFILE_MAX_TOKENS", 512, raising=False)
    try:
        with Session(engine) as session:
            ShishiEngine(session, principal=principal).seal_core_memory(
                "policy", "合成用户不吃花生。", namespace="synthetic"
            )
            builder = CognitiveContextBuilder(session, principal=principal, namespace="synthetic")
            for query in ("帮我选一份零食", "安排周末活动"):
                context = builder.build(query)
                assert context.shishi_digest
                assert "合成用户不吃花生。" in context.to_prompt()
                assert context.core_profile_receipt["delivered"] is True
                assert context.core_profile_receipt["tokens_upper_bound"] <= 512
    finally:
        engine.dispose()


def test_core_profile_is_opt_in_and_requires_explicit_namespace(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    principal = Principal(user_id="synthetic-resident")
    try:
        with Session(engine) as session:
            ShishiEngine(session, principal=principal).seal_core_memory(
                "policy", "合成用户不吃花生。", namespace="synthetic"
            )
            monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", False, raising=False)
            disabled = CognitiveContextBuilder(
                session, principal=principal, namespace="synthetic"
            ).build("随便聊聊")
            assert disabled.shishi_digest is None
            assert disabled.core_profile_receipt["delivered"] is False

            monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True, raising=False)
            unscoped = CognitiveContextBuilder(session, principal=principal).build("随便聊聊")
            assert unscoped.shishi_digest is None
            assert unscoped.core_profile_receipt["delivered"] is False
    finally:
        engine.dispose()


def test_core_profile_budget_does_not_truncate_a_sealed_block(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    principal = Principal(user_id="synthetic-resident")
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "CORE_PROFILE_MAX_TOKENS", 2, raising=False)
    try:
        with Session(engine) as session:
            ShishiEngine(session, principal=principal).seal_core_memory(
                "policy", "合成用户不吃花生。", namespace="synthetic"
            )
            context = CognitiveContextBuilder(
                session, principal=principal, namespace="synthetic"
            ).build("随便聊聊")
            assert context.shishi_digest is None
            assert context.core_profile_receipt == {
                "enabled": True,
                "delivered": False,
                "truncated": True,
                "tokens_upper_bound": 0,
                "omitted": 1,
            }
    finally:
        engine.dispose()
