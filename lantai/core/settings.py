import logging
import os
import warnings
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

from pydantic_settings import BaseSettings, SettingsConfigDict

# 仓库根 = lantai/core/settings.py → core/ → lantai/ → 仓库根
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 数据根目录——优先显式配置 / 旧变量，其次探测已有用户库，最后回退源码根
    LANTAI_HOME: str = ""
    # 兼容旧配置：REMEMBRANCE_HOME 仍在 .env/环境变量时自动沿用（LANTAI_HOME 优先）
    REMEMBRANCE_HOME: str = ""

    HOST: str = "127.0.0.1"  # 默认只监听回环；非回环部署必须同时设置 API_KEY
    PORT: int = 8767
    LANTAI_RUN_SCHEDULER: bool = True
    DATABASE_URL: str = ""  # 为空时从 LANTAI_HOME 自动推导

    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    LLM_MODEL: str = "gpt-4o-mini"
    VISION_MODEL: str = ""
    MEDIA_DATA_URI_MAX_BYTES: int = (
        10 * 1024 * 1024
    )  # 目识截屏：data URI 解码后大小上限（10MB）  # 目识（vision）多模态模型；空 = 回退 LLM_MODEL
    EMBED_MODEL: str = "BAAI/bge-m3"

    # LLM 并发闸门（票据 .scratch/llm-concurrency-gate/01，上游 f0.3 同款）：
    # chat_json / vision_caption / embed 三通道共用一个进程级 BoundedSemaphore；
    # 等位超过 LLM_ACQUIRE_TIMEOUT 秒即放弃，不排队到死。
    LLM_MAX_CONCURRENCY: int = 4
    LLM_ACQUIRE_TIMEOUT: float = 30.0

    # LLM 出站时长预算（票 48）：SDK 默认 timeout=600s + max_retries=2 叠加
    # tenacity 3 连击 → 单次 chat_json 最坏 ≈90 分钟，挂起的上游占死 ingest
    # job 与许可并发闸。显式立法：单请求墙 LLM_TIMEOUT，SDK 层重试关闭
    # （应用层 tenacity 已有界——双层重试是乘法放大）；ingest 提取链另给
    # 单发预算 LLM_INGEST_TIMEOUT（预算模式一次机会即止，embed D-04 同范式）
    LLM_TIMEOUT: float = 120.0
    LLM_MAX_RETRIES: int = 0
    LLM_INGEST_TIMEOUT: float = 60.0

    # MCP 工具循环守卫（票据 .scratch/mcp-loop-guard/01，上游 f0.3++ LoopGuard 同款）：
    # 同一工具+参数指纹在 window_s 秒内失败 threshold 次 → 熔断 cooldown_s 秒，
    # 冷却结束放单个探针请求恢复。宿主 LLM 陷「调工具→失败→再调」死循环时的止损。
    MCP_LOOP_GUARD_ENABLED: bool = True
    MCP_LOOP_GUARD_THRESHOLD: int = 5
    MCP_LOOP_GUARD_WINDOW_S: float = 60.0
    MCP_LOOP_GUARD_COOLDOWN_S: float = 30.0

    INGEST_CRON_MINUTES: int = 60
    EVOLVE_CRON_MINUTES: int = 30
    # 演化自动应用阈值（L3 票 16）：候选提案置信度 ≥ 此值且无强冲突 → 自动
    # apply，否则进人工待审。命名对照 reflector 同类阈值 REFLECT_AUTO_APPLY_CONF
    # （其注释明写「与 evolve 自动应用阈值一致」）——原 0.7 硬编码迁入，默认不变。
    EVOLVE_AUTO_APPLY_CONF: float = 0.7
    FORGET_CRON_HOURS: int = 24

    GATE_MIN_EXTRACTOR_CONF: float = 0.55
    PROMOTE_SEMANTIC_MIN_SOURCES: int = 2
    PROCEDURAL_ROLLBACK_HOURS: int = 24
    WORKING_MEMORY_TTL_DAYS: int = 60

    # 候选可见队列（Ticket 02）：reject 进待审队列，超龄自动归档
    CANDIDATE_TTL_DAYS: int = 7
    # 沙汰：候选入队地板信噪门（ADR-0026）。低于此值的候选直接 rejected（不入待审队列）。
    # 校准为 0.15（闲聊 conf=0.0 与无效残片自动淘汰，不污染待审队列）。
    CANDIDATE_MIN_CONFIDENCE: float = 0.15

    # 对话写通道（Ticket 01）：分 lane 自动提取 vs 闲聊入队
    # 显式会话原文接收（ADR-0091）；不启用宿主采集或模型处理。
    FEATURE_CONVERSATION_CAPTURE: bool = False
    DIALOGUE_ENABLED: bool = True
    DIALOGUE_MIN_CHARS: int = 8
    # 对话通道专用提取置信度门槛：低于此值（含提取失败兜底 0.3）进待审队列
    DIALOGUE_MIN_EXTRACTOR_CONF: float = 0.55
    CANDIDATE_TTL_CRON_HOURS: int = 24

    # 回执缺失扫描（v0.68 票 10，ADR-0084 §2.6）：超龄 pending 置 missed 并抹原话。
    # 分钟级间隔——扫描只做状态转移与抹文（无 LLM/网络），高频廉价；取值范围 5–60，
    # 过小徒增空转、过大拉长 DLP 剩余暴露窗（原话在库时间）。
    RECEIPT_MISS_CRON_MINUTES: int = 10

    # Daily Digest（Ticket 03）：每日盘点报告 docs/memory-digest/YYYY-MM-DD.md
    DIGEST_ENABLED: bool = True
    # UTC 小时，分钟固定 55；默认仅在 UTC+8 对应本地 23:55，其他宿主须自行换算（票 84）。
    DIGEST_CRON_HOUR: int = 15
    DIGEST_OUTPUT_DIR: str = ""  # 为空时 = 数据目录 settings.data_home/docs/memory-digest（票 85）

    # Lane 分轨衰减：每类记忆的基础保留强度与重要性放大系数
    # base_s = 记忆半衰期（天），importance_boost = 重要性加权分数
    LANE_DECAY_PROFILES: dict = {
        "fact": {"base_s": 30, "importance_boost": 40},
        "rule": {"base_s": 60, "importance_boost": 30},
        "experience": {"base_s": 10, "importance_boost": 15},
        "preference": {"base_s": 15, "importance_boost": 20},
        "chat": {"base_s": 3, "importance_boost": 5},
        "general": {"base_s": 10, "importance_boost": 15},
        # 咀华（session distill，v022 票据 04）：慢衰减泳道——精华是「这一程
        # 最值得记住的」，忘得比普通事实快是荒谬的；也不用 preference 的
        # 永不衰减语义（每会话一条，久则淹没检索）
        "distill": {"base_s": 30, "importance_boost": 15},
    }
    # 检索时 lane 权重提升系数
    LANE_RETRIEVAL_BOOST: dict = {
        "fact": 1.3,
        "rule": 1.2,
        "experience": 1.0,
        "preference": 1.1,
        "chat": 0.7,
        "general": 1.0,
        "distill": 1.0,
    }
    # 默认 lane（修 P0: promoter.py AttributeError）
    DEFAULT_LANE: str = "general"
    # Raw Drawer 原文直存（P0-1）：verbatim 记忆默认 lane（零 LLM、直接写 MemoryItem）
    RAW_MEMORY_DEFAULT_LANE: str = "general"
    # Obsidian 双链 + 原文直存（Ticket 02）：verbatim 是否参与混合召回（默认否，专用通道可查）
    VERBATIM_IN_RECALL: bool = False

    # 冲突消解确定性层（P0-2）：互斥规则集——pair 内两项互斥，规则命中即确定性冲突
    CONFLICT_RULES_ENABLED: bool = True
    CONFLICT_MUTEX_RULES: list = [
        {"name": "status_switch", "pair": ["启用", "禁用"]},
        {"name": "toggle", "pair": ["已开启", "已关闭"]},
        {"name": "version_change", "pair": ["版本 1", "版本 2"]},
    ]
    # 反义词碰撞（ADR-0020）：jieba 词级互斥（子串匹配会误伤"开会"≠"不能缺席"）；
    # 词级 token 集合比较。默认只含多字词对（jieba 稳定成词）；单字否定对
    # （是/不是、会/不会、能/不能、有/没有、要/不要）因 jieba 并词（"我会"→一词）
    # 词级匹配不可靠，默认不启用，可在 settings 自行补充（宁 miss 不脏写）
    CONFLICT_ANTONYM_ENABLED: bool = True
    CONFLICT_ANTONYM_RULES: list = [
        {"name": "like_hate", "pair": ["喜欢", "讨厌"]},
        {"name": "support_oppose", "pair": ["支持", "反对"]},
        {"name": "agree_reject", "pair": ["同意", "拒绝"]},
        {"name": "allow_forbid", "pair": ["允许", "禁止"]},
        {"name": "online_offline", "pair": ["在线", "离线"]},
        {"name": "free_paid", "pair": ["免费", "付费"]},
        {"name": "public_private", "pair": ["公开", "私密"]},
        {"name": "start_stop", "pair": ["开始", "停止"]},
    ]
    # salience 冲突降权（ADR-0020）：确定性冲突命中低 salience 旧记忆 → 降权放行
    CONFLICT_SALIENCE_MIN_IMPORTANCE: float = 0.4  # importance 低于此值 = 弱记忆
    CONFLICT_SALIENCE_DEMOTE_STEP: float = 0.2  # 每次降权幅度（下限 0，Checkpoint 可回滚）
    # DD-03：冲突检测向量召回候选数（替代硬编码 [:10] 插入序抽查）
    CONFLICT_CHECK_TOP_K: int = 10
    # 探颐并陈（Surfacing Disagreement / ADR-0037）：认知上下文是否并陈未决冲突与上限
    COGNITION_CONFLICTS_SURFACING_ENABLED: bool = True
    COGNITION_CONFLICTS_MAX_IN_CONTEXT: int = 3
    # Verified sealed core blocks are opt-in; the complete slot (UTF-8 bytes)
    # uses a conservative token upper bound and never displaces recall items.
    CORE_PROFILE_INJECTION_ENABLED: bool = False
    CORE_PROFILE_MAX_TOKENS: int = 512
    CORE_PROFILE_NAMESPACE: str = ""

    # 新颖度判定参数（ADR-0002 零硬编码）
    GATE_NOVELTY_THRESHOLD: float = 0.15  # 语义高度重叠阈值
    GATE_NOVELTY_SAMPLE_SIZE: int = 50  # 新颖度计算最大样本数
    # 单字否定对候选探测（ADR-0024）：token 级子串命中 → 候选，交 LLM 裁决（不落硬规则）
    CONFLICT_NEGATION_ENABLED: bool = True
    CONFLICT_NEGATION_PAIRS: list = [
        {"name": "be_notbe", "pair": ["是", "不是"]},
        {"name": "can_cannot", "pair": ["会", "不会"]},
        {"name": "able_unable", "pair": ["能", "不能"]},
        {"name": "have_not", "pair": ["有", "没有"]},
        {"name": "want_not", "pair": ["要", "不要"]},
    ]

    # ── 司天（Sitian，后台运行监控面板，ADR-0044）──
    # 进程内请求遥测 + 运行指标聚合：内存环形缓冲为主，落库只采样慢请求/错误，
    # 避免每请求写 SQLite 造成写放大（ADR-0002 零硬编码：阈值全部可配）。
    MONITOR_ENABLED: bool = True  # 关闭后遥测中间件零开销直通
    MONITOR_REQUEST_BUFFER: int = 5000  # 进程内最近请求环形缓冲条数
    MONITOR_BUCKET_MINUTES: int = 720  # 分钟级聚合桶保留时长（12h 趋势）
    MONITOR_PERSIST_SLOW_MS: float = 800.0  # 超过此延迟的请求必落库（慢请求取证）
    MONITOR_PERSIST_SAMPLE: int = 20  # 正常请求落库采样率 1/N（0 = 只留错误与慢请求）
    MONITOR_RETENTION_DAYS: int = 7  # operation_logs 保留天数（每次落库顺带清理）
    MONITOR_FLUSH_SECONDS: float = 5.0  # 遥测批量落库间隔（秒）
    MONITOR_WINDOW_SECONDS: int = 900  # 监控面板默认统计窗口（15 分钟）
    MONITOR_SERIES_MINUTES: int = 60  # 趋势曲线默认跨度（分钟）
    MONITOR_EXCLUDE_PATHS: tuple = ("/ui/assets", "/favicon.ico")  # 静态资源不计入遥测
    # 告警阈值（司天告警规则，evaluate_alerts）
    MONITOR_ALERT_ERROR_RATE: float = 0.05  # 窗口内 5xx 比例
    MONITOR_ALERT_P95_MS: float = 3000.0  # 窗口内 p95 延迟（毫秒）
    MONITOR_ALERT_ZERO_RECALL_RATE: float = 0.35  # 零召回率（recall_report 窗口）
    MONITOR_ALERT_BACKLOG: int = 200  # 待审候选积压条数
    MONITOR_ALERT_DB_MB: float = 1024.0  # SQLite 主库体积（MB）
    MONITOR_WORKER_GRACE_FACTOR: float = 0.25  # worker 逾期宽限（周期的比例，与案牍同口径）
    MONITOR_WORKER_CRITICAL_FACTOR: float = 2.0  # 超过 N 个完整周期 = critical

    # 安全
    API_KEY: str = ""

    # Feature Flags (Core vs Ext)
    FEATURE_OBSIDIAN: bool = False
    FEATURE_WIKI: bool = True  # v0.7 已发布的分类树（挂载树/目录树依赖）；关闭则 404
    FEATURE_VISION: bool = False
    FEATURE_KAOGONG: bool = False
    KAOGONG_PAIRED_ACCEPTANCE_ENABLED: bool = False
    SKILL_SHADOW_REPORT_RETENTION_DAYS: int = 180  # terminal/orphan receipts only
    FEATURE_SCENES: bool = False
    FEATURE_TERMINAL: bool = True  # 认知终端是控制台核心视图（图谱/对话/笔削）；关闭则终端页全 404
    FEATURE_WORK_ITEMS: bool = True  # 案牍审阅是控制台主工作区；关闭则四个分区全 404
    FEATURE_CRYSTALS: bool = True  # v0.7 已发布的结晶 REST（案牍裁决依赖）；关闭则隐藏入口

    # Reranker 配置（硅基流 /v1/rerank）
    RERANKER_MODEL: str = "BAAI/bge-reranker-v2-m3"
    RERANKER_BASE_URL: str = "https://api.siliconflow.cn/v1"
    RERANKER_ENABLED: bool = True
    RERANKER_TIMEOUT: int = 30  # 秒
    RERANKER_RETRY_DELAY: float = 1.0  # 重试等待秒数
    RERANKER_CANDIDATE_MULTIPLIER: int = 2  # 混合检索返回候选数 = top_k * multiplier
    # 意图分类 → 候选集大小
    INTENT_CANDIDATE_SIZES: dict = {
        "fact_lookup": 10,
        "procedural": 15,
        "exploratory": 20,
    }
    DEFAULT_INTENT: str = "fact_lookup"
    # LightMem 两阶段检索：默认关闭，开启后允许一次有界的查询计划调用。
    LIGHTMEM_SEARCH_ENABLED: bool = False
    LIGHTMEM_MAX_HYPOTHESES: int = 3
    LIGHTMEM_QUERY_PLAN_TIMEOUT: float = 1.5
    LIGHTMEM_GRAPH_ENABLED: bool = False

    # 向量存储配置（默认 Chromadb 内嵌，无需外部依赖）
    VECTOR_STORE_TYPE: str = "chromadb"
    # 更漏（ADR-0048/票 09）：时效视图开关（默认全关 = 现行行为零漂移）
    TEMPORAL_CURRENT_STRICT: bool = (
        False  # 当前态收紧：已过 valid_to 退出（默认关，须独立票验证后再开）
    )
    TEMPORAL_ASOF_STRICT: bool = (
        False  # 作用域仅 as-of 视图：未命中剔除，但 event_time IS NULL/fuzzy 仍放行（I4）
    )
    TEMPORAL_FUZZY_PENALTY: float = (
        0.8  # as-of/时间窗激活时 fuzzy/unknown 的分数乘子（fail-closed 0~1）
    )
    # 磨勘（v0.29 · MCMA 建议项 4）：抽象层级选层检索配置
    HIERARCHICAL_LAYER_BOOST: float = 1.25  # 意图匹配目标层级的权重加成系数
    HIERARCHICAL_LAYER_DEFAULT: str = "auto"  # 默认检索模式：auto | all | h0 | h1 | h2
    CHROMADB_PATH: str = ""  # 为空时从 LANTAI_HOME 自动推导

    # 闸门配置
    GATE_CACHE_TTL: float = 15.0  # 热缓存秒数

    # Coalesce 潮波合并配置
    COALESCE_ENABLED: bool = False  # 默认 false 向后兼容
    LANE_COALESCE_PROFILES: dict = {
        "fact": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
        "rule": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
        "experience": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
        "preference": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
        "chat": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
        "general": {"idle_timeout": 4.0, "window": 12.0, "max_parts": 8, "max_chars": 2000},
    }

    # 遗忘配置
    ARCHIVE_DECAY_THRESHOLD: float = 0.01  # decay 低于此值自动 archived
    # 高重要度豁免下限（P0-B「阈值可配置」）：importance >= 此值的记忆不得被
    # 自动归档（衰减路与 TTL 路共用同一判据 `forgetting._decay_exempt`）。
    # 出厂 0.8 = 票 03 落地时写死的模块常量，提为配置后行为逐字不变。
    FORGET_IMPORTANCE_EXEMPTION_FLOOR: float = 0.8

    # 底本（session checkpoint，ADR-0021）：五段会话快照
    CHECKPOINT_MAX_SESSIONS: int = 5  # 保留最近 N 个会话的快照
    CHECKPOINT_STALENESS_DAYS: int = 30  # 快照超过此天数注入时标注陈旧
    CHECKPOINT_MIN_CONTENT: int = 3  # 块内容少于 3 字符不落（宁 miss 不脏写）
    CHECKPOINT_MAX_CONTENT: int = 600  # 块内容截断上限

    # 去重配置（校雠三态判定，ADR-0019 结构判别升级）
    # fastpath 路径：余弦 ≥ DEDUP_MERGE_THRESHOLD → merge（直书高频句型，真重复多，收紧到 0.90）
    DEDUP_MERGE_THRESHOLD: float = 0.90
    DEDUP_UPDATE_THRESHOLD: float = 0.65  # 余弦相似度 ≥ 此值 → update/中带
    # 提取路径预筛：余弦 ≥ 此值直接 merge（不提取、不结构判别；改写高位无值变更）
    DEDUP_PRESCREEN_MERGE: float = 0.95
    # 结构判类开关与锚点带（lantai/gate/relation.py）
    DEDUP_STRUCTURAL_ENABLED: bool = True
    DEDUP_STRUCTURAL_LLM_ENABLED: bool = True  # 中带 LLM 兜底（失败降级 insert）
    DEDUP_ANCHOR_HIGH: float = 0.6  # 锚点重合 ≥ 此值：有新增值 → update，无 → merge
    DEDUP_ANCHOR_LOW: float = 0.3  # 锚点重合 < 此值：有新增值 → insert
    # ADR-0023 实质新词扩展信号：旧锚点零丢失 + 新增实质词 ≥ 此值 → update 提案
    DEDUP_EXTRA_ANCHOR_LIMIT: int = 2

    # 探颐（ADR-0037 · v0.30）：主动探针与自然交互消歧机制开关
    ENABLE_PROACTIVE_PROBING: bool = True

    # 拾遗（ADR-0069 · N-02 治理，v0.63 票 02）：零召回补救的扫描安全限额。
    # 扫描超此预算（毫秒）即熔断，已收集候选按分截断返回并标注
    # scan_truncated（partial 语义）；拾遗本就 best-effort，宁 miss 不拖延——
    # 20k 条全表扫描实测 +0.9s，hook 预算 2s 直接爆。
    SHIYI_SCAN_BUDGET_MS: int = 800

    # Shell Hook 配置
    SHELL_HOOK_TIMEOUT: int = 2  # 秒
    SHELL_HOOK_DIALOGUE_TIMEOUT: float = 30.0  # 对话写入通道超时（秒，含 LLM 提取）
    SHELL_HOOK_TOP_K: int = 5
    SHELL_HOOK_MAX_INJECT_ITEMS: int = (
        5  # 磨勘（v0.29 · MCMA 建议项 6）：知识注入条目上限硬顶（4~5 条最优）
    )
    SHELL_HOOK_SCORE_THRESHOLD: float = 0.5  # 置信度下限（reranker 0–1 语义分通道阈值）
    SHELL_HOOK_SCORE_THRESHOLD_RRF: float = (
        0.15  # RRF 降级/非重排通道独立置信度下限（避免 0.5 将第 2 名后一刀切）
    )
    SHELL_HOOK_MIN_CHARS: int = 3
    # 钩子检索的属主身份（票 90，2026-11-24 真机验收实证）。**不自动猜**：
    # 空 = 维持旧行为（hybrid_search 收到 principal=None → 收敛成 user_id="default"）。
    # 真实库 265/276 条记忆的 user_id 是 "api_key"（HTTP 环境密钥的 admin 形态，
    # auth.py:149），钩子不传身份就一条都看不见——这是「检索通了但空转」的根因。
    # 由宿主/运维显式写成环境变量 LANTAI_HOOK_USER_ID（与设置同名）。
    LANTAI_HOOK_USER_ID: str = ""
    # 同属主的角色档：`admin` 才享有全表口径；默认 `user` 仍受归属过滤。
    LANTAI_HOOK_ROLE: str = "user"
    # 钩子检索是否纳入 verbatim（原文）记忆。**默认沿用全局**（False）。
    # 真实库实测：265/276 条业务记忆都是 verbatim 形态（历史 raw_add 直存原文），
    # 非 verbatim 的 11 条里全是 A/B 测试数据——不开这个开关，钩子在真实库上
    # 即使属主配好也召不回任何业务记忆。由宿主按「单用户本地 / 多人共享库」
    # 自行决定：单人本地开，共享库慎开（原文可能含他人内容）。
    LANTAI_HOOK_VERBATIM_IN_RECALL: bool | None = None
    # 召回预算（借鉴 TencentDB Agent Memory auto-recall）：单条记忆注入上限 +
    # 总字符预算，超预算截断并附工具指南；防大记忆撑爆上下文
    SHELL_HOOK_MAX_CHARS_PER_MEMORY: int = 200
    SHELL_HOOK_MAX_TOTAL_CHARS: int = 1500
    SHELL_HOOK_TOOLS_GUIDE: bool = True
    # 注入帧带时间（票据 .scratch/inject-frame-time/01，上游 f0.1 同款）：
    # 召回条目带不带事件时间、带到什么粒度，是使用者的偏好不是系统的判断——
    # day(默认,只到天)|minute(到分,区分同一天先后)|off。写错值回落 day。
    SHELL_HOOK_INJECT_DATE: str = "day"
    # 注入帧时间的显示时区（存储一律 UTC，只换算显示）：IANA 名 | UTC | local
    # （本机系统时区）| +08:00。默认北京时间——按 UTC 显示时，北京 0–8 点写的
    # 记忆会落到前一天。写错值回落 Asia/Shanghai。
    SHELL_HOOK_INJECT_TZ: str = "Asia/Shanghai"
    # 更正闸（记忆研究周报 2026-11-03 P0-2）：已被明确取代（superseded_by 非空）的旧值，
    # 新值也在本次注入里时不再注入；新值不在或问句在问「以前」时保留并加「已更正」
    # 标记。false = 旧行为（新旧并列、无标记）。只影响注入帧，库与 MCP search 不变。
    SHELL_HOOK_SUPERSEDED_GUARD: bool = True
    # 上下文卸载（借鉴 TencentDB Agent Memory offload_server/compact 窄版）：
    # 超长记忆全文落文件，上下文只注入摘要 + 路径；需要时经 MCP offload_read 取全文
    SHELL_HOOK_OFFLOAD_CHARS: int = 2000  # 记忆内容超过此长度 → 落文件 + 摘要注入
    # 为空时 = 数据目录 settings.data_home/docs/memory-offload（票 85）。
    OFFLOAD_OUTPUT_DIR: str = ""

    # 票06：BM25 关键词 CJK 3-gram 滑窗分词，OR 召回与 AND 确定性两路共用
    # （trigram 索引下 2 字词无法匹配，整句短语匹配不覆盖词中错字/词面重叠改写；
    # AND 路径默认开档下语义同步松化为「各 gram 全命中」，见现状整改票04）。
    # 默认开；关 = 旧整句短语语义（两路同退）
    FTS_BM25_GRAM_TOKENIZE: bool = True

    # 樊篱（P0 票03）：记忆正文注入提示前包 <memory_data> 数据围栏 + 「非指令」
    # 声明（OWASP LLM01 纵深防御）。默认开；关 = 行为退回无围栏（off 对照测试锚定）
    DATA_FENCE_ENABLED: bool = True

    # 獬豸（票据 .scratch/xiezhi-injection-guard/01，上游 f0.3++ injection_guard
    # 同款）：写入侧三层注入检测（原始特征 / NFKC 归一 / 重复行轰炸），命中
    # 整条拒不改写。默认开；关 = 行为退回无检测（off 对照测试锚定）。
    INJECTION_GUARD_ENABLED: bool = True

    # 守藏（ADR-0096，2026-11-24 每日建议）：写入来源信任分级。外部摄取
    # （RSS/arxiv 等第三方可写来源）里同时具备「命令式 + 外发动作 + 敏感对象」
    # 的条目**不拒**、转锦囊（pending_review）交人裁决；其余照常。
    # off = 行为退回无分级（全部按原路径入库，off 对照测试锚定）。
    # 三档信任口径见 lantai/security/trust_tier.py。
    SOURCE_TRUST_MODE: str = "enforce"

    # 密钥熔断(票 K 第一道闸):off=不检测;shadow=只记录不转待审;enforce=命中转待审
    # X-06（v0.63 票 02）：默认 shadow——enforce 会把「记住：我的 key 是
    # sk-...」这类正当密钥记忆强制挂起人工裁决（假阳性放大器）；shadow
    # 检测+记录+不阻断，与 hook 输出面防明文密钥断言一进一出互补。
    SECRET_GUARD_MODE: str = "shadow"
    # 写入前凭据脱敏默认关闭，保持 shadow 仅记录不改正文的既有契约。
    SECRET_GUARD_REDACT: bool = False

    # 勘合（票据 .scratch/kanhe-idempotency/01，上游 f0.3 `2b90cee` 同款）：
    # 潜移异步写入幂等回执的 done 态寿命（天）。accepted 租约（600s）是机制
    # 常量不在此列；自动指纹键只受租约约束，与此值无关。
    IDEMPOTENCY_TTL_DAYS: int = 7

    # 记忆 Wiki（借鉴 TencentDB Agent Memory LLM-Wiki）：场景/技能 → 持续维护的页面
    # docs/memory-wiki/{index.md, overview.md, pages/}；overview 综述 + [[wikilink]] 下钻
    WIKI_ENABLED: bool = True
    WIKI_OUTPUT_DIR: str = ""  # 为空时 = 数据目录 settings.data_home/docs/memory-wiki（票 85）
    WIKI_OVERVIEW_LLM: bool = True  # overview 优先 LLM 综述；失败/关闭 → 确定性综述
    WIKI_PAGE_MAX_MEMBERS: int = 50  # 场景页最多列出的成员数
    WIKI_MEMBER_CHARS: int = 120  # 成员摘要截断字符数
    WIKI_RELATED_TOP: int = 3  # 场景页"相关场景"数量（按质心余弦）

    # lane 级 ACL（借鉴 TencentDB Memory Hub Fixed Binding 窄版）：agent_id → lane 白名单；空 = 不启用
    AGENT_LANE_BINDINGS: dict[str, list[str]] = {}
    # 同袍联邦归属由部署端绑定，不采信调用者自报；键为 tenant|user|agent。
    AGENT_FEDERATION_BINDINGS: dict[str, str] = {}

    # 冷启动导入（借鉴腾讯 L0 会话记录 + v2.0.1 时间戳修正）：历史会话 JSONL 批量喂摄取链
    IMPORT_MAX_LINES: int = 5000  # 单次导入最大行数（防误喂超大文件）

    # scene 聚合层（ADR-0012，借鉴 TencentDB Agent Memory L2 场景层）
    SCENE_LAYER_ENABLED: bool = False  # 默认关：rebuild 后开启
    SCENE_CLUSTER_THRESHOLD: float = 0.78  # embedding 余弦相似度聚类阈值（越高簇越细）
    SCENE_REBUILD_LLM_NAMING: bool = True  # rebuild 时 LLM 批量命名/摘要；失败降级代表 key
    SHELL_HOOK_MAX_CHARS_PER_SCENE: int = 400  # 单个场景导航块预算
    SCENE_MAX_MEMBERS_SHOWN: int = 8  # 导航块最多列出的成员 key 数
    RECALL_MONITOR_WINDOW_DAYS: int = 7  # 零召回率监控默认窗口（天）
    # 观测面保留期（票 29，ADR-0002 零硬编码）：三条观测链此前只有 operation_logs
    # 有 MONITOR_RETENTION_DAYS prune，retrieval_event / llm_call_event 无界增长。
    # 不复用 MONITOR_RETENTION_DAYS（取证窗与观察窗语义不同源）；清扫运行时钳制
    # max(config, RECALL_MONITOR_WINDOW_DAYS)——TTL 短于观察窗会让 recall_report
    # 窗口计数静默失真（ADR-0027）。llm_call_event 的司天降级率窗 24h 低于任何
    # 天粒度 TTL，结构性满足，无需单独下限旋钮。
    RETRIEVAL_EVENT_RETENTION_DAYS: int = 30  # 检索事件保留天数（弱标注/评估数据面）
    LLM_CALL_EVENT_RETENTION_DAYS: int = 30  # LLM 外呼结局保留天数（司天降级率数据源）
    INGEST_EVENT_RETENTION_DAYS: int = (
        30  # Completed ingest outcomes; unresolved events are retained.
    )

    # SSRF 防护
    SSRF_ALLOWED_SCHEMES: tuple = ("http", "https")
    SSRF_MAX_REDIRECTS: int = 3
    SSRF_MAX_BYTES: int = 5 * 1024 * 1024  # 5MB
    RSS_TIMEOUT: int = 30

    # 备份恢复
    BACKUP_MANIFEST_VERSION: str = "0.3.3"

    # 混合检索权重（ADR-0008）
    RETRIEVAL_W_VECTOR: float = 0.6
    RETRIEVAL_W_BM25: float = 0.25
    RETRIEVAL_W_FTS: float = 0.05
    RETRIEVAL_W_DECAY: float = 0.1
    # supersedes 边感知排序（一年内档评测回归）：被取代旧值在新值同候选集时降权到新值之下
    SUPERSEDES_ORDERING_ENABLED: bool = True
    SUPERSEDES_DEMOTE_EPSILON: float = 1e-6  # 旧值压到新值之下的最小分差
    # ── v022 上游吸收（aiduMEI v21.2，见 .scratch/v022-upstream-v212-adopt/）──
    # 回声抑制（M2，ADR-0046 时间窗语义）：仅抑制本会话窗口期内新写入的回声；
    # 默认关。兰台 session 域检索本就按 session_id 圈定，旧「删光同 session」
    # 语义会清空会话内召回
    ECHO_SUPPRESS_ENABLED: bool = False
    ECHO_SUPPRESS_WINDOW_SECONDS: int = 900  # 回声窗口：只抑制窗口内本会话新写入
    # MMR 多样性（M4）：λ·相关 −(1−λ)·冗余，截断前去近义重复；默认关（零回归）
    MMR_ENABLED: bool = False
    MMR_LAMBDA: float = 0.7  # 0~1；越大越偏向相关性
    # 错误签名通道（M6）：查询含报错标识符时，正文精确命中同签名的候选加有界 bonus；0=关闭
    ERRSIG_BONUS: float = 0.10
    # episode credit 影子接线（票据 D，ADR-0056）：检索命中记忆的累计轨迹信用
    # 作为加权信号；默认 false——水源（dogfooding 回执）未解、样本不足不调权
    # （2026-09 报告 episode 影子纪律）。关闭时取数前短路，零额外查询开销。
    EPISODE_CREDIT_ENABLED: bool = False
    # 加权公式系数：score × (1 + EPISODE_CREDIT_WEIGHT × tanh(credit))，credit 有界
    # 压缩避免极端值主导排序；开启条件与回滚见 ADR-0056。
    EPISODE_CREDIT_WEIGHT: float = 0.1
    # 会话精华萃取（session distill）：最少带 session 写入数；精华泳道慢衰减
    DISTILL_MIN_MEMORIES: int = 3
    DISTILL_MAX_SOURCE: int = 24
    DISTILL_ENABLED: bool = True
    # autodream 蒸馏（一年内档提前）：后台记忆合成 → 待审提案（宁 miss 不脏写）
    AUTODREAM_ENABLED: bool = True
    AUTODREAM_MIN_CLUSTER: int = 2
    AUTODREAM_MAX_DAILY: int = 10
    AUTODREAM_MIN_CONFIDENCE: float = 0.5
    AUTODREAM_CRON_DAYS: int = 7  # 周期蒸馏间隔（Fog：7 天周期记忆蒸馏）
    # 沉潜过审（ADR-0050/票 07）：巩固产物过审开关（默认 off = 现行直写行为零漂移）
    CONSOLIDATION_AUDIT_MODE: str = (
        "off"  # off/shadow/enforce；非法值 fail-loud：拒绝执行巩固并 ERROR 留痕（宁停摆不静默直写）
    )
    CONSOLIDATION_SHADOW_MAX_DAYS: int = (
        7  # shadow 硬时限（天）：自 ConsolidationRun 首条 mode=shadow 留痕起算，超期拒绝执行巩固
    )
    CONSOLIDATION_REJECTED_COOLDOWN_DAYS: int = 30  # consolidation 提案被拒后冷却期（天）：抑制生成侧重复奏（每夜重新提纯是真实 LLM 成本），期满允许再奏
    CONSOLIDATION_AGGREGATE_MASTER_MIN_SOURCES: int = 3  # 聚合主记忆判定阈值：source_ids ≥ 此值即视为已聚合主记忆，跳过聚类防无限递归折叠（ADR-0002 零硬编码）
    CONSOLIDATION_MIN_CLUSTER_SIZE: int = (
        3  # 聚类下限：同关键词命中记忆数 ≥ 此值才成簇（ADR-0002 零硬编码，原硬编码 3）
    )
    # 沉潜调度（票 34）：与 digest/reflect 同形——cron 时刻 + ENABLED 开关。
    # 原 hour=19/minute=30 硬编码（注释自证「北京时间凌晨 03:30」——只对
    # 东八区宿主成立）破例 ADR-0002 零硬编码口径，此处收口；默认值即原
    # 硬编码，默认行为零变化。
    CONSOLIDATION_ENABLED: bool = True
    CONSOLIDATION_CRON_HOUR: int = 19  # UTC 小时（UTC 19:30 = 北京 03:30，夜梦沉淀窗口）
    CONSOLIDATION_CRON_MINUTE: int = 30
    CONSOLIDATION_PRUNE_THRESHOLD: float = (
        0.05  # 突触修剪阈值：decay_score < 此值即剪（ADR-0002 零硬编码，原硬编码 0.05）
    )
    # 技能结晶（v0.7，借鉴 aiduMEI SkillCrystallizer 窄版）
    CRYSTAL_ENABLED: bool = True
    CRYSTAL_MIN_CLUSTER: int = 3
    CRYSTAL_MAX_DAILY: int = 10
    FTS_RECALL_TOP_K: int = 20  # FTS 子串召回上限

    # API 端点 allowlist（审计 M7）：LLM/reranker 客户端只允许访问这些 host
    ALLOWED_API_HOSTS: list = ["api.openai.com", "api.siliconflow.cn"]
    # 精排独立密钥；为空时仅在两端点 hostname 相同才回退 OPENAI_API_KEY，否则跳过精排
    RERANKER_API_KEY: str = ""

    # 参数建议系统（论文驱动优化·辅助模式）——自身不可被论文建议修改
    PARAM_ADVICE_ENABLED: bool = True
    PARAM_ADVICE_CRON_MINUTES: int = 30  # advice worker 兜底调度间隔
    PARAM_ADVICE_MIN_PAPERS: int = 5  # 批量窗口：未处理论文数阈值
    PARAM_ADVICE_MAX_WAIT_DAYS: int = 7  # 批量窗口：最老论文最大等待天数
    PARAM_ADVICE_MAX_BATCH_SIZE: int = 10  # 单批最多论文数
    PARAM_ADVICE_MIN_CONFIDENCE: float = 0.85  # 建议置信度阈值
    PARAM_ADVICE_MAX_CHANGES: int = 6  # 单条建议最大变更数
    PARAM_ADVICE_MAX_RETRIES: int = 3  # 网络失败重试上限（论文级）
    PARAM_ADVICE_PROCESSING_STALE_MINUTES: int = 120  # 卡死 claim 恢复阈值
    PARAM_OVERRIDE_REFRESH_SECONDS: float = 5.0  # 跨进程参数刷新轮询间隔

    # 论文质量信号（可信度体系 L0，方向一）
    PAPER_SIGNAL_ENABLED: bool = True
    PAPER_SEASONED_DAYS: int = 60  # v1 预印本存活过初筛的天数阈值
    TIER_WEIGHT: dict = {"A": 1.00, "B": 0.97, "C": 0.93, "D": 0.00}
    QUORUM_BY_TIER: dict = {"A": 1, "B": 1, "C": 2}
    DELTA_BUDGET_FACTOR: dict = {"A": 1.0, "B": 0.7, "C": 0.5}
    OBSERVATION_DAYS_BY_TIER: dict = {"A": 3, "B": 5, "C": 7}
    # 论文时效（方向三）
    PAPER_STALE_WARN_MONTHS: int = 18
    PAPER_STALE_BLOCK_MONTHS: int = 36
    SUGGESTION_PENDING_TTL_DAYS: int = 30
    PARAM_OVERRIDE_REVIEW_DAYS: int = 90
    # 验证闭环（方向二）
    EVAL_QUERYSET_SIZE: int = 200
    EVAL_QUERYSET_WINDOW_DAYS: int = 90
    EVAL_QUERYSET_TTL_DAYS: int = 180
    EVAL_MIN_SAMPLES: int = 200
    EVAL_MIN_FEEDBACK_SAMPLES: int = 30
    EVAL_TOPK: int = 10
    OBSERVATION_MAX_DAYS: int = 21
    SHADOW_AUTO_ROLLBACK_ENABLED: bool = True
    MAX_ACTIVE_SHADOW_WINDOWS: int = 1
    SHADOW_OBSERVE_DAYS: int = 7  # 影子观察期（天）
    SHADOW_CHECK_INTERVAL_SECONDS: int = 3600  # 到期轮询间隔
    # 矛盾显式化（方向四）
    CONTRADICTION_QUORUM_BUMP: int = 1
    # 验证回流（方向五）
    PENALTY_FAIL_STREAK: int = 2
    PENALTY_FAIL_RATE: float = 0.5
    PENALTY_MIN_SAMPLES: int = 3
    PENALTY_TTL_DAYS: int = 180

    # ── Reflection 反思/蒸馏（spec: docs/plans/reflection-module-spec.md）──
    REFLECT_ENABLED: bool = (
        True  # 观察期开启（2026-08-11 起；8/15 校准数据不足，延长观察至有 7 个完整运行日）
    )
    REFLECT_CRON_HOUR: int = 22  # UTC 小时，分钟为 scheduler._REFLECT_CRON_MINUTE；与日报独立配置
    REFLECT_MAX_BATCH: int = 20  # 单次蒸馏候选上限（LLM 成本防护）
    # 察窗：观察期滑动窗口口径（ADR-0027）。从连续改为窗口内计数。
    # 消费面（票 34 现状核对）：①scripts/reflect_observation_status.py
    # --check（发布准备工具，standalone sqlite3 直读）；②reflect_worker
    # 每次 scheduled 运行前真评察窗并在回执/日志透出（未毕业不跳过——
    # 合格运行日由运行本身产生，自闸即死锁）。ADR-0027 影响段曾承诺
    # release_check 接线，从未落地（实施现状见该 ADR 增补段）。
    REFLECT_OBSERVATION_WINDOW_DAYS: int = 14  # 滑动窗口大小（天）
    REFLECT_OBSERVATION_REQUIRED_RUNS: int = 7  # 窗口内合格运行天数门槛
    REFLECT_IMPORTANCE_POOL: float = (
        5.0  # 水位触发阈值（dry-run 推荐值维持；校准报告 2026-08-15：样本不足不下调）
    )
    REFLECT_IMPORTANCE_WINDOW_DAYS: int = 7  # 水位窗口（近似「自上次反思以来」，零新表）
    # 反思过审收口（ADR-0050/票 07 决策 7a）：反思产物自动应用总开关。
    # 默认 False＝反思提案一律进 pending 待人工裁决（与沉潜/autodream 同轨：后台合成产物
    # 不自动生效）；置 True 恢复「高置信 + rejecter risk=low 自动 apply」既有通道。
    REFLECT_AUTO_APPLY: bool = False
    REFLECT_AUTO_APPLY_CONF: float = (
        0.7  # 与 evolve 自动应用阈值一致（仅 REFLECT_AUTO_APPLY=True 时生效）
    )
    REFLECT_MIN_CONFIDENCE: float = 0.5  # 低于此置信的提案不落库（维持）
    REFLECT_MIN_USE_COUNT: int = 3  # R4 低帮助率规则
    REFLECT_LOW_HELPFUL_RATIO: float = 0.3  # R4 低帮助率规则
    REFLECT_STALE_AGE_DAYS: int = 30  # R5 低价值陈旧规则
    REFLECT_STALE_IMPORTANCE: float = 0.4  # R5 低价值陈旧规则
    REFLECT_STALE_SCAN_ENABLED: bool = False  # R4/R5 默认关（误报风险，保守起步）

    # digest 反思置信桶（回填校准报告区间；ADR-0002 零硬编码，见 docs/memory-quality/reflect-calibration-2026-08-11.md）
    # 桶为半开区间 [lo, hi)；最大 hi 桶按闭区间右端收边界值（conf == max(hi)）——
    # 归位判定跟数值走、不挂标签字面量，改名/调阈值后不漂移（票 86）。
    # 不落任何半开区间的置信（< 最小 lo、> 最大 hi，含自定义桶间的缝隙）落
    # DIGEST_CONF_FALLBACK_LABEL 兜底桶：标签与桶定义同源声明，消费侧不得裸写字面量。
    DIGEST_CONF_BUCKETS: list[tuple] = [
        ("0.5-0.6", 0.5, 0.6),
        ("0.6-0.7", 0.6, 0.7),
        ("0.7-0.8", 0.7, 0.8),
        ("0.8-0.9", 0.8, 0.9),
        ("0.9-1.0", 0.9, 1.0),
    ]
    DIGEST_CONF_FALLBACK_LABEL: str = "其他"

    @property
    def data_home(self) -> Path:
        """数据根目录单一真源（票 85）：LANTAI_HOME 优先，未设回 _REPO_ROOT。

        与 model_post_init 对 DATABASE_URL/CHROMADB_PATH 的既有推导同语义
        （editable/仓库形态行为零变化）。digest/offload/wiki 三个文档写面的
        默认输出目录统一挂这里——此前各自用 ``Path(__file__)`` 推导安装前缀，
        wheel/容器形态（site-packages root 只读 + 非 root appuser）下写报告
        PermissionError。db/chroma 已走 LANTAI_HOME（容器里即 /data），写面
        不该是例外。
        """
        return Path(self.LANTAI_HOME) if self.LANTAI_HOME else _REPO_ROOT

    def model_post_init(self, __context):
        """目录优先级：显式新变量、旧变量、已有用户库、源码根；显式存储路径不覆盖。"""
        if not self.LANTAI_HOME and self.REMEMBRANCE_HOME:
            self.LANTAI_HOME = self.REMEMBRANCE_HOME
        if not self.LANTAI_HOME:
            # 动态自适应探测用户持久数据目录（去死路径，票据 06）
            import sys

            user_data = (
                Path.home() / "AppData" / "Local" / "remembrance-data"
                if sys.platform == "win32"
                else Path.home() / ".remembrance-data"
            )
            if user_data.is_dir() and (user_data / "remembrance.db").is_file():
                self.LANTAI_HOME = str(user_data)

        home = self.data_home
        if not self.DATABASE_URL:
            self.DATABASE_URL = f"sqlite:///{home / 'remembrance.db'}"
        if not self.CHROMADB_PATH:
            self.CHROMADB_PATH = str(home / ".chromadb")

    def validate_config(self):
        """轻量校验——只 warn 不 crash。"""
        if not self.OPENAI_API_KEY:
            warnings.warn("OPENAI_API_KEY not set — LLM features will fail", stacklevel=2)
        reranker_key = self.RERANKER_API_KEY
        if self.RERANKER_ENABLED and not reranker_key:
            # 与 rerank 的凭据选择一致；这里只诊断，不连接服务或改变配置。
            # 错误 URL 也保持「只告警、不抛异常」；出站合法性仍由客户端校验。
            try:
                reranker_host = urlparse(self.RERANKER_BASE_URL).hostname
                llm_host = urlparse(self.OPENAI_BASE_URL).hostname
                if reranker_host and reranker_host == llm_host:
                    reranker_key = self.OPENAI_API_KEY
            except ValueError:
                pass
        if self.RERANKER_ENABLED and not reranker_key:
            warnings.warn(
                "Reranker enabled but no usable API key — set RERANKER_API_KEY "
                "or use the same host as OPENAI_BASE_URL; will fall back to no rerank",
                stacklevel=2,
            )
        if not self.API_KEY:
            logger.warning("API_KEY 为空：API 将以无鉴权模式运行（仅建议本机开发）")
        if not (os.environ.get("REMEMBRANCE_ENTITY_KEYWORDS") or os.environ.get("ENTITY_KEYWORDS")):
            logger.warning(
                "REMEMBRANCE_ENTITY_KEYWORDS 未配置：闸门仅识别通用自指模式，专有名词查询可能零召回"
            )


settings = Settings()
