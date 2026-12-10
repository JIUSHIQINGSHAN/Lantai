"""Write/read and injection retain prose while removing synthetic credentials."""

import pytest

from lantai.core.settings import settings
from lantai.models.tables import RetrievalEvent
from lantai.observability.retrieval_log import log_retrieval
from lantai.services.checkpoint_service import (
    get_checkpoint,
    inject_checkpoint_context,
    write_session_checkpoint,
)


@pytest.mark.parametrize("enabled", [False, True])
def test_checkpoint_and_query_redaction(param_env, monkeypatch, enabled):
    factory, _ = param_env
    monkeypatch.setattr(settings, "SECRET_GUARD_REDACT", enabled)
    secrets = [
        "sk-" + "a" * 24,
        "ghp_" + "b" * 25,
        "synthetic_password",
        "synthetic-canary",
        "synthetic-password",
        "synthetic-token",
    ]
    text = (
        "核查连接 postgres://demo:synthetic_password@localhost/db "
        + " ".join(secrets[:2])
        + " API_KEY=synthetic-canary PASSWORD=synthetic-password TOKEN=synthetic-token"
    )
    write_session_checkpoint("redaction-session", {"cp_active_intent": text})
    checkpoint = get_checkpoint("redaction-session")
    assert checkpoint is not None
    rendered = inject_checkpoint_context()
    event_id = log_retrieval(text, [], latency_ms=1)
    assert event_id
    with factory() as session:
        event = session.get(RetrievalEvent, event_id)
        for secret in secrets:
            assert (secret in checkpoint["blocks"]["cp_active_intent"]) is (not enabled)
            assert (secret in rendered) is (not enabled)
            assert (secret in event.query_text) is (not enabled)
        assert "核查连接" in event.query_text
        if enabled:
            from lantai.core.text import query_norm_hash

            assert event.query_norm_hash == query_norm_hash(event.query_text)
