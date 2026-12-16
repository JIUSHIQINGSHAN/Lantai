"""钩子旧核心读取口要按 `LANTAI_HOOK_USER_ID` 读核心块（票 90 同口径，巡检 2026-12-16）。

票 90 让钩子的检索（`_hook_principal`）、写入（#81）和封存核心路径
（`_load_resident_context`）都按配置的属主走，但 `_build_resident_persona` 里的
旧核心读取口还是 `get_core_memory()` 不带身份，固定收敛到 `default`：
配了属主后，该属主自己的核心块注入不了，反而注入 `default` 名下的块。
"""

import importlib.util
from pathlib import Path

import pytest

from lantai.core.settings import settings

_OWNER_TEXT = "合成核心：属主 alice 的回答语言偏好。"
_DEFAULT_TEXT = "合成核心：default 名下的旧块。"
_NULL_TEXT = "合成核心：迁移前无属主的老块。"


def _load_hook(name: str):
    path = Path(__file__).parents[1] / "scripts" / "shell_hook.py"
    spec = importlib.util.spec_from_file_location(name, path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _seed(factory) -> None:
    from lantai.models.tables import CoreMemoryBlock

    with factory() as session:
        for row_id, block, content, owner in (
            ("core-owner", "policy", _OWNER_TEXT, "alice"),
            ("core-default", "task", _DEFAULT_TEXT, "default"),
            ("core-null", "identity", _NULL_TEXT, None),
        ):
            session.add(
                CoreMemoryBlock(
                    id=row_id, block=block, content=content, namespace="default", user_id=owner
                )
            )
        session.commit()


@pytest.fixture
def plain_core(param_env, monkeypatch):
    factory, _ = param_env
    _seed(factory)
    monkeypatch.setattr(settings, "CORE_PROFILE_INJECTION_ENABLED", False)
    monkeypatch.setattr(settings, "CORE_PROFILE_NAMESPACE", "")
    return monkeypatch


def test_configured_owner_reads_own_core_block(plain_core):
    plain_core.setattr(settings, "LANTAI_HOOK_USER_ID", "alice")
    plain_core.setattr(settings, "LANTAI_HOOK_ROLE", "user")
    context = _load_hook("core_owner_hook").build_context("你好").get("context", "")
    assert _OWNER_TEXT in context
    # NULL 属主老行按 get_core_memory 口径对任何非 admin 可见
    assert _NULL_TEXT in context
    # 配了 alice 就不该再读 default 名下的块（同检索与写入）
    assert _DEFAULT_TEXT not in context


def test_configured_owner_whitespace_is_unset(plain_core):
    """对照：全是空格等于没配，修复前后都按 default 读。"""
    plain_core.setattr(settings, "LANTAI_HOOK_USER_ID", "   ")
    context = _load_hook("core_blank_owner_hook").build_context("你好").get("context", "")
    assert _DEFAULT_TEXT in context
    assert _NULL_TEXT in context
    assert _OWNER_TEXT not in context


def test_unconfigured_owner_keeps_default_view(plain_core):
    """对照：没配属主时行为与修复前完全一样。"""
    plain_core.setattr(settings, "LANTAI_HOOK_USER_ID", "")
    context = _load_hook("core_unset_owner_hook").build_context("你好").get("context", "")
    assert _DEFAULT_TEXT in context
    assert _NULL_TEXT in context
    assert _OWNER_TEXT not in context


def test_admin_role_sees_all_core_blocks(plain_core):
    """对照：LANTAI_HOOK_ROLE=admin 享全表口径（host-hook-protocol 文档）。"""
    plain_core.setattr(settings, "LANTAI_HOOK_USER_ID", "alice")
    plain_core.setattr(settings, "LANTAI_HOOK_ROLE", "admin")
    context = _load_hook("core_admin_owner_hook").build_context("你好").get("context", "")
    assert _OWNER_TEXT in context
    assert _DEFAULT_TEXT in context
    assert _NULL_TEXT in context
