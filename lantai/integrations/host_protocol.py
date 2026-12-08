"""宿主协议归一化层（票 06 宿主矩阵 / 片 01）。

把 shell hook 的协议解析、字段校验与结果渲染从 `scripts/shell_hook.py` 抽出，
使该脚本退化为「读 stdin → 归一化 → 分发 → 渲染 → 写 stdout」的宿主实现之一。

设计约束：
- **纯函数、无 IO、无子进程**——可直测；超时包装不进本层（超时是进程边界的事）。
- **行为逐条平移**：判定顺序与结果须与抽取前的 `_handle_one` 一致，由
  `tests/test_shell_hook.py`（走 `_handle_one` 的既有断言）零改动通过来证明。
- 本层**不含业务逻辑**（不检索、不写库）；handler 侧**不含协议逻辑**。

契约的权威描述见 `docs/host-hook-protocol.md`；决策沿革见 ADR-0006。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from lantai.core.text import normalize_session_id, valid_purge_session_id

# 宿主事件名（`hook_event_name`）的边界：Claude Code 的取值是 PascalCase 短标识
# （SessionStart / UserPromptSubmit / Stop …）。它是**标签不是身份**——超长、非字符串、
# 含控制字符一律置空，让调用方回落到宿主默认值，绝不因为一个坏标签拒绝整帧。
_HOOK_EVENT_MAX_CHARS = 64

# 控制动作按 `type` 精确匹配；其余先按生命周期事件分类，再回落 query。
ACTION_NOOP = "noop"
ACTION_QUERY = "query"
ACTION_DIALOGUE = "dialogue"
ACTION_BACKFILL = "backfill"
ACTION_VETO = "retrieval_veto"
ACTION_CHECKPOINT = "checkpoint"
ACTION_CHECKPOINT_WRITE = "checkpoint_write"
ACTION_SESSION_PURGE = "session_purge"
ACTION_USE_CHECK = "use_check"

_NOOP_EVENTS: frozenset[str] = frozenset(
    {"Stop", "SessionEnd", "PreCompact", "SubagentStop", "Notification"}
)


@dataclass(frozen=True)
class HostRequest:
    """归一化后的宿主请求（不可变值对象）。

    各动作只填自己用得到的字段，其余保持缺省——调用方按 `action` 取用。
    `session_id` 用 `None`/`""` 区分语境（query 缺省 None、dialogue 缺省 ""），
    这是抽取前既有的差异，保留以免改变已落库的来源链值。
    """

    action: str
    query: str = ""
    session_id: str | None = None
    turn: int | None = None
    text: str = ""
    event_id: str = ""
    used_ids: tuple[str, ...] = ()
    request_id: str | None = None
    blocks: dict = field(default_factory=dict)
    event: str = ""
    evidence_ids: tuple[str, ...] = ()
    response: str = ""
    feedback: dict = field(default_factory=dict)


def _normalize_hook_event(value) -> str:
    """宿主事件名归一化：合法标识原样（去首尾空白），否则空串。

    空串的语义是「这一帧没告诉我们事件」——渲染侧据此回落到宿主默认值。
    """
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > _HOOK_EVENT_MAX_CHARS:
        return ""
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        return ""
    return value


def peek_hook_event(raw: str) -> str:
    """只读地取一帧里的事件名（坏帧/缺字段 → 空串）。

    `_handle_one` 需要在 dispatch 之后仍然知道"这一帧是哪个事件触发的"——
    `parse_host_request` 把帧消化成 HostRequest 后原始帧不再保留，而渲染
    （`adapt_response`）必须按真实事件名命名，否则 Claude Code 会把整帧当
    错误丢弃（票 `.scratch/multi-client-adaptation-20261124/issues/01`）。
    本函数与 `parse_host_request` 共用 `json.loads` 与同一归一化规则，不重复校验。
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return _normalize_hook_event(data.get("hook_event_name"))


def _hermes_shell_user_message(data: dict) -> str:
    """Hermes shell hook 原生线格式里的本轮用户原话；不是该格式返回空串。

    Hermes（v0.23.1 `agent/shell_hooks.py::_serialize_payload`；官方文档
    `website/docs/user-guide/features/hooks.md` 「JSON wire protocol」）给 shell
    hook 的 stdin 是 `{hook_event_name, tool_name, tool_input, session_id, cwd,
    profile, extra}`：顶层**没有** `query`/`message`/`prompt`，`pre_llm_call` 的
    `user_message` 等事件参数全在 `extra` 里。此前只认顶层三字段，CLI 模式
    （config.yaml `hooks: pre_llm_call` → `scripts/shell_hook.py`）每轮都按空查询
    处理，检索一次都没跑过（真 Hermes v0.23.1 端到端实测：4 轮 4 个 `{}`，
    retrieval_event 0 行）。

    只在 `hook_event_name == "pre_llm_call"` 时取：其余事件（含 Claude Code 的
    SessionStart 等）保持原来的空查询语义，不改它们的行为。多模态轮的
    `user_message` 是 content parts 列表，取其中的 text 段拼起来。
    """
    if data.get("hook_event_name") != "pre_llm_call":
        return ""
    extra = data.get("extra")
    if not isinstance(extra, dict):
        return ""
    msg = extra.get("user_message")
    if isinstance(msg, str):
        return msg
    if isinstance(msg, list):
        texts = [
            p.get("text")
            for p in msg
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ]
        return "\n".join(t for t in texts if t.strip())
    return ""


def parse_host_request(raw: str) -> HostRequest | None:
    """把宿主输入帧归一化为 `HostRequest`；无效帧返回 `None`（调用方降级为 `{}`）。

    无效的定义（宁 miss 不脏写）：空串/纯空白、非 JSON、**非对象 JSON**、
    或该动作的关键字段不合法（见各分支）。

    非对象 JSON（`[1,2]` / `null` / `123` / `"str"`）此前会让 `_handle_one`
    抛 `AttributeError`——在 `--serve` 常驻循环里一个畸形帧即打死进程。本层
    统一返回 `None`（坏帧静默降级，不拖垮宿主）。
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    event = _normalize_hook_event(data.get("hook_event_name"))
    action = data.get("type")

    if action == ACTION_DIALOGUE:
        text = data.get("text", "")
        if not isinstance(text, str) or not text.strip():
            return None
        # 来源链（P0 票02）：会话标识经单一真源归一化，缺省 ""（宁 miss 不脏写）
        session_id = normalize_session_id(data.get("session_id"), default="")
        # turn 契约 1-based：0/负数/非整数/布尔一律非法（布尔是 int 子类，须显式排除）
        turn = data.get("turn")
        if not isinstance(turn, int) or isinstance(turn, bool) or turn < 1:
            turn = None
        return HostRequest(
            action=ACTION_DIALOGUE,
            text=text,
            session_id=session_id,
            turn=turn,
            event=event,
        )

    if action == ACTION_BACKFILL:
        event_id = data.get("event_id")
        used_ids = data.get("used_ids")
        # 回执是整体覆盖语义：空表/非法表会抹掉既有弱标注，故整帧拒绝
        if not (isinstance(event_id, str) and event_id):
            return None
        if not isinstance(used_ids, list) or not used_ids:
            return None
        if not all(isinstance(x, str) for x in used_ids):
            return None
        rid = data.get("request_id")
        request_id = rid if isinstance(rid, str) and rid.strip() else None
        return HostRequest(
            action=ACTION_BACKFILL,
            event_id=event_id,
            used_ids=tuple(used_ids),
            event=event,
            request_id=request_id,
        )

    if action == ACTION_VETO:
        # 否决帧（ADR-0084）：宿主否决了一轮，按 event_id 作废该检索事件。
        # 缺 event_id 无法定位事件，整帧拒绝（同 backfill 的整体拒绝语义）。
        event_id = data.get("event_id")
        if not (isinstance(event_id, str) and event_id.strip()):
            return None
        return HostRequest(action=ACTION_VETO, event_id=event_id, event=event)

    if action == ACTION_USE_CHECK:
        event_id = data.get("event_id")
        ids = data.get("evidence_ids")
        response = data.get("response")
        feedback = data.get("feedback", {})
        if not (
            isinstance(event_id, str)
            and event_id.strip()
            and isinstance(ids, list)
            and 0 < len(ids) <= 200
            and all(isinstance(mid, str) and mid.strip() for mid in ids)
            and isinstance(response, str)
            and response.strip()
            and len(response) <= 200_000
            and isinstance(feedback, dict)
        ):
            return None
        if any(
            mid not in ids
            or not isinstance(flags, dict)
            or any(
                key not in {"helped", "user_accepted"} or type(value) is not bool
                for key, value in flags.items()
            )
            for mid, flags in feedback.items()
        ):
            return None
        return HostRequest(
            action=ACTION_USE_CHECK,
            event_id=event_id,
            evidence_ids=tuple(dict.fromkeys(ids)),
            response=response,
            event=event,
            feedback=feedback,
        )

    if action == ACTION_CHECKPOINT:
        return HostRequest(action=ACTION_CHECKPOINT, event=event)

    if action == ACTION_SESSION_PURGE:
        session_id = data.get("session_id")
        if not valid_purge_session_id(session_id):
            return None
        return HostRequest(action=ACTION_SESSION_PURGE, session_id=session_id, event=event)

    if action == ACTION_CHECKPOINT_WRITE:
        # 注意：此处 session_id 不过 normalize_session_id（抽取前的既有差异），
        # 保留原样以免改变已落库的来源链值；见 Comments「已知不一致」。
        session_id = data.get("session_id", "")
        blocks = data.get("blocks")
        if not isinstance(session_id, str) or not isinstance(blocks, dict):
            return None
        return HostRequest(
            action=ACTION_CHECKPOINT_WRITE, session_id=session_id, blocks=blocks, event=event
        )

    # 非控制帧：取查询串供 SessionStart 判定，普通帧再回落 query。字段按 falsy
    # 回退，非字符串（如 123）视为无效帧而非交由下游抛错。
    # 顶层三字段都缺时，再认 Hermes shell hook 的原生线格式（extra.user_message）。
    query = (
        data.get("query")
        or data.get("message")
        or data.get("prompt")
        or _hermes_shell_user_message(data)
    )

    # 会话启动读底本（ADR-0022）：宿主的 `SessionStart` 帧**不带 prompt**，
    # 若按空查询回落，只会拿到画像兜底帧，底本永远注入不出去（票
    # `.scratch/multi-client-adaptation-20261124/issues/01` 实测：
    # SessionStart 事件名的修好之后，注入内容仍是画像而非五段快照）。
    # 只在"这一帧声明了 SessionStart 且确实没有查询串"时才转到 checkpoint，
    # 其余情况（Hermes 不带事件名、手工帧自带 query）行为不变。
    if event == "SessionStart" and not (isinstance(query, str) and query.strip()):
        return HostRequest(action=ACTION_CHECKPOINT, event=event)
    if event in _NOOP_EVENTS:
        return HostRequest(action=ACTION_NOOP, event=event)
    if not isinstance(query, str):
        return None
    return HostRequest(
        action=ACTION_QUERY,
        query=query,
        session_id=normalize_session_id(data.get("session_id"), default=None),
        event=event,
    )


def render_host_response(result: dict) -> str:
    """把标准结果渲染为宿主输出帧（UTF-8 JSON，中文不转义）。

    票 52 登记项：allow_nan=False 把「统计代码未来引入 NaN → 静默产出非法
    JSON 帧」转成显式 ValueError（调用方 serve 循环有守卫接住，不杀进程）。
    NaN 不可达有序列化面审计背书（RRF/余弦/BM25/除法全有守卫）。
    """
    return json.dumps(result, ensure_ascii=False, allow_nan=False)
