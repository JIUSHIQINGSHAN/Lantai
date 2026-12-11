"""开关开了但没配命名空间时，旧核心记忆块不能被静默摘掉（巡检 2026-12-11）。

ADR-0110：核心常驻「开启时还须明确配置命名空间」。`load_core_profile` 在命名空间为空时
按未启用处理（回执 enabled=False、不送封存块）。宿主钩子的旧核心读取口必须同口径：
只有封存路径真正生效（开关 + 命名空间）时才让出常驻槽，否则普通 CoreMemoryBlock
照旧注入——不能出现「封存块没送、旧核心块也没了」的空档。
"""

import importlib.util
from pathlib import Path

import pytest

from lantai.core.settings import settings

_CORE_TEXT = "合成核心：回答一律用简体中文。"


def _load_hook(name: str):
    path = Path(__file__).parents[1] / "scripts" / "shell_hook.py"
    spec = importlib.util.spec_from_file_location(name, path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _seed_plain_core_block(factory) -> None:
    from lantai.models.tables import CoreMemoryBlock

    with factory() as session:
        session.add(
            CoreMemoryBlock(
                id="core-synthetic-policy",
                block="policy",
                content=_CORE_TEXT,
                namespace="default",
                user_id="default",
            )
        )
        session.commit()


@pytest.mark.parametrize("namespace", ["", "   "])
def test_enabled_without_namespace_keeps_legacy_core_block(param_env, monkeypatch, namespace):
    factory, _ = param_env
    _seed_plain_core_block(factory)
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", namespace)
    monkeypatch.setattr(settings, "LANTAI_HOOK_USER_ID", "")
    hook = _load_hook("resident_unscoped_hook")

    persona = hook._build_resident_persona()
    assert _CORE_TEXT in persona
    frame = hook.build_context("你好")
    assert _CORE_TEXT in frame.get("context", "")
    # 封存路径未生效：不应伪造回执
    assert "core_profile_receipt" not in frame


def test_disabled_switch_keeps_legacy_core_block(param_env, monkeypatch):
    """对照：开关关着时旧核心块本来就注入，修复前后都应通过。"""
    factory, _ = param_env
    _seed_plain_core_block(factory)
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", False)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "")
    hook = _load_hook("resident_disabled_hook")
    assert _CORE_TEXT in hook._build_resident_persona()


def test_enabled_with_namespace_still_owns_slot(param_env, monkeypatch):
    """对照：开关 + 命名空间都配了，旧读取口照 ADR-0110 让出常驻槽，修复前后都应通过。"""
    factory, _ = param_env
    _seed_plain_core_block(factory)
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "synthetic")
    hook = _load_hook("resident_scoped_hook")
    assert _CORE_TEXT not in hook._build_resident_persona()


@pytest.mark.parametrize("namespace", ["", "   "])
@pytest.mark.parametrize("variant", ["valid", "tampered", "other-tenant", "ownerless", "malformed"])
def test_unscoped_switch_restores_only_plain_blocks(param_env, monkeypatch, namespace, variant):
    """A missing sealed namespace must not open an unverified sealed read path."""
    from sqlmodel import select

    from lantai.cognition.shishi import ShishiEngine
    from lantai.core.acl import Principal
    from lantai.models.tables import CoreMemoryBlock

    factory, _ = param_env
    _seed_plain_core_block(factory)
    sealed_text = "合成封存块必须经过明确命名空间与验真。"
    with factory() as session:
        ShishiEngine(session, principal=Principal(user_id="default")).seal_core_memory(
            "identity", sealed_text, namespace="default"
        )
        row = session.exec(select(CoreMemoryBlock).where(CoreMemoryBlock.block == "identity")).one()
        if variant == "tampered":
            row.content += "合成篡改"
        elif variant == "other-tenant":
            row.tenant_id = "synthetic-other-tenant"
        elif variant == "ownerless":
            row.user_id = None
        elif variant == "malformed":
            row.agent_id = "broken:sealed"
        session.add(row)
        session.commit()
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", True)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", namespace)
    monkeypatch.setattr(settings, "LANTAI_HOOK_USER_ID", "")
    frame = _load_hook("resident_unscoped_seal_hook").build_context("你好")
    assert _CORE_TEXT in frame.get("context", "")
    assert sealed_text not in frame.get("context", "")
    assert "core_profile_receipt" not in frame
