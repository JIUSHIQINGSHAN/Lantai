"""兰台记忆注入 + 对话自动写入插件（serve/桌面模式专用）。

背景：Hermes 桌面版走 ``serve`` 命令，不在 _AGENT_COMMANDS 集合
（{None, chat, acp, rl}）里，因此 shell hooks（pre_llm_call）不会被注册。
本插件通过 Python 插件通道注册 pre_llm_call / on_session_end 回调，等效实现：

  - pre_llm_call：每轮对话前检索兰台记忆 → 注入 user message
    → 记录检索事件；同时把 user_message 累积到会话缓冲（v0.5 对话写通道原料）
  - post_llm_call：按会话和轮次挂载回答，等待轮次结束检查后再核验采用迹象
  - on_session_end：每轮对话结束触发 → 缓冲 flush 给 shell_hook 对话通道
    → ingest_dialogue（fastpath 直通 / 提取建候选 / 闲聊沙汰为 rejected，ADR-0026）

实现策略：常驻子进程跑 ``shell_hook.py --serve``（NDJSON 循环），
消除冷启动开销（chromadb/jieba 只加载一次，热处理亚秒级）。
回调只写一行请求、读一行响应。

安全边界：
- 子进程启动失败/失活 → 静默降级返回 None（Hermes 忽略 None）
- 单次请求 5 秒硬超时（防卡死）；对话写入 30 秒超时（含 LLM 提取）
  （票 73 落地：_exchange_line 看门狗，超时 kill 子进程走既有异常路径自愈）
- 任何异常绝不抛出（插件不能拖慢/搞崩 Hermes）
- 会话缓冲有界（条数/总字符上限，防长期会话内存膨胀）
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)


# ── 路径自适应探测（彻底移除硬编码，ADR-0029/Ticket 06）───────────────
def resolve_hook_paths() -> tuple[str, str]:
    """自适应探测 Python 解释器与 shell_hook.py 路径。

    探测优先级：
    1. 环境变量 LANTAI_PYTHON 与 LANTAI_SHELL_HOOK
    2. 基于当前文件所在目录向上遍历仓库根目录
    3. 常见工作区根目录回退
    4. sys.executable 回退
    """
    hook_path: Path | None = None
    if "LANTAI_SHELL_HOOK" in os.environ:
        explicit = Path(os.environ["LANTAI_SHELL_HOOK"])
        if not explicit.is_absolute() or not explicit.is_file():
            return "", ""
        hook_path = explicit.resolve()

    if not hook_path:
        # 当前文件在 hermes-plugin/lantai-hook/__init__.py，上两层即为仓库根目录
        here = Path(__file__).resolve()
        for parent in here.parents:
            cand = parent / "scripts" / "shell_hook.py"
            if cand.is_file():
                hook_path = cand.resolve()
                break

    if not hook_path:
        for r in [
            Path.cwd(),
            Path.home() / "Desktop" / "记忆",
            Path.home() / "Projects" / "记忆",
            Path.home() / "记忆",
        ]:
            cand = r / "scripts" / "shell_hook.py"
            if cand.is_file():
                hook_path = cand.resolve()
                break

    py_path: Path | None = None
    if "LANTAI_PYTHON" in os.environ:
        explicit = Path(os.environ["LANTAI_PYTHON"])
        if not explicit.is_absolute() or not explicit.is_file():
            return "", ""
        py_path = explicit.resolve()

    if not py_path and hook_path:
        repo_root = hook_path.parent.parent
        venv_py = (
            repo_root / ".venv" / "Scripts" / "python.exe"
            if sys.platform == "win32"
            else repo_root / ".venv" / "bin" / "python"
        )
        if venv_py.is_file():
            py_path = venv_py.resolve()

    if not py_path:
        py_path = Path(sys.executable).resolve()

    return str(py_path), str(hook_path) if hook_path else ""


_VENV_PY, _SHELL_HOOK = resolve_hook_paths()


def validate_config() -> bool:
    """Only launch a local, existing interpreter and hook; never guess past bad overrides."""
    return all(p and Path(p).is_absolute() and Path(p).is_file() for p in (_VENV_PY, _SHELL_HOOK))


# ── 插件墙必须严格长于服务端墙（巡检 2026-11-08 1200）────────────────────
# serve 子进程自己有一道墙（settings.SHELL_HOOK_TIMEOUT / SHELL_HOOK_DIALOGUE_TIMEOUT）：
# 超墙即回降级帧，被放弃的工作线程在后台跑完、照常落库。插件这道 watchdog 墙
# 到点会 kill 整个子进程——若两墙等宽（此前对话通道 30s == 30s），到点时谁先
# 触发是竞态，实测 watchdog 几乎总是先到：慢提取那一轮被连进程杀掉、对话静默
# 丢失，同进程里其他后台线程一并陪葬，下一条还得冷启动。所以插件墙 = 服务端墙
# + 宽限：服务端墙先到、回降级帧、子进程存活；插件墙只兜「子进程真卡死」。
# 服务端墙读取口径与 serve 子进程一致：进程环境变量优先（子进程继承本进程
# 环境），其次仓库根 .env（settings 的 env_file），都没有回落 settings 默认值。
_SERVER_HOOK_TIMEOUT_DEFAULT = 2.0  # == settings.SHELL_HOOK_TIMEOUT 默认
_SERVER_DIALOGUE_TIMEOUT_DEFAULT = 30.0  # == settings.SHELL_HOOK_DIALOGUE_TIMEOUT 默认
_REQUEST_GRACE = 3.0  # 注入类请求宽限（秒）
_DIALOGUE_GRACE = 5.0  # 对话写入宽限（秒）：降级帧回传 + 线程 join 抖动
_REQUEST_TIMEOUT_FLOOR = 5.0  # 注入请求承诺下限（票 73：默认 5s 不变）


def _dotenv_value(env_path: Path, name: str) -> str | None:
    """从 .env 读单个键（最小解析：KEY=VALUE、可选 export 前缀/引号/行尾注释）。"""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    found: str | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, value = line.partition("=")
        if key.strip() != name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].split("\t#", 1)[0].strip()
        found = value  # 同名多行取最后一行（与 dotenv 覆盖语义一致）
    return found


def _server_wall(name: str, default: float, hook_path: str | None = None) -> float:
    """读 serve 子进程实际生效的服务端墙（秒）；非法/非正值回落默认。"""
    raw = os.environ.get(name)
    if raw is None:
        hp = _SHELL_HOOK if hook_path is None else hook_path
        if hp:
            raw = _dotenv_value(Path(hp).resolve().parent.parent / ".env", name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _plugin_walls(hook_path: str | None = None) -> tuple[float, float]:
    """返回 (注入请求墙, 对话写入墙)，均严格长于对应服务端墙。"""
    hook_wall = _server_wall("SHELL_HOOK_TIMEOUT", _SERVER_HOOK_TIMEOUT_DEFAULT, hook_path)
    dialogue_wall = _server_wall(
        "SHELL_HOOK_DIALOGUE_TIMEOUT", _SERVER_DIALOGUE_TIMEOUT_DEFAULT, hook_path
    )
    return (
        max(_REQUEST_TIMEOUT_FLOOR, hook_wall + _REQUEST_GRACE),
        dialogue_wall + _DIALOGUE_GRACE,
    )


# 注入请求超时（默认 5s）/ 对话写入请求超时（默认 30s 服务端墙 + 5s 宽限 = 35s，含 LLM 提取）
_REQUEST_TIMEOUT, _DIALOGUE_TIMEOUT = _plugin_walls()
_MIN_QUERY_CHARS = 2
# 注：此处曾有 `_TRIGGER_WORDS` 触发词表，服务于「≤15 字且无触发词就跳过」的
# 插件侧硬预过滤。该预过滤已在续审 2026-10-31 P0-3 删除（它先于 serve 的
# gate.prefilter.relevance_check 拦截，使短问句的常驻画像对 Hermes 全部失效）；
# 表本身无人引用，一并清除——插件侧不得留第二道门，也不得留下诱饵。
# 会话缓冲上限（防膨胀）：条数与总字符
_SESSION_BUFFER_MAX_MSGS = 200
_SESSION_BUFFER_MAX_CHARS = 200_000
_RESPONSE_MAX_CHARS = 20_000

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_proc_ready = False  # 子进程是否已通过就绪探测
# v0.5：会话缓冲——session_id → [{"text": str, "turn": int}]（on_session_end flush 用）
# turn 为该会话内的单调递增序号（P0 票02：随来源链透传给 ingest_dialogue）；
# 缓冲头部淘汰不影响计数（审查整改：len(buf)+1 会在长会话产生重复序号）
_session_buffers: dict[str, list[dict]] = {}
_session_turns: dict[str, int] = {}
# v0.15（ADR-0022）：已注入底本（checkpoint）的会话集——每会话首轮注入一次
_checkpoint_injected: set[str] = set()
_checkpoint_claims: dict[str, str] = {}
_CHECKPOINT_INJECTED_MAX = 50  # 防会话集无限膨胀（只影响首轮注入标记）
# Hermes v0.22.6+：别的插件在 pre_llm_call 返回 {"action": "block"} 否决这一轮时，
# 本轮 on_session_end 的 turn_exit_reason 就是这个值（agent/turn_context.py）。
# 被否决的一轮从未发给模型（多用于 DLP 拦截密码、密钥），兰台也不能把原话写进记忆。
_PRE_LLM_BLOCK_EXIT_REASON = "blocked_by_plugin_pre_llm_call"

# ── 非主会话只读（周报 2026-11-08 改进 1，巡检 2026-11-13 22:00 落地）──────────
# Hermes 一个进程里跑三类会话：用户自己的主会话、Hermes 定时跑的 cron、主会话拆出去的
# 子智能体。pre_llm_call / on_session_end 都带 `platform`（agent/turn_context.py
# `platform=getattr(agent, "platform", None) or ""`；cron/scheduler.py 传 "cron"，
# tools/delegate_tool.py 传 "subagent"）。Hermes 自己的 MemoryProvider 接口文档
# （agent/memory_provider.py）写明 "skip writes for non-primary contexts"。
# 注：memory_provider 的 agent_context 还有 "flush"，但它不进插件钩子的 platform，这里不列。
# 修复前插件一视同仁：cron 的任务提示词进会话缓冲 → on_session_end 写成底本
# 「上次在做」（get_latest_checkpoint 取全库最新一条，用户自己的那条被盖掉）、送进
# 对话写通道、backfill 给注入的记忆刷 injection_count/last_used_at（保活，干扰遗忘）。
# 现在这几类会话只读：照常注入（底本 + 检索），不缓冲、不写底本、不写对话、不回执。
# 环境变量 / 仓库根 .env 的 LANTAI_HOOK_READONLY_PLATFORMS 可覆盖（逗号分隔；
# 显式写成空值 = 关闭 platform 隔离；后台通知来源仍只读）。
_READONLY_PLATFORMS_DEFAULT = frozenset({"cron", "subagent"})
_READONLY_TURN_ORIGINS = frozenset({"process_notification", "delegation_result"})
_plugin_ctx: object | None = None


def _readonly_platforms(hook_path: str | None = None) -> frozenset[str]:
    """读只读会话类型集合：进程环境变量优先，其次仓库根 .env，都没有用默认值。"""
    raw = os.environ.get("LANTAI_HOOK_READONLY_PLATFORMS")
    if raw is None:
        hp = _SHELL_HOOK if hook_path is None else hook_path
        if hp:
            raw = _dotenv_value(
                Path(hp).resolve().parent.parent / ".env", "LANTAI_HOOK_READONLY_PLATFORMS"
            )
    if raw is None:
        return _READONLY_PLATFORMS_DEFAULT
    return frozenset(p.strip().lower() for p in str(raw).split(",") if p.strip())


_READONLY_PLATFORMS = _readonly_platforms()


def _is_readonly_turn(kwargs: dict) -> bool:
    """非主会话或主会话内的后台通知轮只读，仍保留检索和注入。

    Hermes v0.23.5+ 的通知轮可能仍带 cli / desktop platform；旧版没有
    turn_origin 方法，或返回其他来源时，沿用原有 platform 判断。
    """
    try:
        turn_origin = getattr(_plugin_ctx, "turn_origin", None)
        origin = turn_origin() if callable(turn_origin) else None
    except Exception:
        logger.warning("lantai-hook: 轮次来源接口不可用，沿用 platform 判断")
        origin = None
    if isinstance(origin, str) and origin in _READONLY_TURN_ORIGINS:
        return True
    platform = kwargs.get("platform")
    if not isinstance(platform, str):
        return False
    return platform.strip().lower() in _READONLY_PLATFORMS


# 块来源规则前缀/句式（宁 miss：命中才填，拿不准留空）
_NEXT_PREFIXES = ("接下来", "下一步", "然后", "待办")
_DECISION_MARKERS = ("决定了", "就按", "采用", "改为")
_NOTE_MARKERS = ("别忘了", "记得", "待办", "提醒我")


def _ensure_proc() -> subprocess.Popen | None:
    """确保常驻 shell_hook --serve 子进程存活（带锁防并发双起）。"""
    global _proc, _proc_ready
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return _proc
        if not validate_config():
            logger.warning("lantai-hook: 配置无效，需指定有效的本地 Python 和 shell hook 路径")
            return None
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        env["LANTAI_HOST"] = "hermes"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            _proc = subprocess.Popen(
                [_VENV_PY, _SHELL_HOOK, "--serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                text=False,
            )
            _proc_ready = False
            logger.info("lantai-hook: shell_hook --serve 子进程已启动 (pid=%s)", _proc.pid)
            return _proc
        except OSError as exc:
            logger.warning("lantai-hook: spawn failed: %s", exc)
            _proc = None
            return None


def _kill_wedged_proc(proc: subprocess.Popen) -> None:
    """watchdog 出口：kill 超时未应答的 serve 子进程（对已死进程幂等 no-op）。

    kill 后管道写端关闭 → 阻塞中的 read(1) 以 EOF 返回、阻塞中的 write 以
    BrokenPipeError 返回，调用方走既有降级分支；_ensure_proc 下次见 poll()
    非空即自动重启新子进程（票 73 自愈闭环）。
    """
    try:
        proc.kill()
    except OSError:
        return  # 已退出：send_signal 对 returncode 非空的进程是 no-op，此处兜竞态
    logger.warning("lantai-hook: serve 子进程超时未应答，已 kill (pid=%s)", proc.pid)


# 超墙 kill 后收尸的上限：SIGKILL 下内核先关 fd（read(1) 已 EOF 返回）、后转僵尸，
# 两步之间有窗口；等它真退出再返回，「超时返回 ⇒ 子进程已退出」才是确定的后置条件。
# 正常路径不走这里；D 状态卡死的极端情形最多多等这一秒，不无限挂住宿主。
_REAP_TIMEOUT = 1.0


def _reap_after_kill(proc: subprocess.Popen) -> None:
    """watchdog 已开火时收尸：wait 设好 returncode，_ensure_proc 下次判 poll() 不再赌竞态。"""
    try:
        proc.wait(timeout=_REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        logger.warning(
            "lantai-hook: kill 后 %.1fs 子进程仍未退出 (pid=%s)", _REAP_TIMEOUT, proc.pid
        )
    except OSError:
        pass


def _discard_proc(proc: subprocess.Popen) -> None:
    """解除失效连接并结束旧子进程，避免下一次调用留下孤儿进程。"""
    global _proc, _proc_ready
    with _lock:
        if _proc is proc:
            _proc = None
            _proc_ready = False
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=_REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        logger.warning("lantai-hook: 子进程回收超时 (pid=%s)", proc.pid)
    except OSError:
        pass


def _request_line(proc: subprocess.Popen, line: bytes, timeout: float) -> bytearray:
    """写一行请求 + 读一行响应（调用方须持 _lock），整体受硬超时墙保护。

    逐字节读一行，防 readline 因编码问题截断。墙由后台 watchdog 线程兜底：
    Windows 阻塞管道读无法被中断，超时即 kill 子进程 → read(1) 自然 EOF /
    write 自然 BrokenPipeError → 写读两段都必然终结。timeout<=0 不设墙（仅测试
    逃生用）。正常应答远快于墙，watchdog 到点前即被 cancel，路径零漂移。
    """
    watchdog = None
    fired = threading.Event()

    def _on_wall() -> None:
        # 先立旗再 kill：read(1) 因 kill 而 EOF 返回时，finally 必能看到旗
        fired.set()
        _kill_wedged_proc(proc)

    if timeout is not None and timeout > 0:
        watchdog = threading.Timer(timeout, _on_wall)
        watchdog.daemon = True
        watchdog.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(line)
        proc.stdin.flush()
        buf = bytearray()
        while True:
            ch = proc.stdout.read(1)
            if not ch or ch == b"\n":
                break
            buf += ch
        return buf
    finally:
        if watchdog is not None:
            watchdog.cancel()
            if fired.is_set():
                _reap_after_kill(proc)


def _wait_ready(timeout: float = 15.0) -> bool:
    """冷启动探测：子进程加载 chromadb/jieba 约 10-15s。

    就绪判定：发一个空查询（build_context 对空串秒回 {}），能收到
    合法 JSON 即视为就绪。失败不阻塞——返回 False 由调用方决定重试。
    """
    global _proc_ready
    if _proc_ready:
        return True
    proc = _proc
    if proc is None:
        return False
    deadline = __import__("time").time() + timeout
    try:
        while __import__("time").time() < deadline:
            if proc.poll() is not None:
                return False  # 子进程已退出
            with _lock:
                # 探测墙 = 距 deadline 的剩余时间：旧实现只在两次阻塞读之间检查
                # deadline，子进程活着不吐行时第一次 read(1) 即永久阻塞（票 73）
                buf = _request_line(
                    proc,
                    b'{"query":""}\n',
                    max(deadline - __import__("time").time(), 0.1),
                )
            # Windows 下 print 输出 \r\n，剥离 \r 再解析
            try:
                json.loads(buf.decode("utf-8", errors="replace").strip().rstrip("\r"))
                _proc_ready = True
                logger.info("lantai-hook: 子进程就绪 (pid=%s)", proc.pid)
                return True
            except json.JSONDecodeError:
                _discard_proc(proc)
                return False
        return False
    except (OSError, AssertionError):
        _discard_proc(proc)
        return False


def _call_hook(query: str, session_id: str = "") -> dict | None:
    """向常驻 serve 子进程发一行注入请求，读一行响应（带锁，防并发交错）。

    session_id：注入读路径来源透传（现状整改票 05）——shell_hook 服务端按
    data.get("session_id") 落 RetrievalEvent，主环路的检索事件不再恒 NULL；
    空串照发（服务端归一化为 NULL，宁 miss 不脏写）。返回完整响应 dict
    （context/evidence/event_id）——event_id + evidence 供注入回执（P0 票02）；
    无有效响应返回 None。
    """
    proc = _ensure_proc()
    if proc is None:
        return None
    if not _wait_ready():
        logger.warning("lantai-hook: 子进程未就绪，跳过注入")
        return None
    try:
        with _lock:
            line = (
                json.dumps({"query": query, "session_id": session_id}, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            buf = _request_line(proc, line, _REQUEST_TIMEOUT)
        out = buf.decode("utf-8", errors="replace").strip().rstrip("\r")
        if not out:
            return None
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError("serve response must be a JSON object")
        # 放行条件 = context 或 event_id（v0.68 票 74）：零命中 + 无常驻画像的
        # 轮次，serve 响应是 {"event_id": ...}（无 context）——票 01 起服务端
        # 零命中分支带出 event_id 供否决链用，这里丢了它 veto 帧就构造不出来。
        # 空帧/无元数据帧维持 None（不注入、不挂载）。
        if isinstance(data, dict) and (data.get("context") or data.get("event_id")):
            return data
        return None
    except (json.JSONDecodeError, OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: call failed: %r", exc)
        _discard_proc(proc)
        return None


def _call_dialogue(text: str, session_id: str = "", turn: int | None = None) -> None:
    """向 serve 子进程发对话写入请求（on_session_end flush 用，失败静默）。

    session_id/turn：来源链显式透传（P0 票02），落候选 session_id 与
    provenance.origin_turn；缺失留空/None，不补 0 不猜。
    """
    proc = _ensure_proc()
    if proc is None:
        return
    if not _wait_ready():
        return
    try:
        with _lock:
            line = (
                json.dumps(
                    {"type": "dialogue", "text": text, "session_id": session_id, "turn": turn},
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            _request_line(proc, line, _DIALOGUE_TIMEOUT)
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: dialogue call failed: %r", exc)
        _discard_proc(proc)


def _call_backfill(event_id: str, used_ids: list[str]) -> None:
    """注入回执（P0 票02）：检索上下文注入成功后按 event_id 回填 used_ids（弱标注）。

    现有机制：RetrievalEvent.used_ids + backfill_used_ids（MCP backfill /
    POST /retrieval/backfill 同源）。失败静默——回执缺失只影响弱标注覆盖，不侵入注入。
    """
    proc = _ensure_proc()
    if proc is None or not event_id or not used_ids:
        return
    if not _wait_ready():
        return
    try:
        with _lock:
            line = (
                json.dumps(
                    {"type": "backfill", "event_id": event_id, "used_ids": used_ids},
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            _request_line(proc, line, _REQUEST_TIMEOUT)
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: backfill call failed: %r", exc)
        _discard_proc(proc)


def _call_veto(event_id: str) -> None:
    """检索事件否决帧（ADR-0084，v0.67 票 01）：这一轮被否决 → 服务端作废检索事件。

    服务端 mark_vetoed 抹 query_text/query_norm_hash、清 used_ids、置 vetoed 终态。
    失败静默——否决帧缺失只影响检索日志卫生与弱标注纯度，不侵入宿主主流程。
    """
    proc = _ensure_proc()
    if proc is None or not event_id:
        return
    if not _wait_ready():
        return
    try:
        with _lock:
            line = (
                json.dumps({"type": "retrieval_veto", "event_id": event_id}, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
            _request_line(proc, line, _REQUEST_TIMEOUT)
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: veto call failed: %r", exc)
        _discard_proc(proc)


def _call_use_check(event_id: str, evidence_ids: list[str], response: str, feedback: dict) -> None:
    """Report answer evidence separately from the legacy injection receipt."""
    proc = _ensure_proc()
    if proc is None or not _wait_ready():
        return
    try:
        with _lock:
            line = (
                json.dumps(
                    {
                        "type": "use_check",
                        "event_id": event_id,
                        "evidence_ids": evidence_ids,
                        "response": response,
                        "feedback": feedback,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            _request_line(proc, line, _REQUEST_TIMEOUT)
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: use check failed: %r", exc)
        _discard_proc(proc)


def _call_checkpoint() -> str | None:
    """向 serve 子进程发底本注入请求（会话首轮，失败静默降级）。"""
    proc = _ensure_proc()
    if proc is None:
        return None
    if not _wait_ready():
        return None
    try:
        with _lock:
            line = (json.dumps({"type": "checkpoint"}, ensure_ascii=False) + "\n").encode("utf-8")
            buf = _request_line(proc, line, _REQUEST_TIMEOUT)
        out = buf.decode("utf-8", errors="replace").strip().rstrip("\r")
        if not out:
            return None
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError("serve response must be a JSON object")
        ctx = data.get("context", "")
        return str(ctx) if ctx else None
    except (json.JSONDecodeError, OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: checkpoint call failed: %r", exc)
        _discard_proc(proc)
        return None


def _call_checkpoint_write(session_id: str, blocks: dict) -> None:
    """向 serve 子进程发底本写入请求（on_session_end 落快照，失败静默）。"""
    proc = _ensure_proc()
    if proc is None:
        return
    if not _wait_ready():
        return
    try:
        with _lock:
            line = (
                json.dumps(
                    {"type": "checkpoint_write", "session_id": session_id, "blocks": blocks},
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            _request_line(proc, line, _REQUEST_TIMEOUT)
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: checkpoint write failed: %r", exc)
        _discard_proc(proc)


def _call_session_purge(session_id: str) -> bool:
    """Send an exact-session cleanup request, requiring an explicit acknowledgement."""
    proc = _ensure_proc()
    if proc is None or not _wait_ready():
        return False
    try:
        with _lock:
            line = (json.dumps({"type": "session_purge", "session_id": session_id}) + "\n").encode(
                "utf-8"
            )
            response = _request_line(proc, line, _DIALOGUE_TIMEOUT)
        data = json.loads(response.decode("utf-8"))
        return (
            isinstance(data, dict)
            and data.get("ok") is True
            and data.get("session_id") == session_id
        )
    except (OSError, ValueError, AssertionError) as exc:
        logger.warning("lantai-hook: session purge failed: %r", exc)
        _discard_proc(proc)
        return False


def build_session_blocks(messages: list[str]) -> dict:
    """五段块构建（ADR-0022 纯函数，宁 miss 不脏写：命中才填）。

    - cp_active_intent（在做）= 末条 user 消息
    - cp_next_action（下一步）= 末条以 接下来/下一步/然后/待办 开头
    - cp_key_decisions（决策）= 末条含 决定/就按/采用/改为 声明句式
    - cp_open_notes（待办）= 末条含 别忘了/记得/待办/提醒我
    - cp_current_work（工作区）= 无可靠信号，恒空
    """
    msgs = [m for m in (messages or []) if isinstance(m, str) and m.strip()]
    if not msgs:
        return {}
    last = msgs[-1].strip()
    blocks = {"cp_active_intent": last[:600]}
    if any(last.startswith(p) for p in _NEXT_PREFIXES):
        blocks["cp_next_action"] = last[:600]
    if any(m in last for m in _DECISION_MARKERS):
        blocks["cp_key_decisions"] = last[:600]
    if any(m in last for m in _NOTE_MARKERS):
        blocks["cp_open_notes"] = last[:600]
    return blocks


# ── 会话缓冲（v0.5 对话写通道原料）──────────────────────────────


def _buffer_turn(session_id: str, user_message: str, turn_id: str = "") -> dict | None:
    """累积一轮 user_message 到会话缓冲（有界，防长期会话膨胀），返回该条目。

    turn = 该会话内 1-based 单调轮次计数（P0 票02 来源链，fd03b184 起：
    计数独立于缓冲内容，缓冲淘汰不回退）；同一消息重复投递
    会占用新序号——如实反映「说了两遍」，不做去重猜测。
    turn_id = Hermes 给这一轮的 id（pre_llm_call 与 on_session_end 都带），
    只在宿主提供时记下，用于这一轮被否决时精确剔除（_drop_vetoed_turn）。

    返回条目引用供调用方在检索之后回填 event_id/used_ids（v0.67 票 01 回执
    延后）；无 session 或空消息返回 None——那些轮次没有否决链，调用方按旧行为
    立即回执。条目若在检索期间被缓冲头部淘汰，回填落在孤儿对象上，无害。
    """
    if not session_id:
        return None
    msg = (user_message or "").strip()
    if not msg:
        return None
    with _lock:
        buf = _session_buffers.setdefault(session_id, [])
        next_turn = _session_turns.get(session_id, 0) + 1
        _session_turns[session_id] = next_turn
        entry = {"text": msg, "turn": next_turn}
        if turn_id:
            entry["turn_id"] = str(turn_id)
        buf.append(entry)
        total = sum(len(m["text"]) + len(m.get("assistant_response", "")) for m in buf)
        while len(buf) > _SESSION_BUFFER_MAX_MSGS or total > _SESSION_BUFFER_MAX_CHARS:
            dropped = buf.pop(0)
            total -= len(dropped["text"]) + len(dropped.get("assistant_response", ""))
        return entry


def _drop_vetoed_turn(session_id: str, turn_id: str = "") -> list[dict]:
    """剔除被 pre_llm_call 否决的那一轮缓冲，返回被剔条目列表。

    - 宿主给了 turn_id：只剔除 turn_id 相同的条目；一条都对不上就什么也不删
      （比如这一轮是空消息，本就没进缓冲），绝不误删之前正常的轮次。
    - 宿主没给 turn_id（旧版 Hermes）：剔除末条——否决与 on_session_end 在同一轮内
      先后发生，末条就是这一轮；末条若带着别的 turn_id，说明不是这一轮，不删。

    返回被剔条目（v0.67 票 01）：否决分支要拿条目上的 event_id 逐个发
    retrieval_veto 帧作废检索事件；无剔除返回空列表。
    """
    if not session_id:
        return []
    with _lock:
        buf = _session_buffers.get(session_id)
        if not buf:
            return []
        if turn_id:
            tid = str(turn_id)
            keep = [e for e in buf if e.get("turn_id") != tid]
            if len(keep) != len(buf):
                dropped = [e for e in buf if e.get("turn_id") == tid]
                buf[:] = keep
                return dropped
            if any("turn_id" in e for e in buf):
                return []
        if "turn_id" in buf[-1]:
            return []
        return [buf.pop()]


def _flush_session(session_id: str) -> None:
    """清空并提交某会话的缓冲消息（on_session_end 调用），逐条携带来源。

    回执延后出口（v0.67 票 01）：pre_llm_call 挂在条目上的 event_id/used_ids
    在这里才发——走到 flush 说明这一轮**未被否决**，上下文确实进了本轮 prompt。
    崩溃在 turn 中途 → 回执保持 pending → 服务端 mark_missed_receipts 如实置
    missed：宁 miss 不脏写。
    """
    with _lock:
        entries = _session_buffers.pop(session_id, [])
        _session_turns.pop(session_id, None)
    for entry in entries:
        _call_dialogue(entry["text"], session_id=session_id, turn=entry["turn"])
        event_id = entry.get("event_id")
        used_ids = entry.get("used_ids")
        if event_id and used_ids:
            _call_backfill(str(event_id), list(used_ids))
            response = entry.get("assistant_response")
            if isinstance(response, str) and response.strip():
                _call_use_check(str(event_id), list(used_ids), response, entry.get("feedback", {}))


def _valid_session_id(value) -> bool:
    return (
        isinstance(value, str)
        and value == value.strip()
        and len(value) <= 128
        and not any(
            ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or 0xD800 <= ord(c) <= 0xDFFF for c in value
        )
    )


def _on_pre_llm_call(**kwargs) -> dict | None:
    """pre_llm_call 回调：底本首轮注入 + 检索注入 + 会话缓冲 + 回执延后挂载。"""
    query = kwargs.get("user_message") or ""
    session_id = kwargs.get("session_id", "")
    if session_id is None:
        session_id = ""
    if not _valid_session_id(session_id):
        return None
    if isinstance(query, list):
        query = "\n".join(
            part["text"]
            for part in query
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and part["text"].strip()
        )
    if not isinstance(query, str):
        return None
    q = query.strip()
    readonly = _is_readonly_turn(kwargs)
    # v0.5：无论是否注入，都把用户消息累积为对话写通道原料
    # （这一轮若被别的插件否决，on_session_end 会按 turn_id 把它剔掉）
    # 非主会话（cron / 子智能体）只读：不进缓冲，于是也不进底本和对话写通道。
    entry = (
        None if readonly else _buffer_turn(session_id, q, turn_id=str(kwargs.get("turn_id") or ""))
    )
    # ADR-0022：会话首轮先注入底本（与查询长度/触发词无关，每会话一次）
    ck = None
    if session_id and _mark_checkpoint_injected(session_id):
        ck = _call_checkpoint()
        if not ck:
            with _lock:
                _checkpoint_injected.discard(session_id)
        else:
            with _lock:
                _checkpoint_claims[session_id] = str(kwargs.get("turn_id") or "")
    if len(q) < _MIN_QUERY_CHARS:
        return {"context": ck} if ck else None
    # 原「≤15 字且无触发词就跳过」已移除（续审 2026-10-31 P0-3）：它在插件侧先于
    # gate.prefilter.relevance_check 拦截，导致 v0.64 对短问句的放行（票 07）和常驻
    # 画像对 Hermes 全部失效——「我对什么过敏？」「龙井茶冲泡水温是多少」都拿不到画像。
    # 是否检索由 shell_hook 内的 relevance_check 判；被闸门拒绝时它只回常驻画像，不跑检索。
    data = _call_hook(q, session_id=session_id)
    if not data:
        return {"context": ck} if ck else None
    ctx = str(data.get("context") or "")
    if ck:
        # 票 74：零命中帧可能无 context——ck 在场时不能拼出 "\\n\\n" 开头的空段
        ctx = ck + "\n\n" + ctx if ctx else ck
    # 注入回执（P0 票02）延后（v0.67 票 01）：此刻 Hermes 尚未裁决是否否决这一轮，
    # 先发回执会给从未发给模型的轮次刷出假 injection_count。把 event_id/used_ids
    # 挂到缓冲条目上，_on_session_end 知道本轮未被否决才经 _flush_session 发；
    # 被否决则改发 retrieval_veto 作废检索事件（含 DLP 拦下的原话痕迹）。
    # 无缓冲条目（无 session）的轮次保持旧行为立即回执：那些轮次的否决链
    # 本来就不可达（_on_session_end 无 session 早退）。
    event_id = data.get("event_id")
    used_ids = [
        e.get("id") for e in (data.get("evidence") or []) if isinstance(e, dict) and e.get("id")
    ]
    if event_id:
        # 挂载只看 event_id（v0.68 票 01）：零命中/空 evidence 轮的检索事件已落库
        # （query_text 带 DLP 原话），被否决时 _on_session_end 靠条目上的 event_id
        # 构造 retrieval_veto 帧——挂载若与 used_ids 耦合，否决链够不着 mark_vetoed。
        # 回执仍看 used_ids（flush 的 `event_id and used_ids` 条件不动）：回执语义
        # 是「用了哪些」，零 used_ids 无可回执。
        if entry is not None:
            # dict 单键赋值原子（GIL）；消费方在同一 Hermes 线程的 on_session_end。
            entry["event_id"] = str(event_id)
            if used_ids:
                entry["used_ids"] = list(used_ids)
        elif used_ids and not readonly:
            # 非主会话不回执：回执会刷 injection_count / last_used_at（保活），
            # cron 每天跑几次就把同一批记忆续命几次。事件留 pending，
            # 300s 后由服务端 mark_missed_receipts 如实置 missed 并抹原话。
            _call_backfill(str(event_id), used_ids)
    # 票 74：零命中帧无 context（且无底本）时不产出空注入——空 context 会在
    # 宿主侧留下无意义的空上下文条目；event_id 已挂载，否决链不受影响。
    return {"context": ctx} if ctx else None


def _mark_checkpoint_injected(session_id: str) -> bool:
    """登记已注入底本的会话（有界：超容量清空重建，只影响首轮标记）。"""
    with _lock:
        if session_id in _checkpoint_injected:
            return False
        if len(_checkpoint_injected) >= _CHECKPOINT_INJECTED_MAX:
            _checkpoint_injected.clear()
            _checkpoint_claims.clear()
        _checkpoint_injected.add(session_id)
        return True


def _on_post_llm_call(**kwargs) -> None:
    """Only attach an answer to its exact buffered turn; writes wait for veto filtering."""
    sid = kwargs.get("session_id")
    tid = kwargs.get("turn_id")
    response = kwargs.get("assistant_response")
    if (
        _is_readonly_turn(kwargs)
        or not _valid_session_id(sid)
        or not sid
        or not tid
        or not isinstance(response, str)
        or not response.strip()
    ):
        return
    with _lock:
        buf = _session_buffers.get(sid, [])
        for entry in reversed(buf):
            if entry.get("turn_id") == str(tid):
                occupied = sum(
                    len(e["text"]) + (len(e.get("assistant_response", "")) if e is not entry else 0)
                    for e in buf
                )
                # Never evict the event ID needed by the veto cleanup chain for an answer.
                budget = max(0, min(_RESPONSE_MAX_CHARS, _SESSION_BUFFER_MAX_CHARS - occupied))
                entry["assistant_response"] = response[:budget]
                feedback = kwargs.get("feedback")
                if isinstance(feedback, dict):
                    entry["feedback"] = {
                        mid: {
                            key: value
                            for key, value in flags.items()
                            if key in {"helped", "user_accepted"} and type(value) is bool
                        }
                        for mid, flags in feedback.items()
                        if mid in entry.get("used_ids", []) and isinstance(flags, dict)
                    }
                break


def _on_session_end(**kwargs) -> None:
    """on_session_end 回调：落底本五段块 + flush 会话缓冲 → 对话写通道。"""
    session_id = kwargs.get("session_id") or ""
    if not _valid_session_id(session_id) or not session_id:
        return
    with _lock:
        turn_id = str(kwargs.get("turn_id") or "")
        if _checkpoint_claims.get(session_id) == turn_id:
            _checkpoint_claims.pop(session_id, None)
            if kwargs.get("turn_exit_reason") == _PRE_LLM_BLOCK_EXIT_REASON:
                _checkpoint_injected.discard(session_id)
    if _is_readonly_turn(kwargs):
        # 非主会话只读：不写底本五段块、不 flush 对话写通道（pre_llm_call 也没缓冲）。
        return
    if kwargs.get("turn_exit_reason") == _PRE_LLM_BLOCK_EXIT_REASON:
        # 被否决的一轮：不进对话写通道，也不进底本五段块（之前正常的轮次照常落）。
        # 被剔条目若挂了检索事件（v0.67 票 01），逐个发 veto 作废——该轮从未发给
        # 模型，回执不发（假注入计数从根上不产生），检索日志原话由服务端抹除。
        for dropped in _drop_vetoed_turn(session_id, str(kwargs.get("turn_id") or "")):
            if dropped.get("event_id"):
                _call_veto(str(dropped["event_id"]))
    with _lock:
        entries = list(_session_buffers.get(session_id, []))
    blocks = build_session_blocks([e["text"] for e in entries])
    if blocks:
        _call_checkpoint_write(session_id, blocks)
    _flush_session(session_id)


def _on_session_delete(session_id="", reason="", profile=None, **kwargs) -> None:
    """Delete transient sources, without ever flushing deleted buffered messages."""
    if not isinstance(reason, str) or reason not in {
        "delete",
        "prune",
        "ghost_prune",
        "profile_repair",
    }:
        return
    deleted_ids = kwargs.get("deleted_ids")
    ids = [session_id, *(deleted_ids if isinstance(deleted_ids, (list, tuple)) else [])]
    seen = set()
    pending_requests = []
    for sid in ids:
        if not _valid_session_id(sid) or not sid or sid in seen:
            continue
        seen.add(sid)
        with _lock:
            _session_buffers.pop(sid, None)
            _session_turns.pop(sid, None)
            _checkpoint_injected.discard(sid)
            _checkpoint_claims.pop(sid, None)
        pending_requests.append((sid, _queue_session_purge(sid)))
    # Persist the complete batch before the first potentially blocking request.
    for sid, pending in pending_requests:
        if _call_session_purge(sid) and pending is not None:
            with contextlib.suppress(OSError):
                pending.unlink(missing_ok=True)


def _queue_session_purge(session_id: str) -> Path | None:
    """Persist only the ID before attempting transport (CLI callbacks may exit early)."""
    try:
        repo = Path(_SHELL_HOOK).resolve().parent.parent
        home = None
        for name in ("LANTAI_HOME", "REMEMBRANCE_HOME"):
            value = os.environ.get(name)
            if value is None:
                value = _dotenv_value(repo / ".env", name)
            if value:
                home = Path(value)
                break
        if home is None:
            user_data = (
                Path.home() / "AppData/Local/remembrance-data"
                if sys.platform == "win32"
                else Path.home() / ".remembrance-data"
            )
            home = user_data if (user_data / "remembrance.db").is_file() else repo
        queue = home / "pending-session-purges"
        queue.mkdir(parents=True, exist_ok=True)
        path = queue / (uuid.uuid4().hex + ".json")
        temporary = path.with_suffix(".tmp")
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump({"session_id": session_id}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        return path
    except (OSError, ValueError):
        logger.warning("lantai-hook: unable to persist session cleanup request", exc_info=True)
        return None


def _on_post_compaction(session_id="", old_session_id="", **kwargs) -> None:
    """Re-arm only the compacted session; fetch fresh checkpoint on its next turn."""
    if not _valid_session_id(session_id) or not session_id:
        return
    with _lock:
        _checkpoint_injected.discard(session_id)
        _checkpoint_claims.pop(session_id, None)


def _warmup() -> None:
    """后台预热：Hermes 启动时即拉起 serve 子进程并等待就绪。

    在独立线程里完整跑完就绪探测（chromadb/jieba 冷启动约 10-15s），
    确保用户首次对话时子进程已热。绝不阻塞 Hermes 插件加载。
    """
    try:
        _ensure_proc()
        _wait_ready(timeout=40)
    except Exception:
        logger.debug("lantai-hook: warmup failed (non-fatal)", exc_info=True)


def register(ctx) -> None:
    global _plugin_ctx

    if not validate_config():
        logger.warning(
            "lantai-hook: 配置无效，插件未注册；请检查 LANTAI_PYTHON / LANTAI_SHELL_HOOK"
        )
        return
    _plugin_ctx = ctx
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("post_llm_call", _on_post_llm_call)
    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_hook("on_session_delete", _on_session_delete)
    ctx.register_hook("post_compaction", _on_post_compaction)
    threading.Thread(target=_warmup, daemon=True, name="lantai-hook-warmup").start()
    logger.info("lantai-hook: 注入、回答采用观察、对话写入及会话生命周期已注册（预热中）")
