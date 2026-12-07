"""更漏（ADR-0048）写入侧时间精度纪律（票 08）。

I1 不变式（spec §2.5）：event_time 非空 ⇔ precision 非空枚举值；
显式时间提取只认确定性格式（ISO / 中文年月日 / 年份），匹配不到一律
(None, "")——宁 miss 不脏写，绝不猜测回填。
"""

import re
from datetime import UTC, datetime, time, timedelta

from lantai.core.time import iso_utc, resolve_display_tz

PRECISION_ENUM = {"year", "month", "day", "hour", "minute", "second", "fuzzy"}

# 显式时间格式（确定性正则；未来挂相对时间解析器时在此扩展并单独评测）
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_CN_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_CN_YEAR_RE = re.compile(r"(\d{4})年")


def validate_event_time_pair(event_time, precision) -> bool:
    """I1：event_time 非空 ⇔ precision ∈ 枚举；为空 ⇒ precision 必须为空串。"""
    if event_time is None:
        return precision == ""
    return precision in PRECISION_ENUM


def extract_explicit_event_time(text: str) -> tuple:
    """从文本提取显式事件时间；返回 (datetime | None, precision)。

    确定性格式优先级：完整日期（ISO/中文）→ 仅年份。匹配不到 → (None, "")。

    aware UTC（`tzinfo=UTC`）：文本里的日期无时区，按 UTC 解释。带时区是
    本仓纪律而非库强制——锁定的 sqlmodel 0.0.42 无库级防护（naive 写库
    静默落库），提取结果经 `.isoformat()` 落 provenance，再由 promoter
    `fromisoformat` 解析后写入 `MemoryItem.event_time`，全链恒 aware 才能
    时刻可比、落盘形态一致。时刻数值不变
    ——2026-09-15 仍是 2026-09-15 00:00:00 UTC。
    """
    text = text or ""
    m = _ISO_DATE_RE.search(text) or _CN_DATE_RE.search(text)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=UTC)
        except ValueError:
            return None, ""
        return dt, "day"
    m = _CN_YEAR_RE.search(text)
    if m:
        return datetime(int(m.group(1)), 1, 1, tzinfo=UTC), "year"
    return None, ""


RELATIVE_DAY_OFFSETS = {
    "今天": 0,
    "明天": 1,
    "后天": 2,
    "昨天": -1,
    "前天": -2,
    "今晚": 0,
    "明晚": 1,
    "昨晚": -1,
}
_RELATIVE_DAY_RE = re.compile(r"(?<![大说证表声])(?:" + "|".join(RELATIVE_DAY_OFFSETS) + r")(?!性)")
# A second, unsupported date expression makes binding ambiguous, too.
_DATE_NUMBER = r"[\d一二三四五六七八九十百两〇零]+"
_OTHER_DATE_RE = re.compile(
    rf"{_DATE_NUMBER}[年月]|\d{{1,2}}[-/]\d{{1,2}}"
    r"|[上下本这]周|周[一二三四五六日天]|星期|[上下这本]个?月|[去明后前今]年"
    rf"|{_DATE_NUMBER}个?[天日周月年](?:以)?[前后]|大?[大前后]天|[次翌后前]日"
    r"|周末|月[初中末底]|年[初中末底]|[上中下]旬"
)


def extract_relative_event_time(
    text: str, *, message_time: datetime | None = None, source: str = ""
) -> tuple[datetime | None, str, dict]:
    """Parse one closed-vocabulary day relative to a sourced message timestamp.

    Callers may supply only the original message time, never a received/created
    database default. Naive timestamps, missing sources and multiple temporal
    expressions abstain. Day precision does not invent the hour in '今晚'.
    """
    if (
        not isinstance(message_time, datetime)
        or message_time.utcoffset() is None
        or not isinstance(source, str)
        or not source.strip()
    ):
        return None, "", {}
    text = text or ""
    matches = list(_RELATIVE_DAY_RE.finditer(text))
    if len(matches) != 1:
        return None, "", {}
    match = matches[0]
    remainder = text[: match.start()] + text[match.end() :]
    if _OTHER_DATE_RE.search(remainder):
        return None, "", {}
    expression = match.group()
    zone = resolve_display_tz("Asia/Shanghai")
    try:
        day = message_time.astimezone(zone).date() + timedelta(
            days=RELATIVE_DAY_OFFSETS[expression]
        )
        event = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
    except (ValueError, OverflowError):
        return None, "", {}
    return (
        event,
        "day",
        {
            "expression": expression,
            "anchor": iso_utc(message_time),
            "anchor_source": source.strip(),
            "timezone": "Asia/Shanghai",
        },
    )


def extract_message_event_time(
    text: str, *, message_time: datetime | None = None, source: str = ""
) -> tuple[datetime | None, str, dict]:
    """Keep explicit UTC behavior, but abstain on mixed relative/explicit events."""
    if _RELATIVE_DAY_RE.search(text or ""):
        return extract_relative_event_time(text, message_time=message_time, source=source)
    event, precision = extract_explicit_event_time(text)
    return event, precision, {}
