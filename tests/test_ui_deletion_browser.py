"""Source deletion uses the real product dialog and its observable request boundary."""

import base64
from pathlib import Path

import pytest

from tests.support.ui_browser import CDP, chromium, product_server


def _preview(*, blocked: bool = False) -> dict:
    return {
        "source_kind": "memory",
        "source_id": "source",
        "preview_token": "synthetic-preview-token",
        "affected": [
            {
                "id": "derived",
                "content": '<img src=x onerror="window.__injected=true">合成结论',
                "disposition": "unsupported",
            }
        ],
        "artifacts": [
            {
                "kind": "proposal",
                "id": "proposal",
                "disposition": "invalidate",
                "reason": "source_deleted",
            }
        ],
        "blocked": blocked,
        "blockers": (
            [{"kind": "document", "id": "shared", "reason": "shared_source_copy"}]
            if blocked
            else []
        ),
    }


async def _open_deletion(browser: CDP) -> None:
    await browser.evaluate("document.querySelector('[data-view=terminal]').click()")
    await browser.wait("document.querySelector('.graph-node')")
    await browser.evaluate(
        "document.querySelector('.graph-node').dispatchEvent(new MouseEvent('click', {bubbles: true}))"
    )
    await browser.wait("!document.querySelector('#nodeEditor').hidden")
    await browser.evaluate(
        "document.querySelector('#neDeleteBtn').focus(); document.querySelector('#neDeleteBtn').click()"
    )
    await browser.wait("document.querySelector('#deletionDialog').open")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1440])
async def test_deletion_preview_is_safe_text_and_cancel_never_applies(
    tmp_path: Path, width: int
) -> None:
    with product_server(deletion_preview=_preview()) as (url, requests, unexpected):
        async with chromium(tmp_path, url, width) as browser:
            await _open_deletion(browser)
            tree = await browser.send("Accessibility.getFullAXTree")
            assert [
                row.get("name", {}).get("value")
                for row in tree["nodes"]
                if row.get("role", {}).get("value") == "dialog" and not row.get("ignored")
            ] == ["删除来源前检查"]
            assert await browser.evaluate("document.activeElement.textContent") == "取消"
            assert await browser.evaluate("document.querySelector('#deletionImpact img')") is None
            assert await browser.evaluate("window.__injected") is None
            assert await browser.evaluate(
                "document.querySelector('#deletionImpact').textContent.includes('修改提案')"
            )
            assert await browser.evaluate(
                "(() => { const dialog = document.querySelector('#deletionDialog'); "
                "const r = dialog.getBoundingClientRect(); return r.left >= 0 && "
                "r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight && "
                "dialog.scrollWidth <= dialog.clientWidth; })()"
            )
            shot = await browser.send("Page.captureScreenshot", {"format": "png"})
            (tmp_path / "deletion-preview.png").write_bytes(base64.b64decode(shot["data"]))
            await browser.key("Escape", "Escape", 27)
            await browser.wait("!document.querySelector('#deletionDialog').open")
            assert await browser.evaluate("document.activeElement.id") == "neDeleteBtn"
            await _open_deletion(browser)
            await browser.evaluate(
                "document.querySelector('#deletionDialog [value=cancel]').click()"
            )
            await browser.wait("!document.querySelector('#deletionDialog').open")
            assert not [row for row in requests if row[1] == "/deletions/apply"]
        assert unexpected == []


@pytest.mark.asyncio
async def test_confirm_sends_exact_preview_once_and_removes_affected_nodes(tmp_path: Path) -> None:
    with product_server(deletion_preview=_preview()) as (url, requests, unexpected):
        async with chromium(tmp_path, url) as browser:
            await _open_deletion(browser)
            await browser.evaluate(
                "document.querySelector('#deletionDialog [value=delete]').click()"
            )
            await browser.wait("document.querySelectorAll('.graph-node').length === 0")
            assert [row[2] for row in requests if row[1] == "/deletions/apply"] == [
                {
                    "source_kind": "memory",
                    "source_id": "source",
                    "action": "delete",
                    "preview_token": "synthetic-preview-token",
                    "confirm": True,
                }
            ]
            assert await browser.evaluate("document.querySelector('#nodeEditor').hidden")
        assert unexpected == []


@pytest.mark.asyncio
async def test_stale_confirmation_preserves_nodes_and_requires_a_new_preview(
    tmp_path: Path,
) -> None:
    with product_server(deletion_preview=_preview(), deletion_apply_status=409) as (
        url,
        requests,
        unexpected,
    ):
        async with chromium(tmp_path, url) as browser:
            await _open_deletion(browser)
            await browser.evaluate(
                "document.querySelector('#deletionDialog [value=delete]').click()"
            )
            await browser.wait(
                "document.querySelector('#toast').textContent.includes('请重新检查')"
            )
            assert await browser.evaluate("document.querySelectorAll('.graph-node').length") == 2
            await _open_deletion(browser)
            assert len([row for row in requests if row[1] == "/deletions/preview"]) == 2
            await browser.key("Escape", "Escape", 27)
            await browser.wait("!document.querySelector('#deletionDialog').open")
            assert len([row for row in requests if row[1] == "/deletions/apply"]) == 1
        assert unexpected == []


@pytest.mark.asyncio
async def test_blocked_deletion_displays_reason_and_disables_both_actions(tmp_path: Path) -> None:
    preview = _preview(blocked=True)
    with product_server(deletion_preview=preview) as (url, requests, unexpected):
        async with chromium(tmp_path, url) as browser:
            await _open_deletion(browser)
            assert await browser.evaluate(
                "document.querySelector('#deletionImpact').textContent.includes('暂不能删除')"
            )
            assert await browser.evaluate(
                "[...document.querySelectorAll('#deletionDialog [value=retract], #deletionDialog [value=delete]')].every(button => button.disabled)"
            )
            await browser.key("Enter", "Enter", 13)
            await browser.wait("!document.querySelector('#deletionDialog').open")
            assert not [row for row in requests if row[1] == "/deletions/apply"]
            preview["blocked"], preview["blockers"] = False, []
            await _open_deletion(browser)
            assert await browser.evaluate(
                "[...document.querySelectorAll('#deletionDialog [value=retract], #deletionDialog [value=delete]')].every(button => !button.disabled)"
            )
            await browser.key("Escape", "Escape", 27)
            await browser.wait("!document.querySelector('#deletionDialog').open")
            assert not [row for row in requests if row[1] == "/deletions/apply"]
        assert unexpected == []
