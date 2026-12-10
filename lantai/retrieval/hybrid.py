import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import select

from lantai.core.acl import read_lanes, validate_optional_namespace, vector_owner_filter
from lantai.core.logger import logger
from lantai.core.settings import settings
from lantai.core.time import utcnow
from lantai.llm.client import embed
from lantai.models.tables import MemoryEdge, MemoryItem
from lantai.retrieval.errsig import extract_error_signatures, signature_bonus
from lantai.retrieval.intent import build_query_plan, classify_intent
from lantai.retrieval.reranker import rerank
from lantai.storage import db
from lantai.storage.fts import search_fts, search_fts_bm25
from lantai.storage.vector_store import get_vector_store

_EMBEDDING_UNSET = object()


@dataclass(frozen=True)
class RetrievalParams:
    """不可变检索参数快照（F3 修复：并发安全，杜绝修改全局 settings 单例）。"""

    w_vector: float = field(default_factory=lambda: float(settings.RETRIEVAL_W_VECTOR))
    w_bm25: float = field(default_factory=lambda: float(settings.RETRIEVAL_W_BM25))
    w_fts: float = field(default_factory=lambda: float(settings.RETRIEVAL_W_FTS))
    w_decay: float = field(default_factory=lambda: float(settings.RETRIEVAL_W_DECAY))
    lane_boost: dict = field(default_factory=lambda: dict(settings.LANE_RETRIEVAL_BOOST))
    reranker_multiplier: int = field(
        default_factory=lambda: int(settings.RERANKER_CANDIDATE_MULTIPLIER)
    )
    reranker_enabled: bool = field(default_factory=lambda: bool(settings.RERANKER_ENABLED))
    verbatim_in_recall: bool = field(default_factory=lambda: bool(settings.VERBATIM_IN_RECALL))
    fts_recall_top_k: int = field(default_factory=lambda: int(settings.FTS_RECALL_TOP_K))
    supersedes_enabled: bool = field(
        default_factory=lambda: bool(settings.SUPERSEDES_ORDERING_ENABLED)
    )
    supersedes_demote_epsilon: float = field(
        default_factory=lambda: float(settings.SUPERSEDES_DEMOTE_EPSILON)
    )
    echo_suppress_enabled: bool = field(
        default_factory=lambda: bool(settings.ECHO_SUPPRESS_ENABLED)
    )
    echo_suppress_window: float = field(
        default_factory=lambda: settings.ECHO_SUPPRESS_WINDOW_SECONDS
    )
    mmr_enabled: bool = field(default_factory=lambda: bool(settings.MMR_ENABLED))
    mmr_lambda: float = field(default_factory=lambda: settings.MMR_LAMBDA)
    errsig_bonus: float = field(default_factory=lambda: settings.ERRSIG_BONUS)
    episode_credit_enabled: bool = field(
        default_factory=lambda: bool(settings.EPISODE_CREDIT_ENABLED)
    )
    episode_credit_weight: float = field(default_factory=lambda: settings.EPISODE_CREDIT_WEIGHT)
    temporal_asof_strict: bool = field(default_factory=lambda: bool(settings.TEMPORAL_ASOF_STRICT))
    temporal_fuzzy_penalty: float = field(
        default_factory=lambda: float(settings.TEMPORAL_FUZZY_PENALTY)
    )
    hierarchical_layer: str = field(
        default_factory=lambda: str(getattr(settings, "HIERARCHICAL_LAYER_DEFAULT", "auto"))
    )
    hierarchical_boost: float = field(
        default_factory=lambda: float(getattr(settings, "HIERARCHICAL_LAYER_BOOST", 1.25))
    )
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        # fail-closed 校验的唯一入口：默认构造与 from_overrides 覆盖构造
        # 都经过这里，显式覆盖值无法绕过（整改票 02）。
        object.__setattr__(self, "mmr_lambda", _fail_closed(self.mmr_lambda, 0.7))
        object.__setattr__(self, "errsig_bonus", _fail_closed(self.errsig_bonus, 0.10))
        object.__setattr__(
            self,
            "episode_credit_weight",
            _fail_closed(self.episode_credit_weight, 0.1),
        )
        object.__setattr__(
            self,
            "echo_suppress_window",
            _fail_closed_positive(self.echo_suppress_window, 900.0),
        )
        # 更漏（票 09）：fuzzy 乘子 fail-closed 0~1（非正/越界回默认）
        penalty = float(self.temporal_fuzzy_penalty)
        if not (0.0 <= penalty <= 1.0):
            penalty = 0.8
        object.__setattr__(self, "temporal_fuzzy_penalty", penalty)

    @classmethod
    def from_overrides(cls, overrides: dict | None = None) -> "RetrievalParams":
        """从覆盖字典构造不可变快照，支持 settings 大写名及 dataclass 小写名。"""
        if not overrides:
            return cls()
        mapping = {
            "RETRIEVAL_W_VECTOR": "w_vector",
            "RETRIEVAL_W_BM25": "w_bm25",
            "RETRIEVAL_W_FTS": "w_fts",
            "RETRIEVAL_W_DECAY": "w_decay",
            "LANE_RETRIEVAL_BOOST": "lane_boost",
            "RERANKER_CANDIDATE_MULTIPLIER": "reranker_multiplier",
            "RERANKER_ENABLED": "reranker_enabled",
            "VERBATIM_IN_RECALL": "verbatim_in_recall",
            "FTS_RECALL_TOP_K": "fts_recall_top_k",
            "SUPERSEDES_ORDERING_ENABLED": "supersedes_enabled",
            "SUPERSEDES_DEMOTE_EPSILON": "supersedes_demote_epsilon",
            "ECHO_SUPPRESS_ENABLED": "echo_suppress_enabled",
            "ECHO_SUPPRESS_WINDOW_SECONDS": "echo_suppress_window",
            "MMR_ENABLED": "mmr_enabled",
            "MMR_LAMBDA": "mmr_lambda",
            "ERRSIG_BONUS": "errsig_bonus",
            "TEMPORAL_ASOF_STRICT": "temporal_asof_strict",
            "TEMPORAL_FUZZY_PENALTY": "temporal_fuzzy_penalty",
            "EPISODE_CREDIT_ENABLED": "episode_credit_enabled",
            "EPISODE_CREDIT_WEIGHT": "episode_credit_weight",
            "HIERARCHICAL_LAYER_DEFAULT": "hierarchical_layer",
            "HIERARCHICAL_LAYER_BOOST": "hierarchical_boost",
        }
        known = {}
        extra = {}
        for k, v in overrides.items():
            attr = mapping.get(k, k)
            if attr in cls.__dataclass_fields__ and attr != "extra":
                known[attr] = v
            else:
                extra[k] = v
        return cls(**known, extra=extra)

    def get(self, key: str, default: Any = None) -> Any:
        mapping = {
            "RETRIEVAL_W_VECTOR": "w_vector",
            "RETRIEVAL_W_BM25": "w_bm25",
            "RETRIEVAL_W_FTS": "w_fts",
            "RETRIEVAL_W_DECAY": "w_decay",
            "LANE_RETRIEVAL_BOOST": "lane_boost",
            "RERANKER_CANDIDATE_MULTIPLIER": "reranker_multiplier",
            "RERANKER_ENABLED": "reranker_enabled",
            "VERBATIM_IN_RECALL": "verbatim_in_recall",
            "FTS_RECALL_TOP_K": "fts_recall_top_k",
            "SUPERSEDES_ORDERING_ENABLED": "supersedes_enabled",
            "SUPERSEDES_DEMOTE_EPSILON": "supersedes_demote_epsilon",
            "ECHO_SUPPRESS_ENABLED": "echo_suppress_enabled",
            "ECHO_SUPPRESS_WINDOW_SECONDS": "echo_suppress_window",
            "MMR_ENABLED": "mmr_enabled",
            "MMR_LAMBDA": "mmr_lambda",
            "ERRSIG_BONUS": "errsig_bonus",
            "TEMPORAL_ASOF_STRICT": "temporal_asof_strict",
            "TEMPORAL_FUZZY_PENALTY": "temporal_fuzzy_penalty",
            "EPISODE_CREDIT_ENABLED": "episode_credit_enabled",
            "EPISODE_CREDIT_WEIGHT": "episode_credit_weight",
            "HIERARCHICAL_LAYER_DEFAULT": "hierarchical_layer",
            "HIERARCHICAL_LAYER_BOOST": "hierarchical_boost",
        }
        attr = mapping.get(key, key)
        if hasattr(self, attr):
            return getattr(self, attr)
        return self.extra.get(key, getattr(settings, key, default))


def _fail_closed(value: float, default: float) -> float:
    """0~1 边界校验，非法值 fail-closed 回默认（上游 MMR/errsig 同纪律）。"""
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if 0.0 <= val <= 1.0 else default


def _fail_closed_positive(value: float, default: float) -> float:
    """正数校验，非法值（非正/NaN/Inf/不可转换）fail-closed 回默认。"""
    import math

    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) and val > 0 else default


def _token_set(text: str) -> set:
    """jieba 分词 token 集（MMR 冗余度量用；jieba 缺失退字符 bigram）。"""
    if not text:
        return set()
    try:
        import jieba

        return {t.strip() for t in jieba.cut_for_search(text) if t.strip()}
    except Exception:
        t = "".join(ch for ch in text.lower() if ch.isalnum())
        return {t[i : i + 2] for i in range(max(0, len(t) - 1))} if t else set()


def _redundancy(content: str, chosen_contents: list) -> float:
    """候选与已选集合的冗余度 = 与已选各条的最大 token 重叠（Jaccard）。

    纯本地计算零 LLM：统一用到处都在的 token 重叠弱信号，
    而不是一半候选上缺失的向量距离强信号（上游 M4 同款取舍）。"""
    if not chosen_contents or not content:
        return 0.0
    tokens = _token_set(content)
    if not tokens:
        return 0.0
    worst = 0.0
    for other in chosen_contents:
        ot = _token_set(other)
        if not ot:
            continue
        union = tokens | ot
        sim = len(tokens & ot) / len(union) if union else 0.0
        if sim > worst:
            worst = sim
    return worst


def mmr_select(scored: list, limit: int, *, lam: float = 0.7) -> list:
    """MMR 多样性选择（v022 吸收票据 02）：mmr = λ·relevance − (1−λ)·redundancy。

    λ 语义照抄上游 Memmy 融改（0.7 默认），实现独立。候选不足或 limit
    非正时逐条退回按分截断，与改前一字不差（零回归铁律）。
    被 supersedes 边置顶的新值条目（_supersedes_pinned）豁免冗余惩罚。

    **分词缓存（2026-11-24 优化）**：冗余度是「候选 × 已选」的成对 Jaccard，
    原实现对**每一对**都重跑一次 `_token_set`（jieba 分词），选择过程因此是
    O(n²·k) 次分词——实测 80 候选选 20 条要 3.8~5.2s。正文在整个选择期间
    不变，故按正文缓存 token 集：同一正文只分词一次，选择结果逐位不变
    （`tests/test_opt_refactor_smoke.py` 锁等价性与耗时上限）。
    """
    if limit <= 0:
        return []
    if len(scored) <= limit:
        return scored[:limit]
    lam = min(max(float(lam), 0.0), 1.0)
    pool = list(scored)
    chosen: list = []
    chosen_tokens: list = []
    token_cache: dict[str, set] = {}

    def _tokens(text: str) -> set:
        cached = token_cache.get(text)
        if cached is None:
            cached = _token_set(text)
            token_cache[text] = cached
        return cached

    while pool and len(chosen) < limit:
        best_idx = None
        best_val = None
        for i, (rel, m) in enumerate(pool):
            if getattr(m, "_supersedes_pinned", False):
                red = 0.0
            else:
                red = 0.0
                tokens = _tokens(m.content)
                if tokens:
                    worst = 0.0
                    for ot in chosen_tokens:
                        if not ot:
                            continue
                        union = tokens | ot
                        sim = len(tokens & ot) / len(union) if union else 0.0
                        if sim > worst:
                            worst = sim
                    red = worst
            val = lam * rel - (1.0 - lam) * red
            if best_val is None or val > best_val:
                best_idx = i
                best_val = val
        rel, m = pool.pop(best_idx)
        chosen.append((rel, m))
        chosen_tokens.append(_tokens(m.content))
    return chosen


def _apply_supersedes_order(
    scored: list,
    breakdowns: dict | None = None,
    params: RetrievalParams | None = None,
    session: Any = None,
) -> list:
    """supersedes 边感知重排序。新值顶替旧值，将旧值压入新值之下。

    宁 miss 不脏写的实践：旧值在校正、证实前保留，
    新值若在候选集时，新值的确信度应比旧值好，旧值被取代。
    边不存在、异常/缺边均默认视为原样。
    """
    p = params or RetrievalParams()
    if not p.supersedes_enabled or not scored:
        return scored
    ids = [m.id for _, m in scored]
    superseded_by: dict[str, list[str]] = {}
    try:

        def _get_s(cb):
            if session is not None:
                return cb(session)
            with db.get_session() as s:
                return cb(s)

        def _edge_cb(s):
            return s.exec(
                select(MemoryEdge).where(
                    MemoryEdge.relation.in_(["supersedes", "contradicts"]),
                    MemoryEdge.source_memory_id.in_(ids),
                    MemoryEdge.target_memory_id.in_(ids),
                )
            ).all()

        edges = _get_s(_edge_cb)
    except Exception as e:
        # 边查询失败不得静默（票 .scratch/supersedes-silent-failure/01）：
        # 静默时 `return scored` 把未降权的原序交出去，而这不是普通 miss——
        # 旧值 0.90 / 新更正 0.88 的场景下用户看到的是**已撤回的事实**。
        # 降权 epsilon=1e-6 恰为这种毫厘之差而设，静默 except 抹掉的正是
        # 整个机制唯一的作用场景。且无别的兜底：旧值按设计仍 active。
        logger.warning(f"supersedes edge lookup failed, ordering left undemoted: {e}")
        # 检索透明（ADR-0008 溯源精神）：explain 里标注本次未做纠偏，
        # 让 /search 的 trace 看得见，而不只是日志里一行。
        if breakdowns is not None:
            for _, m in scored:
                if m.id in breakdowns:
                    breakdowns[m.id]["supersedes_unavailable"] = True
        return scored
    from lantai.memory.policies import resolve_conflict

    id_to_item = {m.id: m for _, m in scored}
    for e in edges:
        if e.relation == "supersedes":
            superseded_by.setdefault(e.target_memory_id, []).append(e.source_memory_id)
        elif e.relation == "contradicts":
            item_a = id_to_item.get(e.source_memory_id)
            item_b = id_to_item.get(e.target_memory_id)
            if item_a and item_b:
                winner = resolve_conflict(item_a, item_b)
                if winner.id == item_a.id:
                    superseded_by.setdefault(item_b.id, []).append(item_a.id)
                else:
                    superseded_by.setdefault(item_a.id, []).append(item_b.id)

    if not superseded_by:
        return scored
    id_to_score = {m.id: sc for sc, m in scored}
    out = []
    for sc, m in scored:
        superseder_ids = [n for n in superseded_by.get(m.id, []) if n in id_to_score]
        if superseder_ids:
            sc = min(sc, max(id_to_score[n] for n in superseder_ids) - p.supersedes_demote_epsilon)
            # 检索透明：explain 里标注被哪条新值降权（可审计，ADR-0008 溯源精神）
            if breakdowns is not None and m.id in breakdowns:
                breakdowns[m.id]["superseded_by"] = superseder_ids
                breakdowns[m.id]["demoted"] = True
            # 置顶条目登记（票据 02 MMR 豁免）：被取代旧值压到新值之下时，
            # 新值（superseder）豁免 MMR 冗余惩罚——「不因近义被淘汰」，
            # 不是「压过所有人」（冗余惩罚豁免，排序照常竞争）
            for n in superseder_ids:
                pinned_item = id_to_item.get(n)
                if pinned_item is not None:
                    pinned_item._supersedes_pinned = True
        out.append((sc, m))
    out.sort(key=lambda x: -x[0])
    return out


def _is_system_viewer(principal) -> bool:
    """显式系统身份判定（`acl.is_system_viewer` 的本地转发）。

    单独包一层而不直接 import `is_system_viewer`：`acl.py` 顶部
    `from fastapi import ...`，而本模块在部分只装检索依赖的环境里被
    导入（`lantai/retrieval/` 被 `eval/offline.py` 独立引用）。
    """
    return (getattr(principal, "user_id", None) or "") == "__system__"


def _converge_principal(principal):
    """把 `principal=None` 收敛成显式的 default 属主（票 `.scratch/mcp-identity-gaps/11`）。

    None 在**两个入口面语义相反**：MCP 侧是"宿主没透传身份"，
    worker 侧却被当成"内部调用，不过滤"——同一个 None 两种解释，
    于是无身份的 MCP 调用继承了 worker 的全表权限（票 04/05/06
    连续三票同一根因，见 `acl.py` 里 `SYSTEM_VIEWER` 的注释）。

    **admin 与显式系统身份原样返回**（`is_admin` 靠 `role`，本函数
    不碰 `role`；`SYSTEM_VIEWER` 的全表口径不搬家）。

    这是本仓第四次写同一段收敛逻辑（`acl.viewer_of` /
    `memory_service.get_core_memory` / `work_item_service._viewer_of`
    / `crystal_service._crystal_scope`），但**只有这里需要把 None 换成
    一个 Principal 对象**而不是只取 user_id 字符串——因为下游三条通道
    读的是整个 principal 的 `tenant_id` / `user_id` / `session_id`。
    故不并进 `acl.viewer_of`（那是"取字符串"的单一真源），在这里包一层。
    """
    if principal is None:
        from lantai.core.acl import Principal

        return Principal(role="user", user_id="default")
    return principal


def _result_visibility(
    memory: dict, *, as_of=None, time_from=None, time_to=None, as_of_recorded=None
):
    """Describe lifecycle/time visibility without changing the original evidence."""
    from lantai.retrieval.temporal import _ensure_utc, asof_matches, window_matches

    temporal = SimpleNamespace(
        **{
            name: _ensure_utc(memory[name]) if memory.get(name) else None
            for name in ("valid_from", "valid_to", "event_time")
        },
        event_time_precision=memory.get("event_time_precision") or "",
    )
    current_time = utcnow()
    view = "current"
    if as_of is not None:
        view = "as_of"
        _, matched_by = asof_matches(temporal, as_of)
    elif time_from is not None and time_to is not None:
        view = "window"
        _, matched_by = window_matches(temporal, time_from, time_to)
    elif as_of_recorded is not None:
        view = "recorded"
        matched_by = ""
    else:
        _, matched_by = asof_matches(temporal, current_time)

    lifecycle = str(memory.get("lifecycle_status") or "active").lower()
    reasons = []
    if lifecycle in ("superseded", "retired"):
        reasons.append(lifecycle)
    if temporal.valid_from and temporal.valid_from > current_time:
        reasons.append("not_yet_valid")
    if temporal.valid_to and temporal.valid_to <= current_time:
        reasons.append("expired")
    if matched_by == "missed_soft" and view in ("as_of", "window"):
        reasons.append("outside_requested_time")
    return {
        "view": view,
        "version": memory.get("version"),
        "lifecycle_status": lifecycle,
        "is_current": not reasons,
        "non_current_reasons": reasons,
        "matched_by": matched_by,
        "temporal_unknown": not any((temporal.valid_from, temporal.valid_to, temporal.event_time)),
    }


def _authorized_read_lanes(principal) -> list[str] | None:
    """Intersect deployment bindings with any explicit principal lane restriction."""
    bound_lanes = None if _is_system_viewer(principal) else read_lanes(principal)
    explicit_lanes = getattr(principal, "allowed_lanes", None)
    if bound_lanes is None:
        return None if explicit_lanes is None else list(explicit_lanes)
    if explicit_lanes is None:
        return list(bound_lanes)
    return [lane for lane in bound_lanes if lane in explicit_lanes]


def hybrid_search(
    query: str,
    top_k: int = 5,
    memory_types: list[str] | None = None,
    lanes: list[str] | None = None,
    use_rerank: bool = True,
    trace: bool = False,
    explain: bool = False,
    param_overrides: dict | None = None,
    domain: str | None = None,
    session: Any = None,
    params: RetrievalParams | None = None,
    principal=None,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    layer: str | None = None,
    shared_scope: str | None = None,
    enable_shiyi: bool = False,
    budget_s: float | None = None,
    namespace: str | None = None,
) -> list[dict] | tuple[list[dict], list[dict]]:
    """混合检索：向量 + BM25 + 衰减（支持辨域 ADR-0034 domain 过滤与拾遗零召回自适应补救 ADR-0076）。

    trace=True 时返回 (results, trace_steps)。
    explain=True 时每条结果附带分项 {vector, bm25, fts, decay, lane_boost,
    final, decay_class, decay_multiplier}（reranker 开启时也保留原始分项）。
    budget_s（秒）：预算传导（D-04，票 `.scratch/v0.65-next-window-2026-11/01`）
    ——hook 侧传剩余预算：embed 超预算快速失败走 BM25/FTS 兜底、rerank 按
    剩余预算限等；None 保持原行为。

    param_overrides: 临时覆盖 settings 检索参数（如 {"RETRIEVAL_W_VECTOR": 0.7}）。
    通过局部快照 RetrievalParams 注入，不再修改全局 settings 单例（并发安全，F3）。

    principal（票 `.scratch/mcp-identity-gaps/11`）：**在入口收敛一次**，
    下游三条召回通道因此全部自动生效，不必逐处改：

    - `principal=None`（MCP 宿主没透传身份 / 内部调用）→ 收敛成
      `Principal(user_id="default")`，即**只看到 default 属主 + NULL 老行**。
      此前 None 一路放行：向量通道 `vector_owner_filter` 对 None 明确
      `return None`（不过滤）、FTS 与 LIKE 的 `if principal:` 一个条件都不加、
      最终合并步 `_query_items` 压根没有归属条件——三条通道一层都没滤，
      无身份调用照样全库召回别人的私有记忆。
    - `is_admin` / `SYSTEM_VIEWER` 原样通过，全表口径不搬家（worker/
      scheduler 全量批处理显式传 `acl.SYSTEM_VIEWER`，同 06 号票）。

    **为什么收敛到 `"default"` 而不是一律拒**：真实库 636/657 行
    memoryitem 是 NULL 属主（96.8%，归属列是后来才加的），判不可见
    等于单人部署下检索整体空转。同 07/09/10 三票口径。

    **为什么不动 `vector_owner_filter` 的 None 分支**：它 docstring 明写
    "admin / principal=None → None（不过滤，worker/CLI 不能空转）"，
    那是 15 号票**刻意**写的通用契约。判据同 10 号票：
    **不动承重墙，在调用方收敛**——worker 直调它仍全表，本路径被收窄。
    """
    namespace = validate_optional_namespace(namespace)
    principal = _converge_principal(principal)
    # Empty caller lists mean "no requested filter" (including SearchReq's
    # default); an empty effective principal scope below still means no access.
    lanes = lanes or None
    principal_lanes = _authorized_read_lanes(principal)
    if principal_lanes is not None:
        lanes = (
            list(principal_lanes)
            if lanes is None
            else [lane for lane in lanes if lane in principal_lanes]
        )
    if lanes == []:
        return ([], []) if trace else []
    effective_params = params or RetrievalParams.from_overrides(param_overrides)
    if layer is not None:
        effective_params = RetrievalParams.from_overrides(
            {**effective_params.__dict__, "hierarchical_layer": layer}
        )
    search_impl = _lightmem_search_impl if settings.LIGHTMEM_SEARCH_ENABLED else _hybrid_search_impl
    output = search_impl(
        query,
        top_k,
        memory_types,
        lanes,
        use_rerank,
        trace,
        explain,
        domain=domain,
        session=session,
        params=effective_params,
        principal=principal,
        as_of=as_of,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        shared_scope=shared_scope,
        enable_shiyi=enable_shiyi,
        budget_s=budget_s,
        namespace=namespace,
    )
    results = output[0] if isinstance(output, tuple) else output
    successor_ids = {
        memory["superseded_by"]
        for item in results
        if isinstance(memory := item.get("memory"), dict) and memory.get("superseded_by")
    }
    if successor_ids:
        visible_successors = {
            memory.id
            for memory in _load_scoped_items(
                successor_ids,
                memory_types=memory_types,
                lanes=lanes,
                domain=domain,
                shared_scope=shared_scope,
                as_of=as_of,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                params=effective_params,
                principal=principal,
                session=session,
                namespace=namespace,
            )
        }
        hidden_successors = successor_ids - visible_successors
        current_view = all(value is None for value in (as_of, time_from, time_to, as_of_recorded))
        for index, item in enumerate(results):
            memory = item.get("memory")
            if isinstance(memory, dict) and memory.get("superseded_by") in hidden_successors:
                if current_view:
                    from lantai.retrieval.supersede import _apply_supersede_guard

                    # Preserve the history marker before hiding its correction link.
                    item = _apply_supersede_guard([item], query)[0]
                results[index] = {**item, "memory": {**item["memory"], "superseded_by": None}}
    for result in results:
        result["visibility"] = _result_visibility(
            result.get("memory") or {},
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
        )
    return output


def _filter_remedy_federation(results: list[dict], principal, session=None) -> list[dict]:
    """补救结果缺少归属元数据，按 SQLite 真源核验联邦与 Agent 私有边界。"""
    if not results:
        return results
    memory_ids = {(result.get("memory") or {}).get("id") for result in results}
    memory_ids.discard(None)
    if not memory_ids:
        return []

    def _visible_items(s):
        stmt = select(MemoryItem).where(
            MemoryItem.id.in_(memory_ids),
            MemoryItem.status == "active",
            MemoryItem.lifecycle_status.not_in(["superseded", "retired"]),
            or_(MemoryItem.valid_from.is_(None), MemoryItem.valid_from <= utcnow()),
            or_(MemoryItem.valid_to.is_(None), MemoryItem.valid_to > utcnow()),
        )
        if bool(getattr(principal, "is_admin", False)) or _is_system_viewer(principal):
            return s.exec(stmt).all()
        viewer = getattr(principal, "user_id", None) or "default"
        stmt = stmt.where(or_(MemoryItem.user_id == viewer, MemoryItem.user_id.is_(None)))
        if getattr(principal, "tenant_id", None):
            stmt = stmt.where(
                or_(MemoryItem.tenant_id == principal.tenant_id, MemoryItem.tenant_id.is_(None))
            )
        lanes = read_lanes(principal)
        if lanes is not None:
            stmt = stmt.where(MemoryItem.lane.in_(lanes))
        agent_id = getattr(principal, "agent_id", None)
        if agent_id:
            stmt = stmt.where(
                or_(
                    MemoryItem.agent_id == agent_id,
                    MemoryItem.agent_id.is_(None),
                    MemoryItem.shared_scope == "swarm_shared",
                )
            )
        federation_id = getattr(principal, "federation_id", None)
        tenant_id = getattr(principal, "tenant_id", None)
        user_id = getattr(principal, "user_id", None)
        scope = MemoryItem.federation_id.is_(None)
        if federation_id and tenant_id and user_id:
            scope = or_(
                scope,
                and_(
                    MemoryItem.federation_id == federation_id,
                    MemoryItem.tenant_id == tenant_id,
                    MemoryItem.user_id == user_id,
                ),
            )
        return s.exec(stmt.where(scope)).all()

    if session is not None:
        visible = _visible_items(session)
    else:
        with db.get_session() as s:
            visible = _visible_items(s)
    by_id = {item.id: item for item in visible}
    kept = []
    for result in results:
        memory = result.get("memory") or {}
        item = by_id.get(memory.get("id"))
        if item is None:
            continue
        source = item.model_dump(mode="json")
        for name in (
            "version",
            "status",
            "lifecycle_status",
            "superseded_by",
            "valid_from",
            "valid_to",
            "event_time",
            "event_time_precision",
            "tenant_id",
            "user_id",
            "agent_id",
            "federation_id",
            "shared_scope",
            "lane",
        ):
            memory[name] = source[name]
        kept.append(result)
    return kept


def _remedy_contract_conflict(
    *,
    memory_types,
    lanes,
    as_of,
    time_from,
    time_to,
    as_of_recorded,
    shared_scope,
    principal,
    namespace=None,
) -> bool:
    """调用方契约是零召回兜底（拾遗）兑现不了的 ⇒ 不许唤醒兜底（评审 N-01 修法后半句，票 05 续32）。

    兜底只拿得到 `query/domain/limit`：子串匹配不分类型、不看显式 lane/scope、没有
    时效视图；principal=None 时引擎 ACL 放行一切行。实测（`.scratch/gate/r41_probe2.py`）：
    默认档 verbatim 被兜底捞回、as_of 历史视图下兜底照样召回、lanes=['meeting']
    召出 lane=coding 的行——主流水线施加的契约，兜底一条都不带。宁 miss 不脏召：
    这些参数在场时零召回就如实返空。主体自身的授权泳道不算额外查询限制，
    补救结果还须经主搜索的权威水化校验，不能只信引擎自身的权限规则。
    """
    principal_lanes = _authorized_read_lanes(principal)
    # The remedy already enforces the principal's full lane scope; only a
    # narrower caller-selected subset is an unsupported remedy contract.
    lane_conflict = bool(lanes) and (principal_lanes is None or set(lanes) != set(principal_lanes))
    return bool(
        memory_types
        or lane_conflict
        or shared_scope
        or as_of is not None
        or time_from is not None
        or time_to is not None
        or as_of_recorded is not None
        or principal is None
        or namespace is not None
    )


def _suppress_echo_candidates(
    items: list[MemoryItem], params: RetrievalParams, principal: Any
) -> list[MemoryItem]:
    """Apply the same session/window contract after either recall path's remedy gate."""
    session_id = getattr(principal, "session_id", None)
    if not params.echo_suppress_enabled or not session_id:
        return items
    cutoff = utcnow() - timedelta(seconds=params.echo_suppress_window)
    filtered = []
    for item in items:
        created_at = item.created_at
        if item.session_id == session_id and created_at is not None:
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if created_at >= cutoff:
                continue
        filtered.append(item)
    return filtered


def _load_scoped_items(
    memory_ids: set[str] | list[str],
    *,
    memory_types: list[str] | None,
    lanes: list[str] | None,
    domain: str | None,
    shared_scope: str | None,
    as_of,
    time_from,
    time_to,
    as_of_recorded,
    params: RetrievalParams,
    principal,
    session,
    namespace: str | None = None,
    temporal_explain: dict | None = None,
) -> list[MemoryItem]:
    """Load active memories and apply the main search's scope/temporal filters.

    Graph expansion and any other auxiliary channel must rehydrate candidate IDs
    through this function instead of trusting upstream content. Keeping one
    implementation makes lane/tenant/agent/domain/shared-scope/status/time
    behavior identical for every retrieval channel.
    """
    ids = [memory_id for memory_id in memory_ids if memory_id]
    if not ids:
        return []

    def _query_items(s):
        statement = (
            select(MemoryItem)
            .where(MemoryItem.id.in_(ids))
            .where(MemoryItem.status == "active")
            .where(
                or_(MemoryItem.lifecycle_status.is_(None), MemoryItem.lifecycle_status != "retired")
            )
        )
        if namespace is not None:
            statement = statement.where(MemoryItem.namespace == namespace)
        authorized_lanes = _authorized_read_lanes(principal)
        if authorized_lanes is not None:
            statement = statement.where(MemoryItem.lane.in_(authorized_lanes))
        if not bool(getattr(principal, "is_admin", False)) and not _is_system_viewer(principal):
            viewer = getattr(principal, "user_id", None) or "default"
            statement = statement.where(
                or_(MemoryItem.user_id == viewer, MemoryItem.user_id.is_(None))
            )
            if getattr(principal, "tenant_id", None):
                statement = statement.where(
                    or_(
                        MemoryItem.tenant_id == principal.tenant_id,
                        MemoryItem.tenant_id.is_(None),
                    )
                )
            if getattr(principal, "agent_id", None):
                statement = statement.where(
                    or_(
                        MemoryItem.agent_id == principal.agent_id,
                        MemoryItem.agent_id.is_(None),
                        MemoryItem.shared_scope == "swarm_shared",
                    )
                )
            federation_id = getattr(principal, "federation_id", None)
            tenant_id = getattr(principal, "tenant_id", None)
            user_id = getattr(principal, "user_id", None)
            federation_scope = MemoryItem.federation_id.is_(None)
            if federation_id and tenant_id and user_id:
                federation_scope = or_(
                    federation_scope,
                    and_(
                        MemoryItem.federation_id == federation_id,
                        MemoryItem.tenant_id == tenant_id,
                        MemoryItem.user_id == user_id,
                    ),
                )
            statement = statement.where(federation_scope)
        return s.exec(statement).all()

    if session is not None:
        items = _query_items(session)
    else:
        with db.get_session() as s:
            items = _query_items(s)

    if memory_types:
        items = [m for m in items if m.memory_type in memory_types]
    elif not params.verbatim_in_recall:
        items = [m for m in items if m.memory_type != "verbatim"]
    if lanes:
        items = [m for m in items if m.lane in lanes]
    if domain and domain != "all":
        items = [m for m in items if getattr(m, "domain", "user") == domain]
    if shared_scope and shared_scope != "all":
        items = [m for m in items if getattr(m, "shared_scope", "private") == shared_scope]

    if as_of is not None or time_from is None or time_to is None:
        items = _chronos_filter(items, as_of=as_of)
    from lantai.retrieval.temporal import temporal_view_filter

    items, _temporal_explain = temporal_view_filter(
        items,
        as_of=as_of,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        strict=params.temporal_asof_strict,
        fuzzy_penalty=params.temporal_fuzzy_penalty,
    )
    if temporal_explain is not None:
        temporal_explain.update(_temporal_explain)
    return items


def _scoped_remedy_search(
    query: str,
    top_k: int,
    *,
    domain: str | None,
    lanes: list[str] | None,
    principal: Any,
    session: Any,
    params: RetrievalParams,
) -> list[dict]:
    """Apply authoritative scope and the existing session echo guard to remedies."""
    from lantai.cognition.shiyi import ShiyiEngine

    results = ShiyiEngine(session=session, principal=principal).remedy_search_pipeline(
        query=query,
        domain=domain or "all",
        allow_domain_relax=True,
        limit=top_k,
    )
    items = _load_scoped_items(
        [result["memory"]["id"] for result in results],
        memory_types=None,
        lanes=lanes,
        # Domain relaxation is part of the existing remedy contract.
        domain=None,
        shared_scope=None,
        as_of=None,
        time_from=None,
        time_to=None,
        as_of_recorded=None,
        params=params,
        principal=principal,
        session=session,
    )
    visible_ids = {memory.id for memory in _suppress_echo_candidates(items, params, principal)}
    return [result for result in results if result["memory"]["id"] in visible_ids]


def _lightmem_search_impl(
    query: str,
    top_k: int,
    memory_types: list[str] | None,
    lanes: list[str] | None,
    use_rerank: bool,
    trace: bool,
    explain: bool,
    *,
    domain: str | None,
    session: Any,
    params: RetrievalParams,
    principal,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    shared_scope: str | None = None,
    enable_shiyi: bool = False,
    budget_s: float | None = None,
    namespace: str | None = None,
) -> list[dict] | tuple[list[dict], list[dict]]:
    """Run bounded hypothesis recalls, dedupe to 2K, then rerank once on the raw query."""
    started = time.perf_counter()
    plan_timeout = None
    if budget_s is not None:
        plan_timeout = max(
            0.05,
            min(
                float(settings.LIGHTMEM_QUERY_PLAN_TIMEOUT),
                max(0.05, budget_s - (time.perf_counter() - started)),
            ),
        )
    plan = build_query_plan(query, timeout=plan_timeout)
    intent_info = {
        "intent": plan.get("intent", settings.DEFAULT_INTENT),
        "candidate_n": plan.get(
            "candidate_n", settings.INTENT_CANDIDATE_SIZES.get(settings.DEFAULT_INTENT, 10)
        ),
    }
    hypotheses = plan.get("hypotheses")
    if not isinstance(hypotheses, list):
        hypotheses = [query]
    normalized_hypotheses: list[str] = []
    seen_hypotheses: set[str] = set()
    for value in [query, *hypotheses]:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value and value not in seen_hypotheses:
            normalized_hypotheses.append(value)
            seen_hypotheses.add(value)
        if len(normalized_hypotheses) >= max(1, settings.LIGHTMEM_MAX_HYPOTHESES):
            break
    if not normalized_hypotheses:
        normalized_hypotheses = [query]

    pool_limit = max(0, 2 * top_k)
    if pool_limit == 0:
        return ([], []) if trace else []

    # One batch embedding keeps the model-call count fixed as hypotheses increase.
    embeddings: list[Any] = [None] * len(normalized_hypotheses)
    try:
        if budget_s is None:
            embeddings = embed(normalized_hypotheses)
        else:
            embed_timeout = max(0.05, budget_s - (time.perf_counter() - started))
            embeddings = embed(normalized_hypotheses, timeout=embed_timeout)
        if len(embeddings) != len(normalized_hypotheses):
            raise ValueError("embedding batch length does not match query plan")
    except Exception as exc:
        logger.warning("LightMem query embedding failed; using keyword recall: %s", exc)
        embeddings = [None] * len(normalized_hypotheses)

    recall_started = time.perf_counter()

    def _recall_one(index: int) -> list[dict]:
        return _hybrid_search_impl(
            normalized_hypotheses[index],
            top_k=pool_limit,
            memory_types=memory_types,
            lanes=lanes,
            use_rerank=False,
            trace=False,
            explain=explain,
            domain=domain,
            session=session,
            params=params,
            principal=principal,
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
            shared_scope=shared_scope,
            enable_shiyi=enable_shiyi,
            budget_s=budget_s,
            intent_info=intent_info,
            query_embedding=embeddings[index],
            namespace=namespace,
        )

    if session is None and len(normalized_hypotheses) > 1:
        with ThreadPoolExecutor(max_workers=len(normalized_hypotheses)) as executor:
            per_query_results = list(executor.map(_recall_one, range(len(normalized_hypotheses))))
    else:
        per_query_results = [_recall_one(index) for index in range(len(normalized_hypotheses))]

    # Each existing search path has already applied its ACL, lane/domain and time
    # filters. Merge only these hydrated results, keeping the strongest score per ID.
    by_memory_id: dict[str, dict] = {}
    for results in per_query_results:
        for result in results:
            memory = result.get("memory") or {}
            memory_id = memory.get("id")
            if not memory_id:
                continue
            current = by_memory_id.get(memory_id)
            if current is None or result.get("score", 0.0) > current.get("score", 0.0):
                by_memory_id[memory_id] = result
    query_candidates = sorted(
        by_memory_id.values(), key=lambda result: result.get("score", 0.0), reverse=True
    )

    if settings.LIGHTMEM_GRAPH_ENABLED and query_candidates:
        from lantai.retrieval.graph_retriever import one_hop_neighbor_ids
        from lantai.retrieval.hierarchical import classify_memory_layer, filter_and_resolve_layer

        seed_candidates = query_candidates[:pool_limit]
        seed_scores = {item["memory"]["id"]: item.get("score", 0.0) for item in seed_candidates}
        graph_links = one_hop_neighbor_ids(
            list(seed_scores),
            min_edge_conf=0.5,
            max_neighbors=pool_limit,
            session=session,
            principal=principal,
            as_of_recorded=as_of_recorded,
        )
        link_by_neighbor = {link["memory_id"]: link for link in graph_links}
        graph_ids = set(link_by_neighbor) - set(by_memory_id)
        graph_temporal_explain = {}
        graph_items = _load_scoped_items(
            graph_ids,
            memory_types=memory_types,
            lanes=lanes,
            domain=domain,
            shared_scope=shared_scope,
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
            params=params,
            principal=principal,
            session=session,
            namespace=namespace,
            temporal_explain=graph_temporal_explain,
        )
        graph_items, _ = filter_and_resolve_layer(graph_items, query, params)
        graph_items = _suppress_echo_candidates(graph_items, params, principal)
        for memory in graph_items:
            link = link_by_neighbor[memory.id]
            confidence = float(link["edge_confidence"])
            score = seed_scores.get(link["via_memory_id"], 0.0) * confidence * 0.9
            if score <= 0:
                score = float(params.w_decay) * float(memory.decay_score) * confidence
            by_memory_id[memory.id] = {
                "score": score,
                "score_mode": "graph",
                "memory": memory.model_dump(mode="json"),
                "document": memory.content,
                "layer": classify_memory_layer(memory),
            }
            if explain and memory.id in graph_temporal_explain:
                by_memory_id[memory.id]["explain"] = {"temporal": graph_temporal_explain[memory.id]}

    candidates = sorted(
        by_memory_id.values(), key=lambda result: result.get("score", 0.0), reverse=True
    )[:pool_limit]

    trace_steps = []
    if trace:
        trace_steps.extend(
            [
                {
                    "step": "lightmem_plan",
                    "elapsed_ms": round((recall_started - started) * 1000, 1),
                    "candidate_count": len(normalized_hypotheses),
                    "score_range": None,
                },
                {
                    "step": "lightmem_recall",
                    "elapsed_ms": round((time.perf_counter() - recall_started) * 1000, 1),
                    "candidate_count": len(candidates),
                    "score_range": None,
                },
            ]
        )

    if use_rerank and params.reranker_enabled and candidates:
        documents = [item["document"] for item in candidates]
        rerank_timeout = (
            max(0.05, budget_s - (time.perf_counter() - started)) if budget_s is not None else None
        )
        rerank_started = time.perf_counter()
        reranked = rerank(query, documents, top_k, timeout=rerank_timeout)
        by_index = {index: item for index, item in enumerate(candidates)}
        by_document: dict[str, list[dict]] = {}
        for item in candidates:
            by_document.setdefault(item["document"], []).append(item)
        ordered = []
        seen_memory_ids: set[str] = set()
        for entry in reranked:
            index = entry.get("index")
            candidate = (
                by_index.get(index)
                if isinstance(index, int) and not isinstance(index, bool)
                else None
            )
            if candidate is None:
                matches = by_document.get(entry.get("document"), [])
                candidate = matches.pop(0) if matches else None
            if candidate is not None:
                memory_id = candidate.get("memory", {}).get("id")
                if not memory_id or memory_id in seen_memory_ids:
                    continue
                seen_memory_ids.add(memory_id)
                ranked = dict(candidate)
                ranked["score"] = entry.get("score", candidate.get("score", 0.0))
                ranked["score_mode"] = "reranker"
                ordered.append(ranked)
        candidates = ordered if ordered else candidates[:top_k]
        if trace:
            trace_steps.append(
                {
                    "step": "reranker",
                    "time_ms": round((time.perf_counter() - rerank_started) * 1000, 2),
                    "model": settings.RERANKER_MODEL,
                    "scores": [item["score"] for item in ordered],
                }
            )
    if candidates:
        candidate_by_id = {item["memory"]["id"]: item for item in candidates}
        scored = [
            (item.get("score", 0.0), MemoryItem.model_validate(item["memory"]))
            for item in candidates
        ]
        ordered = scored
        if as_of is None and not (time_from is not None and time_to is not None):
            ordered = _apply_supersedes_order(scored, params=params, session=session)
        candidates = [
            {**candidate_by_id[memory.id], "score": score}
            for score, memory in ordered
            if memory.id in candidate_by_id
        ]
        candidates = candidates[:top_k]
        _attach_wanbi_facts(
            candidates,
            query,
            session=session,
            principal=principal,
            as_of=as_of,
            allowed_lanes=lanes,
            memory_types=memory_types,
            lanes=lanes,
            domain=domain,
            shared_scope=shared_scope,
            namespace=namespace,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
            params=params,
        )

    if trace:
        return candidates, trace_steps
    return candidates


def _hybrid_search_impl(
    query: str,
    top_k: int = 5,
    memory_types: list[str] | None = None,
    lanes: list[str] | None = None,
    use_rerank: bool = True,
    trace: bool = False,
    explain: bool = False,
    domain: str | None = None,
    session: Any = None,
    params: RetrievalParams | None = None,
    principal=None,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    shared_scope: str | None = None,
    enable_shiyi: bool = False,
    budget_s: float | None = None,
    intent_info: dict | None = None,
    query_embedding: Any = _EMBEDDING_UNSET,
    namespace: str | None = None,
) -> list[dict] | tuple[list[dict], list[dict]]:
    p = params or RetrievalParams()
    trace_steps = []
    t0 = time.perf_counter()

    # Step 1: 意图分类
    # 预算传导（票 90）：意图分类是同步 LLM 调用，此前不吃 budget_s，钩子 8s 墙
    # 下它单独就能吃掉 11s（实测），整轮必超时降级、event_id 丢失。留 25% 余量
    # 给后续 embed/BM25/组装——与 build_context 给 embed 的 85% 口径一致，
    # 因为 t0 就在这里，外层剩余预算是整段检索的。
    #
    # 无预算时**按旧单参形状调用**：既有评测/测试按 `lambda q: {...}` 替身
    # mock 这个函数，多一个关键字即 TypeError（与 shell_hook 的
    # `test_unconfigured_call_keeps_legacy_signature` 同一纪律——首版无条件
    # 传 timeout= 打挂了 test_rerank_index_and_schema 两条用例）。
    if intent_info is None:
        if budget_s is None:
            intent_info = classify_intent(query)
        else:
            intent_info = classify_intent(query, timeout=max(0.05, budget_s * 0.25))
    candidate_n = intent_info["candidate_n"]
    if trace:
        t1 = time.perf_counter()
        trace_steps.append(
            {
                "step": "intent",
                "elapsed_ms": round((t1 - t0) * 1000, 1),
                "candidate_count": None,
                "score_range": None,
            }
        )

    # Step 2: 向量检索（ChromaDB HNSW 索引，异常平滑降级：拾遗 ADR-0028）
    fetch_n = candidate_n * p.reranker_multiplier
    vector_results = []
    vector_disabled_reason = None
    try:
        # lane / domain 附加条件（票 .scratch/readside-gaps/15 前是平铺多键，
        # 与 principal 条件叠加后超过 Chroma「where 只接受一个顶层算符」的
        # 限制，整次查询 ValueError → 静默降级成纯关键词检索，向量召回全丢）。
        extra: dict = {}
        if lanes:
            extra["lane"] = lanes[0] if len(lanes) == 1 else {"$in": lanes}
        if domain and domain != "all":
            extra["domain"] = domain

        # 归属过滤（票 .scratch/readside-gaps/15）：admin / principal=None →
        # None（不过滤）；否则 user_id == viewer OR user_id == ""（空串是
        # NULL 属主在向量库里的落点，332/353 条真实向量都是它）。
        filters = vector_owner_filter(principal, extra or None)

        # D-04 预算传导：只在调用方给了预算时才传 timeout。无预算时按旧签名
        # embed([query]) 调用——评测替身 embed_for_eval、各测试的 _hash_embed
        # 等单参实现被 patch 到 hybrid.embed 上，无条件传 timeout=None 会让它们
        # TypeError，被下面的 except 吞掉后静默退化为纯关键词检索（v0.65 回归）。
        if query_embedding is _EMBEDDING_UNSET:
            qv = (embed([query], timeout=budget_s) if budget_s is not None else embed([query]))[0]
        elif query_embedding is None:
            raise RuntimeError("batched query embedding unavailable")
        else:
            qv = query_embedding
        vector_store = get_vector_store()
        vector_results = vector_store.search(
            qv, top_k=fetch_n, filters=filters if filters else None
        )
        # ADR-0008: Drop irrelevant vector results (Chroma pads up to top_k)
        vector_results = [r for r in vector_results if r.get("distance", 1.0) < 0.8]
    except Exception as e:
        logger.warning(f"Vector search failed, falling back to keyword (Shiyi): {e}")
        message = str(e)
        vector_disabled_reason = (
            "embed_model_mismatch"
            if message.startswith("embedding identity mismatch")
            else "embed_identity_unknown"
            if message.startswith("embedding identity unknown")
            else "vector_search_failed"
        )
        vector_results = []

    if trace:
        t2 = time.perf_counter()
        scores = [1.0 - r["distance"] for r in vector_results] if vector_results else []
        trace_steps.append(
            {
                "step": "vector_search",
                "elapsed_ms": round((t2 - t1) * 1000, 1),
                "candidate_count": len(vector_results),
                "score_range": [round(min(scores), 3), round(max(scores), 3)] if scores else None,
                "fallback": not vector_results,
                "vector_disabled_reason": vector_disabled_reason,
            }
        )

    if not vector_results:
        # 向量检索失败（embedding 超时/401/未配置/空库）→ FTS5 + BM25 兜底（拾遗），降级可用而非零召回
        return _keyword_fallback(
            query,
            top_k,
            fetch_n,
            memory_types,
            lanes,
            trace,
            trace_steps,
            t0,
            explain,
            domain=domain,
            session=session,
            params=p,
            principal=principal,
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            as_of_recorded=as_of_recorded,
            shared_scope=shared_scope,
            enable_shiyi=enable_shiyi,
            namespace=namespace,
        )

    # Step 3: FTS5 子串召回（ADR-0008）与 BM25 召回（F2 重构）
    fts_hits: set[str] = set()
    fts_bm25_results = []
    try:

        def _get_s(cb):
            if session is not None:
                return cb(session)
            with db.get_session() as s:
                return cb(s)

        def _search_fts_cb(s):
            return set(
                search_fts(
                    s.connection().connection.driver_connection,
                    query,
                    top_k=p.fts_recall_top_k,
                    lanes=lanes,
                    domain=domain,
                    principal=principal,
                    **({"namespace": namespace} if namespace is not None else {}),
                )
            )

        fts_hits = _get_s(_search_fts_cb)

        def _search_fts_bm25_cb(s):
            return search_fts_bm25(
                s.connection().connection.driver_connection,
                query,
                top_k=fetch_n,
                lanes=lanes,
                domain=domain,
                principal=principal,
                **({"namespace": namespace} if namespace is not None else {}),
            )

        fts_bm25_results = _get_s(_search_fts_bm25_cb)
    except Exception as e:
        # BM25 通道失守不得静默（票 .scratch/retrieval-silent-failure/01）：
        # 静默时用户只能看到「结果变少」，无法区分是内容不相关还是索引坏了。
        # 与上方向量失败的既有留痕（:438）对齐口径。
        logger.warning(f"BM25 search failed, falling back to FTS hits only: {e}")

    # 从 SQLite 加载完整记忆项（Vector, BM25 和 FTS 的并集）
    vector_ids = [r["id"] for r in vector_results]
    bm25_ids = [r[0] for r in fts_bm25_results]
    all_ids = set(vector_ids) | set(bm25_ids) | fts_hits
    if not all_ids:
        if trace:
            return [], trace_steps
        return []

    _temporal_explain = {}
    items = _load_scoped_items(
        all_ids,
        memory_types=memory_types,
        lanes=lanes,
        domain=domain,
        shared_scope=shared_scope,
        as_of=as_of,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        params=p,
        principal=principal,
        session=session,
        namespace=namespace,
        temporal_explain=_temporal_explain,
    )

    if trace:
        t3 = time.perf_counter()
        trace_steps.append(
            {
                "step": "decay_filter",
                "elapsed_ms": round((t3 - t2) * 1000, 1),
                "candidate_count": len(items),
                "score_range": None,
            }
        )

    if not items:
        if (
            enable_shiyi
            and query
            and query.strip()
            and not _remedy_contract_conflict(
                memory_types=memory_types,
                lanes=lanes,
                as_of=as_of,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                shared_scope=shared_scope,
                principal=principal,
                namespace=namespace,
            )
        ):
            try:
                remedy_results = _scoped_remedy_search(
                    query,
                    top_k,
                    domain=domain,
                    lanes=lanes,
                    principal=principal,
                    session=session,
                    params=p,
                )
                remedy_results = _filter_remedy_federation(remedy_results, principal, session)
                if remedy_results:
                    if trace:
                        t_rem = time.perf_counter()
                        trace_steps.append(
                            {
                                "step": "shiyi_remedy",
                                "elapsed_ms": round((t_rem - t0) * 1000, 1),
                                "candidate_count": len(remedy_results),
                                "score_range": [
                                    round(min(r["score"] for r in remedy_results), 3),
                                    round(max(r["score"] for r in remedy_results), 3),
                                ],
                            }
                        )
                        return remedy_results, trace_steps
                    return remedy_results
            except Exception as e:
                logger.warning("Shiyi auto-remedy in main pipeline failed (fail-safe): %s", e)

        if trace:
            return [], trace_steps
        return []

    # Step 4: RRF (Reciprocal Rank Fusion) + 衰减 融合打分 (F2)
    vector_ranks = {r["id"]: idx for idx, r in enumerate(vector_results)}
    bm25_ranks = {r[0]: idx for idx, r in enumerate(fts_bm25_results)}

    # 错误签名通道（v022 吸收 M6）：查询里的报错签名抽出一次，打分时
    # 正文精确命中同一签名的候选加有界 bonus；识别不到则整条规则不参与。
    query_signatures = extract_error_signatures(query) if p.errsig_bonus > 0 else ()

    # 磨勘（v0.29 · MCMA 建议项 4）：抽象层级与意图选层
    from lantai.retrieval.hierarchical import (
        classify_memory_layer,
        filter_and_resolve_layer,
    )

    items, target_layer = filter_and_resolve_layer(items, query, p)
    # Keep echo suppression after the remedy gate: suppressed writes must not
    # trigger a second recall path that can return the same fresh session data.
    items = _suppress_echo_candidates(items, p, principal)

    # episode credit 影子加权（票据 D，ADR-0056；默认关）：命中记忆的累计
    # 轨迹信用作乘性加权信号。关闭时此处短路，episode 表一次都不碰
    # （零额外查询开销，逐位一致零回归）。
    credit_map = None
    if p.episode_credit_enabled:
        from lantai.services.episode_service import episode_credit_map

        credit_map = episode_credit_map([m.id for m in items])

    scored_items = []
    breakdowns: dict[str, dict] = {}
    rrf_k = 60

    for m in items:
        from lantai.memory.policies import get_cognitive_policy

        policy = get_cognitive_policy(getattr(m, "role", "observation"))
        lane_boost = policy.base_boost
        decay_class_name = getattr(m, "decay_class", None) or policy.decay_class
        lane = getattr(m, "lane", "general") or "general"
        persona_boost = 1.05 if lane in ("preference", "rule") else 1.0
        fts_hit = 1.0 if m.id in fts_hits else 0.0

        # RRF 分数计算，并根据权重放大以与原来量级对齐
        rrf_vec = 1.0 / (rrf_k + vector_ranks[m.id] + 1) if m.id in vector_ranks else 0.0
        rrf_bm = 1.0 / (rrf_k + bm25_ranks[m.id] + 1) if m.id in bm25_ranks else 0.0

        # 将 RRF 分数放大（因为 1/61 约等于 0.016，乘以常数让它回到接近 1.0 的量级，或者直接接受新分数）
        RRF_SCALE = 60.0
        vec_score = p.w_vector * rrf_vec * RRF_SCALE
        bm25_score = p.w_bm25 * rrf_bm * RRF_SCALE

        actual_decay = m.decay_score * _age_multiplier(m)
        score = (
            (vec_score + bm25_score + p.w_fts * fts_hit + p.w_decay * actual_decay)
            * lane_boost
            * persona_boost
        )

        # 错误签名 bonus（M6）：正文精确包含查询中的报错签名 → 有界加分
        errsig_hit_value = 0.0
        if query_signatures:
            errsig_hit_value = signature_bonus(m.content, query_signatures, p.errsig_bonus)
            if errsig_hit_value:
                score += errsig_hit_value

        # episode credit 影子加权（票据 D）：score × (1 + w·tanh(credit))，
        # tanh 有界压缩防极端 credit 主导排序；credit=0 时乘子恒 1。
        ep_credit_value = 0.0
        if credit_map is not None:
            ep_credit_value = credit_map.get(m.id, 0.0)
            if ep_credit_value:
                score *= 1.0 + p.episode_credit_weight * math.tanh(ep_credit_value)

        # 磨勘（v0.29 · MCMA 建议项 4）：抽象层级加权
        m_layer = classify_memory_layer(m)
        layer_multiplier = 1.0
        if target_layer in ("h0", "h1", "h2") and m_layer == target_layer:
            layer_multiplier = p.hierarchical_boost
            score *= layer_multiplier

        scored_items.append((score, m))
        if explain:
            breakdowns[m.id] = {
                "vector": round(vec_score, 4),
                "bm25": round(bm25_score, 4),
                "fts": round(p.w_fts * fts_hit, 4),
                "decay": round(p.w_decay * actual_decay, 4),
                "lane_boost": lane_boost,
                "persona_boost": persona_boost,
                "layer": m_layer,
                "layer_multiplier": layer_multiplier,
                "errsig_bonus": round(errsig_hit_value, 4),
                "episode_credit": round(ep_credit_value, 4),
                "final": round(score, 4),
                "decay_class": decay_class_name,
                "decay_multiplier": round(_age_multiplier(m), 4),
            }
            if m.id in _temporal_explain:
                breakdowns[m.id]["temporal"] = _temporal_explain[m.id]

    # 按照分数降序排列
    scored_items.sort(key=lambda x: x[0], reverse=True)

    if as_of is None and not (time_from is not None and time_to is not None):
        scored_items = _apply_supersedes_order(scored_items, breakdowns, params=p, session=session)
    # MMR 多样性选择（v022 吸收 M4，默认关）：mmr = λ·相关 −(1−λ)·冗余。
    # 关闭/候选不足时逐条退回按分截断，与改前一字不差（零回归铁律）。
    if p.mmr_enabled and len(scored_items) > fetch_n:
        scored_items = mmr_select(scored_items, fetch_n, lam=p.mmr_lambda)
        if explain:
            prior_texts: list = []
            for sc, mm in scored_items:
                if mm.id in breakdowns:
                    breakdowns[mm.id]["mmr_selected"] = True
                    breakdowns[mm.id]["mmr_redundancy"] = round(
                        _redundancy(mm.content, prior_texts), 4
                    )
                prior_texts.append(mm.content)
    candidates = scored_items[:fetch_n]

    # Step 5: Reranker（可选）
    if use_rerank and p.reranker_enabled and candidates:
        docs = [m.content for _, m in candidates]
        # D-04 预算传导：rerank 限等剩余预算（超预算快速降级混合检索）
        rr_timeout = (
            max(0.05, budget_s - (time.perf_counter() - t0)) if budget_s is not None else None
        )
        reranked = rerank(query, docs, top_k, timeout=rr_timeout)
        if reranked:
            doc_to_m = {m.content: m for _, m in candidates}
            reranked_scored = []
            for r in reranked:
                idx = r.get("index")
                if idx is not None and 0 <= idx < len(candidates):
                    reranked_scored.append((r["score"], candidates[idx][1]))
                elif r.get("document") in doc_to_m:
                    reranked_scored.append((r["score"], doc_to_m[r["document"]]))
            if as_of is None and not (time_from is not None and time_to is not None):
                reranked_scored = _apply_supersedes_order(
                    reranked_scored, breakdowns, params=p, session=session
                )
            results = []
            for s, m in reranked_scored:
                item = {
                    "score": s,
                    "score_mode": "reranker",
                    "memory": m.model_dump(mode="json"),
                    "document": m.content,
                    "layer": classify_memory_layer(m),
                }
                if explain:
                    item["explain"] = breakdowns.get(m.id)
                results.append(item)
            _attach_wanbi_facts(
                results,
                query,
                session=session,
                principal=principal,
                as_of=as_of,
                allowed_lanes=lanes,
                memory_types=memory_types,
                lanes=lanes,
                domain=domain,
                shared_scope=shared_scope,
                namespace=namespace,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                params=p,
            )
            if trace:
                t4 = time.perf_counter()
                rr_scores = [r["score"] for r in reranked]
                trace_steps.append(
                    {
                        "step": "reranker",
                        "time_ms": round((t4 - t3) * 1000, 2),
                        "model": "bge-reranker-v2-m3",
                        "scores": rr_scores,
                    }
                )
            if trace:
                return results, trace_steps
            return results

    results = []
    for s, m in candidates[:top_k]:
        item = {
            "score": s,
            "score_mode": "rrf",
            "memory": m.model_dump(mode="json"),
            "document": m.content,
            "layer": classify_memory_layer(m),
        }
        if explain:
            item["explain"] = breakdowns.get(m.id)
        results.append(item)
    _attach_wanbi_facts(
        results,
        query,
        session=session,
        principal=principal,
        as_of=as_of,
        allowed_lanes=lanes,
        memory_types=memory_types,
        lanes=lanes,
        domain=domain,
        shared_scope=shared_scope,
        namespace=namespace,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        params=p,
    )
    if trace:
        t4 = time.perf_counter()
        final_scores = [s for s, _ in candidates[:top_k]]
        trace_steps.append(
            {
                "step": "final",
                "elapsed_ms": round((t4 - t0) * 1000, 1),
                "candidate_count": len(results),
                "score_range": [round(min(final_scores), 3), round(max(final_scores), 3)]
                if final_scores
                else None,
            }
        )
        return results, trace_steps
    return results


def _attach_wanbi_facts(
    results: list,
    query: str,
    session=None,
    principal=None,
    as_of=None,
    allowed_lanes=None,
    *,
    memory_types=None,
    lanes=None,
    domain=None,
    shared_scope=None,
    namespace=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    params=None,
) -> None:
    """完璧（ADR-0057）：当检索 query 包含多实体时，将原子事实按来源记忆血统或相关度挂载。"""
    if not results or not query or time_from is not None or time_to is not None:
        return
    try:
        from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query

        def _do_search(s):
            source_ids = {
                source_id
                for item in results
                for source_id in (
                    item.get("memory", {}).get("id"),
                    item.get("memory", {}).get("superseded_by"),
                )
                if source_id
            }
            sources = _load_scoped_items(
                source_ids,
                memory_types=memory_types,
                lanes=lanes,
                domain=domain,
                shared_scope=shared_scope,
                as_of=as_of,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                params=params or RetrievalParams(),
                principal=principal,
                session=s,
                namespace=namespace,
            )
            return search_atomic_facts_by_query(
                s,
                query,
                principal=principal,
                limit=5,
                as_of=as_of,
                allowed_lanes=allowed_lanes,
                as_of_recorded=as_of_recorded,
                time_from=time_from,
                time_to=time_to,
                source_memory_ids=[m.id for m in sources],
            )

        if session is not None:
            facts = _do_search(session)
        else:
            with db.get_session() as s:
                facts = _do_search(s)

        if facts:
            # 建立 source_memory_id -> facts 索引，优先按血统精准挂载
            source_map: dict[str, list[dict]] = {}
            for f in facts:
                if f.get("source_memory_id"):
                    source_map.setdefault(f["source_memory_id"], []).append(f)

            result_ids = {item.get("memory", {}).get("id") for item in results}
            for item in results:
                mem = item.get("memory", {}) or {}
                mid = mem.get("id")
                attached = list(source_map.get(mid, [])) if mid else []
                # 血统沿 superseded_by 前进一跳：结果是被迟到更正替换的旧记忆、而接替它的
                # 新记忆不在结果集中时，新记忆的事实挂到旧记忆下（稽古 ADR-0048 语义）。
                # 这是显式血统，不是「挂给首位」：无血统关系的事实一律不挂（X-01）。
                succ = mem.get("superseded_by")
                if succ and succ not in result_ids and succ in source_map:
                    attached.extend(source_map[succ])
                if attached:
                    item["atomic_facts"] = attached
            # 严格血统匹配：严禁将孤儿事实/未匹配事实强行挂给首位条目（X-01 隐私跨条目泄漏）
    except Exception as exc:
        logger.warning("完璧事实挂载异常（零阻断）: %s", exc)


def index_memory_item(memory_id: str, embedding: list[float], metadata: dict):
    get_vector_store().add(
        ids=[memory_id],
        embeddings=[embedding],
        metadatas=[metadata],
    )


def delete_memory_item(memory_id: str):
    """从向量存储删除记忆项"""
    get_vector_store().delete([memory_id])


def has_memory_item(memory_id: str) -> bool:
    """向量条目在场核查（复原路径三层自查用；不做嵌入计算）"""
    return bool(get_vector_store().has(memory_id))


def _chronos_filter(items: list, as_of=None) -> list:
    """Chronos 双时间过滤：未到 valid_from 的剔除，已过 valid_to 的衰减到 0.3 倍。

    衰减作用在**本地副本**上（票 `.scratch/review-fixes-2026-10/10`）：带 session
    的检索调用一旦 commit，原地 `m.decay_score *= 0.3` 会把读路径的临时降权永久
    写回库。副本与原对象唯一差异是 decay_score（`model_copy` 逐字段拷贝），
    排序/打分/model_dump 读到的都是降权后的值——语义与改前逐字一致。

    **as_of 显式查询时 vf>now 剔除不执行**（票
    `.scratch/v0.64-next-window-2026-11/06`）：本函数是**当前态**过滤器，
    「未到 valid_from」语义以当下时刻为准；as-of 历史视图的时效判定全权归
    `temporal_view_filter`（asof_matches 的 validity 分支 + I4 + strict），
    两处对同一列各判一次会互相打架——实证：SQLModel 0.0.42 下
    `Field(default_factory=utcnow)` 列的显式 `valid_from=None` 在 flush 时
    被改写为落库时刻（temporal.py:71 既有已知限制），vf(落库今天) >
    as_of(历史) → 开区间种子被误杀 → E2 双视图 6 例零召回。vt 过期衰减
    （0.3×）两种模式都保留（as_of 模式按 as_of 时刻算过期，与
    temporal_view_filter 的软降权乘子语义正交）。
    """
    from lantai.core.time import utcnow
    from lantai.retrieval.temporal import _ensure_utc

    now = _ensure_utc(as_of) if as_of else utcnow()
    temporally_valid = []
    for m in items:
        vf = m.valid_from
        if vf and vf.tzinfo is None:
            vf = vf.replace(tzinfo=UTC)
        vt = m.valid_to
        if vt and vt.tzinfo is None:
            vt = vt.replace(tzinfo=UTC)
        if not as_of and vf and vf > now:
            continue  # 仅当前态剔除「未生效」；as_of 模式归 temporal_view_filter
        if vt and vt < now:
            m = m.model_copy(update={"decay_score": m.decay_score * 0.3})
        temporally_valid.append(m)
    return temporally_valid


def _age_multiplier(m) -> float:
    """按显式衰减类计算乘子，缺省时回退角色策略（procedural 恒 1.0）。"""
    from lantai.core.time import utcnow as _utcnow
    from lantai.memory.decay_class import decay_multiplier as _dm

    last = m.last_used_at or m.created_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    days = max(0.0, (_utcnow() - last).total_seconds() / 86400.0)
    from lantai.memory.policies import get_cognitive_policy

    policy = get_cognitive_policy(getattr(m, "role", "observation"))
    return _dm(getattr(m, "decay_class", None) or policy.decay_class, days)


def _keyword_fallback(
    query: str,
    top_k: int,
    fetch_n: int,
    memory_types: list[str] | None,
    lanes: list[str] | None,
    trace: bool,
    trace_steps: list,
    t0: float,
    explain: bool = False,
    domain: str | None = None,
    session: Any = None,
    params: RetrievalParams | None = None,
    as_of=None,
    time_from=None,
    time_to=None,
    as_of_recorded=None,
    principal=None,
    shared_scope: str | None = None,
    enable_shiyi: bool = False,
    namespace: str | None = None,
) -> list[dict] | tuple[list[dict], list[dict]]:
    """向量检索降级路径：FTS5 召回作候选集，BM25 + decay 打分（无向量分）。

    权重归一化到 1：只使用 (W_BM25 + W_FTS + W_DECAY)。
    不触发 reranker——embedding 已不可用，rerank 大概率同样失败，保持降级可用。
    """
    from sqlalchemy import or_

    p = params or RetrievalParams()
    fts_bm25_results = []
    fts_hits: set[str] = set()

    def _get_s(cb):
        if session is not None:
            return cb(session)
        with db.get_session() as s:
            return cb(s)

    try:

        def _fts_bm25_cb(s):
            return search_fts_bm25(
                s.connection().connection.driver_connection,
                query,
                top_k=max(fetch_n, p.fts_recall_top_k),
                lanes=lanes,
                domain=domain,
                principal=principal,
                **({"namespace": namespace} if namespace is not None else {}),
            )

        fts_bm25_results = _get_s(_fts_bm25_cb)

        def _fts_hit_cb(s):
            return search_fts(
                s.connection().connection.driver_connection,
                query,
                top_k=max(fetch_n, p.fts_recall_top_k),
                lanes=lanes,
                domain=domain,
                principal=principal,
                **({"namespace": namespace} if namespace is not None else {}),
            )

        fts_hits = set(_get_s(_fts_hit_cb))
    except Exception as e:
        # 已处于向量失败后的降级路径，此处再失守即只剩 LIKE 兜底。
        # 必须留痕：静默时上层看到的是空结果，与「确实没存过」完全同形
        # （票 .scratch/retrieval-silent-failure/01）。
        logger.warning(f"FTS hit search failed in keyword fallback, LIKE remains only: {e}")
        fts_hits = set()

    candidate_ids = set(r[0] for r in fts_bm25_results) | fts_hits

    # ADR-0028
    clean_q = query.strip()
    import re

    from lantai.core.text import LIKE_ESCAPE_CHAR, like_escape

    clean_q_no_punct = re.sub(r"[^\w\u4e00-\u9fa5]+", " ", clean_q).strip()
    tokens = [w for w in clean_q_no_punct.split() if w.strip()]
    if not tokens:
        tokens = [w for w in list(clean_q.replace(" ", "")) if w.strip()]
        # 票 28 病灶 2：裸字回退路径守门——逐字符碎片剥除 LIKE 通配与
        # 转义元字符（% _ \），剥完为空则本臂空手（宁空不全库）。主路径
        # token 含义保留，仅经 like_escape 转义后进 LIKE。
        tokens = [w2 for w2 in (re.sub(r"[%_\\]+", "", w) for w in tokens) if w2]

    has_short_tokens = any(len(t) < 3 for t in tokens)

    if (not candidate_ids or has_short_tokens) and tokens:
        try:
            from sqlalchemy import or_

            def _like_cb(s):
                conditions = [
                    MemoryItem.content.like(f"%{like_escape(t)}%", escape=LIKE_ESCAPE_CHAR)
                    for t in tokens
                ]
                stmt = (
                    select(MemoryItem.id)
                    .where(MemoryItem.status == "active")
                    .where(
                        or_(
                            MemoryItem.lifecycle_status.is_(None),
                            MemoryItem.lifecycle_status != "retired",
                        )
                    )
                    .where(or_(*conditions))
                )
                if namespace is not None:
                    stmt = stmt.where(MemoryItem.namespace == namespace)
                if principal:
                    if not bool(getattr(principal, "is_admin", False)) and not _is_system_viewer(
                        principal
                    ):
                        # 归属（票 `.scratch/fts-null-owner/03`）：**必须带
                        # OR IS NULL**。LIKE 是关键词召回的最后一层
                        # （向量挂了走 FTS，FTS 挂了只剩它），且
                        # `has_short_tokens`（`hybrid.py:1176`）让它在
                        # **短词查询时必然参与**——中文单字词、缩写、
                        # 型号（"3080"、"RX"）都 <3 字符。真实库 657 行
                        # memoryitem 里 636 行是 NULL 属主（96.8%），
                        # 只写等值匹配等于短词查询下老记忆全体消失。
                        #
                        # 与 `fts.py` 两处、向量通道（票 15）、其余读侧
                        # scope 同一口径；写侧（`ensure_can_delete`）
                        # 形状不同，不能照抄。
                        viewer = getattr(principal, "user_id", None) or "default"
                        stmt = stmt.where(
                            or_(
                                MemoryItem.user_id == viewer,
                                MemoryItem.user_id.is_(None),
                            )
                        )
                        # 租户（票 18）：原为 `if principal:` 下的独立臂，admin
                        # 也被过滤（比终闸窄）；现收进本豁免守卫（与终闸
                        # `_query_items:662-668` 同构）并补 `OR IS NULL` 半边——
                        # 修前带头调用把 NULL 租户老行在 LIKE 这层单独塌空。
                        if getattr(principal, "tenant_id", None):
                            stmt = stmt.where(
                                or_(
                                    MemoryItem.tenant_id == principal.tenant_id,
                                    MemoryItem.tenant_id.is_(None),
                                )
                            )
                        # Match the final visibility gate before consuming the
                        # bounded LIKE candidate slots.
                        if getattr(principal, "agent_id", None):
                            stmt = stmt.where(
                                or_(
                                    MemoryItem.agent_id == principal.agent_id,
                                    MemoryItem.agent_id.is_(None),
                                    MemoryItem.shared_scope == "swarm_shared",
                                )
                            )
                        federation_id = getattr(principal, "federation_id", None)
                        tenant_id = getattr(principal, "tenant_id", None)
                        user_id = getattr(principal, "user_id", None)
                        if federation_id and tenant_id and user_id:
                            stmt = stmt.where(
                                or_(
                                    MemoryItem.federation_id.is_(None),
                                    and_(
                                        MemoryItem.federation_id == federation_id,
                                        MemoryItem.tenant_id == tenant_id,
                                        MemoryItem.user_id == user_id,
                                    ),
                                )
                            )
                        else:
                            stmt = stmt.where(MemoryItem.federation_id.is_(None))
                    # session 收窄已摘除（票 18 implement 轮裁决）：终闸
                    # `_query_items` 从不过滤 session、向量通道同样不过——此处
                    # `session_id == ?` 是与终闸相反的孤儿语义，带头调用还会
                    # 连带滤掉全部 NULL session 老行。
                stmt = stmt.limit(max(fetch_n, p.fts_recall_top_k))
                return s.exec(stmt).all()

            like_items = _get_s(_like_cb)
            candidate_ids |= set(like_items)
        except Exception as e:
            # 最后一道兜底失守——检索能力已耗尽，即将返回空。
            # 这条 warning 是「索引全坏」与「确实没存过」唯一可区分的信号，
            # 不得静默（票 .scratch/retrieval-silent-failure/01）。
            logger.warning(f"LIKE fallback failed, retrieval exhausted: {e}")

    if not candidate_ids:
        if (
            enable_shiyi
            and query
            and query.strip()
            and not _remedy_contract_conflict(
                memory_types=memory_types,
                lanes=lanes,
                as_of=as_of,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                shared_scope=shared_scope,
                principal=principal,
                namespace=namespace,
            )
        ):
            try:
                remedy_results = _scoped_remedy_search(
                    query,
                    top_k,
                    domain=domain,
                    lanes=lanes,
                    principal=principal,
                    session=session,
                    params=p,
                )
                remedy_results = _filter_remedy_federation(remedy_results, principal, session)
                if remedy_results:
                    if trace:
                        t_rem = time.perf_counter()
                        trace_steps.append(
                            {
                                "step": "shiyi_remedy_keyword",
                                "elapsed_ms": round((t_rem - t0) * 1000, 1),
                                "candidate_count": len(remedy_results),
                                "score_range": [
                                    round(min(r["score"] for r in remedy_results), 3),
                                    round(max(r["score"] for r in remedy_results), 3),
                                ],
                            }
                        )
                        return remedy_results, trace_steps
                    return remedy_results
            except Exception as e:
                logger.warning("Shiyi auto-remedy in keyword fallback failed (fail-safe): %s", e)

        if trace:
            return [], trace_steps
        return []

    _temporal_explain = {}
    items = _load_scoped_items(
        candidate_ids,
        memory_types=memory_types,
        lanes=lanes,
        domain=domain,
        shared_scope=shared_scope,
        as_of=as_of,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        params=p,
        principal=principal,
        session=session,
        namespace=namespace,
        temporal_explain=_temporal_explain,
    )

    # 磨勘（v0.29 · MCMA 建议项 4）：关键词降级分支抽象层级与意图选层
    from lantai.retrieval.hierarchical import (
        classify_memory_layer,
        filter_and_resolve_layer,
    )

    items, target_layer = filter_and_resolve_layer(items, query, p)

    if not items:
        if (
            enable_shiyi
            and query
            and query.strip()
            and not _remedy_contract_conflict(
                memory_types=memory_types,
                lanes=lanes,
                as_of=as_of,
                time_from=time_from,
                time_to=time_to,
                as_of_recorded=as_of_recorded,
                shared_scope=shared_scope,
                principal=principal,
                namespace=namespace,
            )
        ):
            try:
                remedy_results = _scoped_remedy_search(
                    query,
                    top_k,
                    domain=domain,
                    lanes=lanes,
                    principal=principal,
                    session=session,
                    params=p,
                )
                remedy_results = _filter_remedy_federation(remedy_results, principal, session)
                if remedy_results:
                    if trace:
                        t_rem = time.perf_counter()
                        trace_steps.append(
                            {
                                "step": "shiyi_remedy_keyword_filter",
                                "elapsed_ms": round((t_rem - t0) * 1000, 1),
                                "candidate_count": len(remedy_results),
                                "score_range": [
                                    round(min(r["score"] for r in remedy_results), 3),
                                    round(max(r["score"] for r in remedy_results), 3),
                                ],
                            }
                        )
                        return remedy_results, trace_steps
                    return remedy_results
            except Exception as e:
                logger.warning(
                    "Shiyi auto-remedy in keyword fallback items empty failed (fail-safe): %s", e
                )

        if trace:
            return [], trace_steps
        return []

    items = _suppress_echo_candidates(items, p, principal)

    # FTS BM25 + decay 融合
    bm25_ranks = {r[0]: idx for idx, r in enumerate(fts_bm25_results)}
    total_w = p.w_bm25 + p.w_fts + p.w_decay
    rrf_k = 60

    scored = []
    breakdowns: dict[str, dict] = {}
    for m in items:
        from lantai.memory.policies import get_cognitive_policy

        policy = get_cognitive_policy(getattr(m, "role", "observation"))
        lane_boost = policy.base_boost
        decay_class_name = getattr(m, "decay_class", None) or policy.decay_class

        rrf_bm = 1.0 / (rrf_k + bm25_ranks[m.id] + 1) if m.id in bm25_ranks else 0.0
        bm25_score = p.w_bm25 * rrf_bm * 60.0
        fts_hit = 1.0 if m.id in fts_hits else 0.0

        actual_decay = m.decay_score * _age_multiplier(m)
        score = ((bm25_score + p.w_fts * fts_hit + p.w_decay * actual_decay) / total_w) * lane_boost

        # 磨勘（v0.29 · MCMA 建议项 4）：抽象层级加权
        m_layer = classify_memory_layer(m)
        layer_multiplier = 1.0
        if target_layer in ("h0", "h1", "h2") and m_layer == target_layer:
            layer_multiplier = p.hierarchical_boost
            score *= layer_multiplier

        scored.append((score, m))
        if explain:
            breakdowns[m.id] = {
                "vector": 0.0,
                "bm25": round(bm25_score / total_w, 4),
                "fts": round(p.w_fts * fts_hit / total_w, 4),
                "decay": round(p.w_decay * actual_decay / total_w, 4),
                "lane_boost": lane_boost,
                "layer": m_layer,
                "layer_multiplier": layer_multiplier,
                "final": round(score, 4),
                "decay_class": decay_class_name,
                "decay_multiplier": round(_age_multiplier(m), 4),
            }
            if m.id in _temporal_explain:
                breakdowns[m.id]["temporal"] = _temporal_explain[m.id]

    if as_of is None and not (time_from is not None and time_to is not None):
        scored = _apply_supersedes_order(scored, breakdowns, params=p, session=session)
    scored.sort(key=lambda x: x[0], reverse=True)
    results = []
    for s, m in scored[:top_k]:
        item = {
            "score": s,
            "memory": m.model_dump(mode="json"),
            "document": m.content,
            "layer": classify_memory_layer(m),
        }
        if explain:
            item["explain"] = breakdowns.get(m.id)
        results.append(item)
    _attach_wanbi_facts(
        results,
        query,
        session=session,
        principal=principal,
        as_of=as_of,
        allowed_lanes=lanes,
        memory_types=memory_types,
        lanes=lanes,
        domain=domain,
        shared_scope=shared_scope,
        namespace=namespace,
        time_from=time_from,
        time_to=time_to,
        as_of_recorded=as_of_recorded,
        params=p,
    )

    if trace:
        t4 = time.perf_counter()
        final_scores = [s for s, _ in scored[:top_k]]
        trace_steps.append(
            {
                "step": "fallback_fts",
                "elapsed_ms": round((t4 - t0) * 1000, 1),
                "candidate_count": len(results),
                "score_range": [round(min(final_scores), 3), round(max(final_scores), 3)]
                if final_scores
                else None,
            }
        )
        return results, trace_steps
    return results
