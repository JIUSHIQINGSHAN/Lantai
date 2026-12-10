"""密钥熔断(票 K 第一道闸):检测疑似密钥形状,命中由调用方转待审队列。

只认完整形状,避免把普通代码误伤成密钥。先影子观察(SECRET_GUARD_MODE=shadow)
后才执法(enforce)。不静默丢弃:命中即交人裁决。

X-06 全链路覆盖（v0.63 票 02）：检测与路由逻辑下沉本模块单一真源——
`detect_secret_shapes` / `route_secret_hits`。调用方（dialogue 摄取、
memory_service 写入漏斗）只做挂载，不各自复制 mode 分支。
默认 shadow：enforce 会把「记住：我的 key 是 sk-...」这类**正当**密钥
记忆强制挂起人工裁决，是假阳性放大器；shadow 检测+记录+不阻断，
与 hook 输出面 `test_no_plaintext_secrets_in_hook_output` 一进一出互补。
"""

from __future__ import annotations

import re
import unicodedata

from lantai.core.logger import logger

_SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "openai_key": re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    "aws_access_key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "github_token": re.compile(r"gh[opsu]_[A-Za-z0-9]{20,}"),
    "github_pat": re.compile(r"github_pat_[A-Za-z0-9_]{60,}"),
    "huggingface_token": re.compile(r"hf_[A-Za-z0-9]{34,}"),
    "google_api_key": re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    "slack_token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{20,}"),
    "jwt": re.compile(
        r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
    ),
    "url_password": re.compile(
        r"(?i)(?<![A-Za-z0-9_])(?:[a-z][a-z0-9+.-]*://)[^\s/@:]+:([^\s/@]+)@"
    ),
    "credential_assignment": re.compile(
        r"(?i)\b(?:[A-Z][A-Z0-9_]*)?(?:PASSWORD|PASSWD|TOKEN|SECRET|API_KEY|PRIVATE_KEY|ACCESS_KEY)\s*=\s*([^\s,;]+)"
    ),
}

_REDACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("url_password", _SECRET_PATTERNS["url_password"]),
    ("credential_assignment", _SECRET_PATTERNS["credential_assignment"]),
    *tuple(
        (name, pattern)
        for name, pattern in _SECRET_PATTERNS.items()
        if name not in {"url_password", "credential_assignment"}
    ),
)


def find_secret_shapes(content: str) -> list[str]:
    """返回命中的密钥形状名称列表;无命中返回空列表。"""
    normalized = unicodedata.normalize("NFKC", content or "")
    return [name for name, pat in _SECRET_PATTERNS.items() if pat.search(normalized)]


def redact_secret_text(content: str, *, enabled: bool | None = None) -> str:
    """按开关在写入前替换凭据，保留普通文本与数字原样。"""
    if not content:
        return content or ""
    if enabled is None:
        from lantai.core.settings import settings

        enabled = settings.SECRET_GUARD_REDACT
    if not enabled:
        return content

    # Preserve ordinary full-width prose exactly; NFKC remains the detector's
    # compatibility layer, while redaction itself only rewrites matched spans.
    if not any(pattern.search(content) for _, pattern in _REDACTION_PATTERNS):
        return content
    text = content
    for name, pattern in _REDACTION_PATTERNS:
        if name == "url_password":
            text = pattern.sub(
                lambda match: match.group(0).replace(match.group(1), "<redacted:url_password>"),
                text,
            )
        elif name == "credential_assignment":
            text = pattern.sub(
                lambda match: (
                    match.group(0)[: match.start(1) - match.start()]
                    + "<redacted:credential_assignment>"
                ),
                text,
            )
        else:
            text = pattern.sub(f"<redacted:{name}>", text)
    return text


def detect_secret_shapes(content: str) -> list[str]:
    """按 SECRET_GUARD_MODE 检测并记录（off 直通不检测；shadow/enforce 命中记 warning）。"""
    from lantai.core.settings import settings

    if settings.SECRET_GUARD_MODE == "off":
        return []
    hits = find_secret_shapes(content)
    if hits:
        logger.warning("密钥熔断命中(mode=%s): %s", settings.SECRET_GUARD_MODE, hits)
    return hits


def route_secret_hits(result: dict, secret_hits: list[str]) -> dict:
    """enforce 模式下命中候选转待审队列（宁 miss 不脏写，交用户裁决）。

    `result` 须含 `candidate_id`；dedup merge/update 等无新建候选的分支
    返回原样（候选面没新建内容，既有待审语义不变）。
    """
    from lantai.core.settings import settings

    if not secret_hits or settings.SECRET_GUARD_MODE != "enforce":
        return result
    candidate_id = result.get("candidate_id")
    if not candidate_id:
        return result
    candidate = result.get("_candidate")
    session = result.get("_session")
    if candidate is not None and session is not None:
        from lantai.services.candidate_service import enqueue_rejected_in_session

        enqueue_rejected_in_session(session, candidate, event_ids=result.get("_event_ids"))
        result["status"] = candidate.status
        return result
    from lantai.services.candidate_service import enqueue_rejected

    enqueue_rejected(candidate_id)
    result["status"] = "pending_review"
    return result
