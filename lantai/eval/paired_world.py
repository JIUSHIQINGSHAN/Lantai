"""Private subprocess entry for paired L1; never imported by production paths."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch


@contextmanager
def isolated_settings_source() -> Iterator[None]:
    """Disable checkout dotenv files while constructing worker-only settings."""
    from pydantic_settings import BaseSettings

    original_init = BaseSettings.__init__

    def init_without_file(self, *args, **kwargs):
        kwargs["_env_file"] = None
        original_init(self, *args, **kwargs)

    with patch.object(BaseSettings, "__init__", init_without_file):
        yield


def execute_world(payload: dict, root: Path) -> dict:
    """Use real service writes, real indexes, retrieval and the visible renderer."""
    # The parent sets paths before this module imports any product settings.
    with isolated_settings_source():
        from lantai.core.settings import settings

    from lantai.core import time as clock

    class EvalClock(datetime):
        instant = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    with ExitStack() as stack:
        stack.enter_context(patch.object(clock, "datetime", EvalClock))
        from sqlmodel import select

        from lantai.cognition.late_correction import apply_supersede_correction
        from lantai.core.acl import Principal
        from lantai.eval.deterministic_embed import embed_for_eval
        from lantai.eval.deterministic_env import staged_deterministic_env
        from lantai.evolution.reflector import record_feedback
        from lantai.llm.fence import wrap_as_data
        from lantai.models.schemas import RawMemoryReq
        from lantai.models.tables import MemoryItem
        from lantai.retrieval.hybrid import hybrid_search
        from lantai.retrieval.supersede import _apply_supersede_guard
        from lantai.services.memory_service import add_raw_memory
        from lantai.services.record_ops_service import correct_memory, retract_memory
        from lantai.storage import db

        network_attempts = []

        def deny_network(*args, **kwargs):
            network_attempts.append("outbound network blocked")
            raise RuntimeError("paired L1 is offline")

        stack.enter_context(patch.object(socket.socket, "connect", deny_network))
        stack.enter_context(patch.object(socket.socket, "connect_ex", deny_network))
        captor = stack.enter_context(staged_deterministic_env(root, data_dir=root))
        engine = db.engine
        stack.callback(engine.dispose)
        # Existing isolation contract plus the two external embedding bindings
        # exercised by raw-add and record operations (not used in staged eval).
        for module in ("lantai.services.memory_service", "lantai.services.record_ops_service"):
            stack.enter_context(patch(f"{module}.embed", embed_for_eval))
        for key, value in {
            "LANTAI_RUN_SCHEDULER": False,
            "RERANKER_ENABLED": False,
            "LIGHTMEM_SEARCH_ENABLED": False,
            "SHELL_HOOK_SUPERSEDED_GUARD": True,
            "SHELL_HOOK_MAX_CHARS_PER_MEMORY": 500,
            "SHELL_HOOK_INJECT_TZ": "UTC",
        }.items():
            stack.enter_context(patch.object(settings, key, value))
        assert Path(settings.LANTAI_HOME).resolve() == root.resolve()
        assert Path(settings.CHROMADB_PATH).resolve().is_relative_to(root.resolve())

        case, side = payload["case"], payload["side"]
        world = case[side]
        principal = Principal(user_id="paired-user", session_id="paired-session")
        with db.get_session() as session:
            initial_count = len(session.exec(select(MemoryItem)).all())
        if initial_count:
            raise RuntimeError("world did not start empty")
        refs, operations = {}, []
        for index, seed in enumerate(world["seeds"]):
            EvalClock.instant = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=index)
            result = add_raw_memory(
                RawMemoryReq(content=seed["content"], lane="fact", session_id="paired-session"),
                user_id=principal.user_id,
                principal=principal,
            )
            refs[seed["ref"]] = result["memory_id"]
            operations.append({"kind": "raw_add", **result})
            if seed.get("positive_feedback"):
                feedback = record_feedback(
                    result["memory_id"], case["query"], True, True, 0.0, principal=principal
                )
                if not feedback.get("ok"):
                    raise RuntimeError(f"feedback failed: {feedback}")
                operations.append({"kind": "feedback", **feedback})
        EvalClock.instant = datetime(2026, 1, 10, tzinfo=UTC)
        for op in world["ops"]:
            mid = refs[op["ref"]]
            if op["kind"] == "correct":
                result = correct_memory(mid, new_content=op["content"], reason="synthetic eval")
            elif op["kind"] == "retract":
                result = retract_memory(mid, reason="synthetic eval")
            elif op["kind"] == "supersede":
                with db.get_session() as session:
                    result = apply_supersede_correction(
                        session.get(MemoryItem, mid),
                        session.get(MemoryItem, refs[op["new_ref"]]),
                        session=session,
                        reason="synthetic eval",
                    )
                    if result.get("ok"):
                        session.commit()
            else:
                raise ValueError(f"unknown operation: {op['kind']}")
            operations.append({"kind": op["kind"], **result})
            if not result.get("ok") or result.get("warnings"):
                raise RuntimeError(f"service operation failed: {result}")

        path = Path(__file__).resolve().parents[2] / "scripts" / "shell_hook.py"
        spec = importlib.util.spec_from_file_location("paired_shell_hook", path)
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)

        def render(contents: list[str]) -> tuple[str, list[str]]:
            lines, visible = [], []
            for text in contents:
                line, content = renderer._format_memory_entry(text, 0.9, 500, "")
                lines.append(line)
                visible.append(content)
            return wrap_as_data("\n".join(lines)) if lines else "", visible

        # The raw-add service creates verbatim records. Opt into that existing
        # search type explicitly; ordinary recall excludes verbatim by default.
        results = hybrid_search(
            case["query"], top_k=5, memory_types=["verbatim"], use_rerank=False, principal=principal
        )
        results = _apply_supersede_guard(results, case["query"])
        frame, evidence = render([r["memory"]["content"] for r in results])
        with db.get_session() as session:
            records = session.exec(select(MemoryItem)).all()
        # Naive controls ignore relevance/lifecycle and select a single raw row.
        # Ties for importance use oldest creation time then content, never random IDs.
        latest = max(records, key=lambda m: (m.created_at, m.content), default=None)
        important = min(
            records, key=lambda m: (-m.importance, m.created_at, m.content), default=None
        )
        if network_attempts:
            raise RuntimeError("unexpected network call in offline evaluation")
        if captor.records:
            raise RuntimeError("world warnings: " + "; ".join(captor.records))
        return {
            "frame": frame,
            "evidence": evidence,
            "operations": operations,
            "warnings": captor.records,
            "controls": {
                "latest_record": render([latest.content] if latest else [])[1],
                "most_important": render([important.content] if important else [])[1],
            },
            "isolation": {
                "pid": os.getpid(),
                "data_root": str(root),
                "initial_memory_count": initial_count,
                "network_attempts": len(network_attempts),
                "clock": clock.iso_utc(clock.utcnow()),
                "user_id": principal.user_id,
                "session_id": principal.session_id,
            },
        }


def main() -> None:
    """Write one isolated world's observation or explicit execution failure."""
    root = Path(sys.argv[1]).resolve()
    try:
        result = execute_world(json.load(sys.stdin), root)
    except Exception as exc:
        result = {"evidence": None, "error": f"{type(exc).__name__}: {exc}"}
    (root / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
