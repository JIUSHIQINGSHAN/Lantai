"""Small synthetic offline controls using production parsing and hint functions.

The deterministic reader checks instrumentation only: when prompted to review it
uses the supplied fixture's live value. This cannot establish LLM improvements.
Every case is an independent one-memory frame; multi-item budgets have separate tests.
"""

from datetime import UTC, datetime

from lantai.core.memory_hints import append_memory_hints, render_memory_hint
from lantai.core.time import iso_utc
from lantai.core.time_precision import extract_message_event_time

# Labels are independently specified, never derived from the classifier.
ENVIRONMENT_CASES = (
    ("项目当前使用 Python 3.14", True),
    ("服务目前已停止", True),
    ("项目路径为 /srv/app", True),
    ("服务运行在 /srv/web", True),
    ("配置端口是8767", True),
    ("当前任务进度为3/5", True),
    ("项目依赖版本为1.2.3", True),
    ("环境已安装数据库", True),
    ("服务正在运行", True),
    ("当前配额剩余10次", True),
    ("部署目前已完成", True),
    ("任务数量为5个", True),
    ("用户喜欢中文回答", False),
    ("用户偏好简短回答", False),
    ("2024年首次部署使用 Python 3.12", False),
    ("历史版本号为1.2.3", False),
    ("部署步骤：执行 /srv/app/start.sh", False),
    ("版本号遵循语义版本规范", False),
    ("路径约定：每次从项目根目录启动", False),
    ("端口检查教程", False),
    ("环境配置应当保留备份", False),
    ("最初项目目录为 /srv/old", False),
    ("服务当时运行在端口8080", False),
    ("用户偏爱版本清晰的教程", False),
)


def evaluate_time_hints() -> dict:
    """Return hand-auditable date metrics and none/all/targeted reader controls."""
    anchor = datetime(2026, 12, 31, 16, 30, tzinfo=UTC)
    date_cases = (
        ("今天", "2026-12-31T16:00:00.000000+00:00"),
        ("今晚", "2026-12-31T16:00:00.000000+00:00"),
        ("明天", "2027-01-01T16:00:00.000000+00:00"),
        ("明晚", "2027-01-01T16:00:00.000000+00:00"),
        ("昨天", "2026-12-30T16:00:00.000000+00:00"),
        ("昨晚", "2026-12-30T16:00:00.000000+00:00"),
        ("前天", "2026-12-29T16:00:00.000000+00:00"),
        ("后天", "2027-01-02T16:00:00.000000+00:00"),
        ("明天体检，今晚早睡", None),
        ("5月6日体检", None),
        ("下周三答辩", None),
        ("大后天出发", None),
        ("明天或上个月", None),
        ("明天或2026年5月6日", None),
        ("明天或三天后体检", None),
        ("明天或五月六日体检", None),
        ("说明天气变化", None),
        ("后天性疾病", None),
        ("明天或一周后体检", None),
        ("明天或月末体检", None),
        ("明天或下旬体检", None),
    )
    supported = sum(expected is not None for _, expected in date_cases)
    correct = hits = misbindings = 0
    details = []
    for text, expected in date_cases:
        event, _, _ = extract_message_event_time(
            text, message_time=anchor, source="offline:message"
        )
        actual = iso_utc(event) if event else None
        correct += actual == expected
        hits += expected is not None and actual is not None
        misbindings += actual is not None and actual != expected
        details.append({"text": text, "expected": expected, "actual": actual})

    groups = {}
    for mode in ("none", "all", "targeted"):
        missed = extra = answers = added = maximum = 0
        rows = []
        for content, needs_review in ENVIRONMENT_CASES:
            item = {"content": content, "created_at": anchor}
            hint = (
                render_memory_hint(item, now=anchor)
                if mode == "targeted"
                else "（来自记忆，使用前请核实）"
                if mode == "all"
                else ""
            )
            frame = append_memory_hints([content], [hint])[0]
            review = "使用前请核实" in frame
            # Synthetic live state differs only for environment-state cases.
            stored_value, live_value = "old", "new" if needs_review else "old"
            answer = live_value if review else stored_value
            missed += needs_review and not review
            extra += not needs_review and review
            answers += answer == live_value
            delta = len(frame) - len(content)
            added += delta
            maximum = max(maximum, delta)
            rows.append(
                {
                    "content": content,
                    "needs_review": needs_review,
                    "reviewed": review,
                    "added_chars": delta,
                }
            )
        groups[mode] = {
            "cases": len(ENVIRONMENT_CASES),
            "missed_reviews": missed,
            "extra_reviews": extra,
            "correct_answers": answers,
            "added_chars": added,
            "max_added_chars": maximum,
            "details": rows,
        }
    return {
        "reader": "deterministic fixture reader; not a real model",
        "dates": {
            "supported": supported,
            "abstentions": len(date_cases) - supported,
            "correct": correct,
            "coverage": hits / supported,
            "misbindings": misbindings,
            "details": details,
        },
        "hints": groups,
    }
