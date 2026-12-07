"""Pure, bounded hints for message-relative dates and mutable environment facts.

These functions never select, reorder, suppress or write memories. Callers add
hints only after their existing selection and length budget have been applied.
"""

import re
from datetime import datetime
from typing import Any

from lantai.core.time import ensure_aware, parse_iso_utc, render_event_time, resolve_display_tz
from lantai.core.time_precision import extract_relative_event_time

MAX_HINT_ITEMS = 3
MAX_HINT_CHARS = 240
MAX_SINGLE_HINT_CHARS = 120

_HISTORICAL_RE = re.compile(r"历史|当时|曾经|首次|最初|原来|以前|过去|旧版")
_PROCEDURAL_RE = re.compile(r"步骤|教程|规范|约定|规则|每次|应当|应该")
_ENVIRONMENT_RE = re.compile(
    r"项目|环境|服务|进程|配置|路径|目录|版本|端口|部署|依赖|任务|进度|数量|额度|配额"
)
_STATE_RE = re.compile(
    r"当前|目前|现在|运行[在中]|已(?:启动|停止|安装|部署)|正在|剩余|已完成"
    r"|(?:路径|目录|版本(?:号)?|端口|配置|进度|数量|额度|配额)(?:是|为|[:：])"
)


def _get(item: object, key: str, default: Any = None) -> Any:
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def is_volatile_environment(item: object) -> bool:
    """Require an environment subject plus state evidence, regardless of decay class.

    A path/version or episodic tag alone proves nothing. History and general
    procedures abstain; metadata can identify the subject, never assert the state.
    """
    content = _get(item, "content", "") or ""
    if not isinstance(content, str) or _HISTORICAL_RE.search(content):
        return False
    if _PROCEDURAL_RE.search(content):
        return False
    metadata = " ".join(
        str(_get(item, key, "") or "") for key in ("memory_type", "namespace", "tags")
    )
    return bool(_ENVIRONMENT_RE.search(content + " " + metadata) and _STATE_RE.search(content))


def render_memory_hint(
    item: object, *, now: datetime, granularity: str = "day", tz: str | None = None
) -> str:
    """Render evidence-backed date labels; use count is never confirmation evidence."""
    volatile = is_volatile_environment(item)
    provenance = _get(item, "provenance") or {}
    relative = provenance.get("relative_event_time") if isinstance(provenance, dict) else None
    relative_parts = []
    if isinstance(relative, dict):
        try:
            anchor = datetime.fromisoformat(relative["anchor"])
            event, _, parsed = extract_relative_event_time(
                relative["expression"], message_time=anchor, source=relative["anchor_source"]
            )
            stored = _get(item, "event_time")
            stored = parse_iso_utc(stored) if isinstance(stored, str) else ensure_aware(stored)
            # Revalidate stored provenance so corrupt metadata cannot invent a date.
            if parsed and event == stored and relative.get("timezone") == "Asia/Shanghai":
                anchor_day = render_event_time({"event_time": anchor}, tz="Asia/Shanghai")
                relative_parts.append(f"原词{parsed['expression']}，以{anchor_day}北京时间消息为准")
                delta = (
                    now.astimezone(resolve_display_tz(tz)).date()
                    - event.astimezone(resolve_display_tz(tz)).date()
                ).days
                relation = (
                    f"日期已过{delta}天"
                    if delta > 0
                    else (f"日期距今{-delta}天" if delta < 0 else "日期在本日")
                )
                relative_parts.append(f"{relation}，结果未知")
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            pass
    if not volatile and not relative_parts:
        return ""
    parts = []
    if granularity != "off":
        # valid_from may be a migration backfill; it cannot establish date provenance.
        for key, label in (("event_time", "发生于"), ("created_at", "记录于")):
            value = render_event_time({"event_time": _get(item, key)}, granularity, tz)
            if value:
                parts.append(label + value)
                break
        else:
            parts.append("日期来源未知")
        parts.extend(relative_parts)
    if volatile:
        parts.append("环境状态，使用前请核实")
    return "（" + "；".join(parts) + "）" if parts else ""


def append_memory_hints(
    lines: list[str], hints: list[str], *, max_total_chars: int | None = None
) -> list[str]:
    """Spend spare space on up to three hints, preserving every base line verbatim."""
    remaining = MAX_HINT_CHARS
    if max_total_chars is not None:
        remaining = min(remaining, max(0, max_total_chars - len("\n".join(lines))))
    output = list(lines)
    count = 0
    for index, (line, hint) in enumerate(zip(lines, hints, strict=True)):
        addition = " " + hint if hint else ""
        if (
            not addition
            or count >= MAX_HINT_ITEMS
            or len(addition) > min(remaining, MAX_SINGLE_HINT_CHARS)
        ):
            continue
        output[index] = line + addition
        remaining -= len(addition)
        count += 1
    return output
