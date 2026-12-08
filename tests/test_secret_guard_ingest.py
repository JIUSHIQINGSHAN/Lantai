"""密钥熔断接入对话入口(票 K 第一道闸)。

真实内存库 + 真实 ingest_dialogue;只 mock 外部 LLM。覆盖三模式:
off 不检测、shadow 只记录不转待审、enforce 命中转待审。
"""

from sqlmodel import Session, select

from lantai.models.tables import MemoryCandidate, RawDocument

SECRET_TEXT = "记住:我的key是 sk-abcdefghijklmnopqrstuvwx 请保存"


def _status(session_factory, candidate_id):
    with session_factory() as s:
        return s.get(MemoryCandidate, candidate_id).status


def test_off_mode_does_not_route_secret(param_env, monkeypatch):
    session_factory, _ = param_env
    from lantai.core.settings import settings
    from lantai.ingestion.dialogue import ingest_dialogue

    monkeypatch.setattr(settings, "SECRET_GUARD_MODE", "off")
    result = ingest_dialogue(SECRET_TEXT)
    assert _status(session_factory, result["candidate_id"]) == "fastpath"


def test_shadow_mode_logs_but_keeps_status(param_env, monkeypatch, caplog):
    session_factory, _ = param_env
    from lantai.core.settings import settings
    from lantai.ingestion.dialogue import ingest_dialogue

    monkeypatch.setattr(settings, "SECRET_GUARD_MODE", "shadow")
    result = ingest_dialogue(SECRET_TEXT)
    assert _status(session_factory, result["candidate_id"]) == "fastpath"
    assert "密钥熔断命中" in caplog.text


def test_enforce_mode_routes_secret_to_pending_review(param_env, monkeypatch):
    session_factory, _ = param_env
    from lantai.core.settings import settings
    from lantai.ingestion.dialogue import ingest_dialogue

    monkeypatch.setattr(settings, "SECRET_GUARD_MODE", "enforce")
    result = ingest_dialogue(SECRET_TEXT)
    assert result["status"] == "pending_review"
    assert _status(session_factory, result["candidate_id"]) == "pending_review"


def test_redaction_mode_scrubs_dialogue_before_persistence(param_env, monkeypatch):
    session_factory, _ = param_env
    from lantai.core.settings import settings
    from lantai.ingestion.dialogue import ingest_dialogue

    key = "sk-" + "c" * 24
    monkeypatch.setattr(settings, "SECRET_GUARD_MODE", "shadow")
    monkeypatch.setattr(settings, "SECRET_GUARD_REDACT", True)
    result = ingest_dialogue(f"记住：备用令牌是 {key}")

    with session_factory() as s:
        candidate = s.get(MemoryCandidate, result["candidate_id"])
        doc = s.get(RawDocument, candidate.document_id)
        assert key not in doc.content
        assert "<redacted:openai_key>" in doc.content


def test_redaction_mode_scrubs_add_memory_before_persistence(param_env, monkeypatch):
    session_factory, _ = param_env
    from lantai.core.settings import settings
    from lantai.models.schemas import AddMemoryReq
    from lantai.services.memory_service import add_memory

    key = "github_pat_" + "d" * 70
    monkeypatch.setattr(settings, "SECRET_GUARD_REDACT", True)
    result = add_memory(AddMemoryReq(title=f"标题 {key}", content=f"令牌 {key}"), user_id="u1")

    with session_factory() as s:
        doc = s.get(RawDocument, result["document_id"])
        assert key not in doc.content
        assert key not in doc.title
        assert "<redacted:github_pat>" in doc.content
