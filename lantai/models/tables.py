from enum import StrEnum


class CognitiveRole(StrEnum):
    OBSERVATION = "observation"
    EXPERIENCE = "experience"
    BELIEF = "belief"
    RULE = "rule"
    PRINCIPLE = "principle"
    SKILL = "skill"


class LifecycleStatus(StrEnum):
    """知识生命周期状态（v0.4）。

    与 MemoryItem.status（active/candidate/archived）正交：
    - status 描述记忆的管道状态（是否通过闸门、是否归档）
    - lifecycle_status 描述知识本身的认识论状态（是否被取代、是否已退役）

    转移规则：
    Active → Weakened（confidence 跌破 WEAKENED_THRESHOLD=0.5）
    Active/Weakened → Superseded（被更强 Belief/Rule 显式取代）
    Weakened/Superseded → Retired（TTL 超期或 decay_score 极低）
    candidate → Active（经 EvolutionEngine 晋升，promotion_trace 非空）
    """

    ACTIVE = "active"
    WEAKENED = "weakened"  # confidence 下降到 [0.3, 0.5)，仍参与检索但权重降低
    SUPERSEDED = "superseded"  # 被更新版本或更强 Rule 取代，退出检索
    RETIRED = "retired"  # 超过 TTL 且 decay_score 极低，等同于 archived


from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, UniqueConstraint, text
from sqlmodel import JSON, Column, Field, SQLModel

from lantai.core.time import utcnow


class RawDocument(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    source_type: str
    source_id: str
    url: str
    title: str
    authors: list = Field(default_factory=list, sa_column=Column(JSON))
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=utcnow)
    lang: str = "en"
    content_hash: str = Field(index=True, unique=True)
    content: str = ""
    meta: dict = Field(default_factory=dict, sa_column=Column(JSON))


class DocumentChunk(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    document_id: str = Field(index=True)
    chunk_index: int
    text: str
    token_count: int = 0
    embedding: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class MemoryCandidate(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    federation_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    document_id: str = Field(index=True)
    topic: list = Field(default_factory=list, sa_column=Column(JSON))
    summary: str = ""
    claims: list = Field(default_factory=list, sa_column=Column(JSON))
    methods: list = Field(default_factory=list, sa_column=Column(JSON))
    constraints: list = Field(default_factory=list, sa_column=Column(JSON))
    actions: list = Field(default_factory=list, sa_column=Column(JSON))
    contradictions: list = Field(default_factory=list, sa_column=Column(JSON))
    extractor_confidence: float = 0.0
    provenance: dict = Field(
        default_factory=dict, sa_column=Column(JSON)
    )  # 提取来源（prompt/model/时间，借鉴腾讯 provenance）
    role: CognitiveRole = Field(default=CognitiveRole.OBSERVATION, index=True)
    lane: str = Field(default="general")  # 分轨：从 AddMemoryReq 传入
    domain: str = Field(default="user", index=True)
    shared_scope: str = Field(
        default="private", index=True
    )  # 同袍（ADR-0058）：private / swarm_shared
    status: str = "new"
    review_due_at: datetime | None = None  # 待审队列 TTL 截止（Ticket 02）
    deferred_at: datetime | None = None
    previous_review_due_at: datetime | None = None
    defer_count: int = 0
    defer_reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class MemoryItem(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    federation_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    memory_type: str = Field(default="text", index=True)
    namespace: str = Field(index=True, default="default")
    key: str | None = Field(default="", index=True)
    content: str
    structure: dict = Field(default_factory=dict, sa_column=Column(JSON))
    provenance: dict = Field(
        default_factory=dict, sa_column=Column(JSON)
    )  # 提取来源（prompt/model/时间，可溯源）
    tags: list = Field(default_factory=list, sa_column=Column(JSON))
    scene_id: str | None = Field(default=None, index=True)  # 场景聚合归属（ADR-0012）
    tree_path: str | None = Field(
        default=None, index=True
    )  # 分类树挂载路径（v0.7，借鉴 TreeMemory）
    confidence: float = 0.5
    reason: str = ""
    importance: float = 0.5
    tier: str = "working"
    role: CognitiveRole = Field(default=CognitiveRole.OBSERVATION, index=True)
    lane: str = Field(
        default="general", index=True
    )  # 分轨：fact/rule/experience/preference/chat/general
    domain: str = Field(
        default="user", index=True
    )  # 辨域（ADR-0034）：user/session/agent 三维硬隔离
    shared_scope: str = Field(
        default="private", index=True
    )  # 同袍（ADR-0058）：private（私有工作区）/ swarm_shared（公共知识殿堂）
    source_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    version: int = 1
    status: str = "active"
    last_used_at: datetime | None = None
    use_count: int = 0  # 显式反馈次数（reflector.record_feedback）；考功/三省的输入
    helpful_count: int = 0
    # 宿主注入回执次数（Hermes 每轮注入都回执）：只喂遗忘保活，不进考功/三省——
    # 注入不等于「有用」，混进 use_count 会让考功把天天在用的记忆判成高频低效
    # （巡检 2026-11-03 P0，迁移 v37）。
    injection_count: int = 0
    decay_score: float = 1.0
    decay_class: str = "episodic"  # procedural(永不衰减)/semantic(慢)/episodic(快)；与 tier 正交
    # 更漏（ADR-0048）双时间轴：事件轴回答「现实何时发生/何时为真」，
    # 事务轴 created_at/updated_at 回答「兰台何时知道」；两轴互不回写。
    event_time: datetime | None = Field(
        default=None, index=True
    )  # 事件发生/状态起始时刻；NULL=未提取到（宁 miss 不猜）
    event_time_precision: str = Field(
        default=""
    )  # event_time 释读精度：year/month/day/hour/minute/second/fuzzy；非空 ⇔ event_time 非空
    valid_from: datetime | None = Field(
        default=None, index=True
    )  # 主张有效期起点。语义必填（服务层写入点显式 valid_from=utcnow() + 迁移 v21 回填
    # created_at；列物理可空——SQLite 无法对既有列补 NOT NULL）。**列默认 None（票
    # `.scratch/v0.64-next-window-2026-11/08`）**：SQLModel 0.0.42 的 default_factory
    # 会在 flush 时把显式 None 改写为 utcnow——「vf=NULL=开端开放」在写入路径无法表达，
    # 「NULL=未知」与「utcnow=落库时刻」数据层不可区分（e2/jigu/readpath 三处测试被迫
    # SQL 补 NULL 续命）。default=None 后显式 None 保真；评测种子（e2/forgetting）靠
    # 它表达开区间语义，产品写入点则显式传 utcnow。
    valid_to: datetime | None = Field(
        default=None, index=True
    )  # 主张有效期终点；NULL=未失效（即 Zep invalid_at IS NULL 的当前态语义）
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    promotion_trace: dict = Field(
        default_factory=dict, sa_column=Column(JSON)
    )  # 晋升追踪（v0.3）：每次知识晋升的分项评分快照，回答「为什么被晋升为 BELIEF/RULE/PRINCIPLE」

    # Knowledge Lifecycle（v0.4）：与 status 正交，描述知识本身的认识论状态
    lifecycle_status: str = Field(
        default=LifecycleStatus.ACTIVE,
        index=True,
    )  # "active" / "weakened" / "superseded" / "retired"（LifecycleStatus 枚举）
    superseded_by: str | None = Field(
        default=None, index=True
    )  # 指向取代本记忆的 MemoryItem.id（当 lifecycle_status="superseded" 时非空）
    weakened_at: datetime | None = None  # 首次跌破 confidence 阈值的时间
    superseded_at: datetime | None = None  # 被取代的时间
    retired_at: datetime | None = None  # 正式退役的时间

    # 票 24 子项 2：内容键部分唯一索引——add_raw_memory / create_skill 的
    # 去重是「SELECT(key=sha256) → embed（网络往返）→ INSERT」，并发同文两路
    # 都判重落空即双行 + 双份向量/FTS。索引口径与去重 SELECT 逐字对齐：
    # (memory_type, key, user_id) 且仅约束 key 非空的 active 行——default=""
    # 的无键行与 NULL 属主老行（真实库 391 条 verbatim 全 NULL）不受约束
    # （SQLite 复合键含 NULL 互异），归档/撤回行不挡同文重存。
    __table_args__ = (
        Index(
            "uq_memoryitem_type_key_user_active",
            "memory_type",
            "key",
            "user_id",
            unique=True,
            sqlite_where=text("key != '' AND status = 'active'"),
        ),
    )


class MemoryScene(SQLModel, table=True):
    """场景聚合（ADR-0012，借鉴 TencentDB Agent Memory L2 场景层）。

    一组相关记忆的导航实体：name/summary 供导航注入，heat = 成员 use_count 求和
    （零写放大，重建时重算），渐进式披露时先给导航、需要详情再下钻。
    """

    id: str = Field(primary_key=True)
    name: str = Field(index=True)
    summary: str = ""
    heat: int = 0
    member_count: int = 0
    centroid: list = Field(
        default_factory=list, sa_column=Column(JSON)
    )  # 场景质心（增量聚类：rebuild/assign 落库）

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Evidence(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)

    evidence_type: str
    source_memory_id: str | None = Field(default=None, index=True)

    content: str
    reliability: float = 0.5
    independence: float = 1.0

    observed_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)

    provenance: dict = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "active"


class CognitivePattern(SQLModel, table=True):
    id: str = Field(primary_key=True)

    pattern_type: str
    description: str

    source_ids: list = Field(default_factory=list, sa_column=Column(JSON))

    occurrence_count: int = 0
    independent_source_count: int = 0

    confidence: float = 0.0
    novelty: float = 0.0

    status: str = "candidate"

    # 幂等去重自然键（票 .scratch/review-fixes-2026-10/02）：聚类核心实词签名的
    # sha256 前 16 位；同键已存在则不再插行（每晚反思对同一输入零新增）。
    # 迁移链 v29 之前的存量行为 NULL，NULL 不参与匹配（宁 miss 不脏写）。
    # 票 68：升 unique——check-then-act 并发双行的 schema 兜底（应用层
    # IntegrityError 回退更新 last_seen；存量库由迁移 v42 先去重再建唯一索引）。
    dedup_key: str | None = Field(default=None, index=True, unique=True)

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class FailureRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)

    # 归属（票 61）：失败记录此前无归属列——三读面（润物摘要/反省/心斋
    # 切面）全库裸拉，他人教训被物化为本人 Belief。nullable 保存量兼容：
    # 迁移前旧行归属 NULL（回填口径属 ready-for-human 决策点，票面回执列明），
    # 读侧 OR IS NULL 口径下人人可读（同票 57 家族「NULL 是未记录不是属于
    # 所有人」的既有兼容口径）。
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)

    task: str
    action: str
    expected: str
    actual: str

    cause: str = ""
    lesson: str = ""

    severity: float = 0.5
    recurrence_count: int = 1

    source_ids: list = Field(default_factory=list, sa_column=Column(JSON))

    created_at: datetime = Field(default_factory=utcnow)


class ActionOutcome(SQLModel, table=True):
    id: str = Field(primary_key=True)

    task_id: str
    action_type: str

    action_summary: str

    success: bool
    score: float = 0.0

    side_effects: list = Field(default_factory=list, sa_column=Column(JSON))
    feedback: dict = Field(default_factory=dict, sa_column=Column(JSON))

    created_at: datetime = Field(default_factory=utcnow)


# 格物（v0.31）：因果拓扑与事件溯源关系集合
CAUSAL_RELATIONS = frozenset({"causes", "triggered_by", "leads_to"})


class MemoryEdge(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    source_memory_id: str = Field(index=True)
    target_memory_id: str = Field(index=True)
    relation: (
        str  # supports / contradicts / refines / supersedes / causes / triggered_by / leads_to
    )
    confidence: float = 0.5
    reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class MemoryNode(SQLModel, table=True):
    """记忆分类树节点（v0.7，借鉴 aiduMEI TreeMemory 窄版）。

    显式父子层级 + node_path 唯一路径（/projects/release），depth 前缀查询；
    记忆经 memoryitem.tree_path 挂载（显式 assign，不靠名字匹配）。
    """

    id: str = Field(primary_key=True)
    parent_id: str | None = Field(default=None, index=True)
    name: str = Field(index=True)
    node_path: str = Field(index=True, unique=True)
    depth: int = 0
    description: str = ""
    namespace: str = Field(index=True, default="default")
    created_at: datetime = Field(default_factory=utcnow)
    # 归属四元组（票 .scratch/readside-gaps/08）：此前一个归属列都没有，
    # 而 /tree、/tree/subtree 一个身份都不取——A 能读到整棵树的节点描述
    # （自由文本）与每节点挂载计数。session_id 不加：节点是跨会话共享的
    # 分类结构，按 session 归属会让每次新会话都看不到自己建的节点。
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None)


class SkillCrystal(SQLModel, table=True):
    """技能结晶候选项（v0.7，借鉴 aiduMEI SkillCrystallizer 窄版。

    Mímir 铁律：LLM 只能建议不能直接 commit——检测只产 candidate，人工审核
    （decide approve 必须带 steps）后才落成 Skill 资产；宁 miss 不脏写。

    归属（票 .scratch/readside-gaps/11）：`procedure` / `trigger_rule` 是从
    记忆里蒸馏出的操作流程，`GET /crystals` 原本一个身份都不取、全文可读。
    真实库 skillcrystal 5 行；迁移见 `migrations_v022.apply_v022_migrations`。
    """

    __table_args__ = (
        Index(
            "uq_skillcrystal_scope_name",
            text("coalesce(tenant_id, '')"),
            text("coalesce(federation_id, '')"),
            text("coalesce(user_id, '')"),
            text("coalesce(agent_id, '')"),
            text("coalesce(shared_scope, 'private')"),
            "skill_name",
            unique=True,
        ),
    )

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    federation_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    skill_name: str = Field(index=True)
    trigger_rule: str = ""
    procedure: str = ""
    source_lanes: list = Field(default_factory=list, sa_column=Column(JSON))
    sample_keys: list = Field(default_factory=list, sa_column=Column(JSON))
    hit_count: int = 1
    candidate_count: int = 0
    success_count: int = 0  # 验证成功次数（同袍 ADR-0058）
    source_agent_id: str | None = Field(default=None, index=True)  # 贡献者 Agent（同袍 ADR-0058）
    replica_agent_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    failure_count: int = 0
    shadow_state: str = Field(default="candidate", index=True)
    last_evaluated_at: datetime | None = None
    shared_scope: str = Field(
        default="private", index=True
    )  # 同袍（ADR-0058）：private（私有结晶）/ swarm_shared（公共殿堂结晶）
    status: str = "candidate"  # candidate | approved | archived | promoted
    decision_reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SkillPromotionAudit(SQLModel, table=True):
    """同袍技能结晶晋升审核流痕。"""

    id: str = Field(primary_key=True)
    crystal_id: str = Field(index=True)
    tenant_id: str | None = Field(default=None, index=True)
    federation_id: str | None = Field(default=None, index=True)
    evaluator: str = "system:kaogong"
    success_count_at_eval: int = 0
    cross_agent_count: int = 0
    verification_hash: str = ""
    decision: str = Field(index=True)  # promoted | approved | rejected | deferred
    decision_reason: str = ""
    promoted_memory_id: str | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class SkillShadowReport(SQLModel, table=True):
    """A shadow execution receipt bound to the observed procedure version."""

    id: str = Field(primary_key=True)
    crystal_id: str = Field(index=True)
    tenant_id: str | None = None
    federation_id: str | None = None
    evaluator: str
    verification_hash: str
    decision: str
    created_at: datetime = Field(default_factory=utcnow)


class SwarmKnowledgeEvent(SQLModel, table=True):
    """公共典籍变更序号，用于 Agent 按游标增量同步。"""

    __tablename__ = "swarm_knowledge_event"

    id: int | None = Field(default=None, primary_key=True)
    memory_id: str = Field(index=True)
    tenant_id: str | None = Field(default=None, index=True)
    federation_id: str = Field(index=True)
    event_type: str = "published"
    created_at: datetime = Field(default_factory=utcnow, index=True)


class CoreMemoryBlock(SQLModel, table=True):
    """核心记忆持久块（identity/task/policy）。

    归属四元组（票 .scratch/ownership-gaps/04）：此前本表**一个归属列都没有**，
    `/core-memory` 又不带身份，于是 A 写的 policy 块任意登录用户一读就到。
    列由迁移 v25 补；老行留 NULL（「未记录」的事实状态，宁 miss 不脏写），
    读侧对 NULL 属主按调用方身份收窄——见 get_core_memory 的口径说明。

    票 23：`(block, namespace, user_id)` 唯一约束——并发首写按「SELECT 判空
    → INSERT」曾双插平行行（红测 F5a）；迁移 v38 建同名唯一索引，NULL 属主
    老行不参与（SQLite UNIQUE 对 NULL 视为互异）。
    """

    __table_args__ = (
        UniqueConstraint("block", "namespace", "user_id", name="uq_corememoryblock_block_ns_user"),
    )

    id: str = Field(primary_key=True)
    block: str = Field(index=True)
    namespace: str = Field(index=True, default="default")
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    content: str = ""
    version: int = 1
    updated_at: datetime = Field(default_factory=utcnow)


class MemoryProposal(SQLModel, table=True):
    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    proposal_type: str
    target_memory_id: str | None = None
    candidate_id: str | None = None
    evidence_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    reason: str = ""
    proposed_patch: dict = Field(default_factory=dict, sa_column=Column(JSON))
    confidence: float = 0.0
    conflict_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    status: str = "pending"
    decided_by: str = "auto"
    decision_reason: str = ""  # 裁决原因（用户/自动拒绝理由，反馈回路与回填校准输入）
    provenance: dict = Field(
        default_factory=dict, sa_column=Column(JSON)
    )  # 继承候选提取来源（可溯源）
    created_at: datetime = Field(default_factory=utcnow)
    applied_at: datetime | None = None
    # 裁决时刻（ADR-0053）：人/系统做出 approve/reject 决定的时刻，与 applied_at（apply
    # 执行时刻）正交。nullable 无默认、老行不回填——NULL 是「未记录」的事实状态，
    # 宁 miss 不猜（拿 created_at 冒充 decided_at 会让冷却期起算点悄悄失真）。
    decided_at: datetime | None = None


class ConflictEvent(SQLModel, table=True):
    """冲突消解确定性层账本（P0-2）：规则命中即落账，可溯源、可裁决。"""

    id: str = Field(primary_key=True)
    memory_id: str = Field(index=True)  # 被判定冲突的既有记忆
    incoming_ref: str = ""  # 触发源：候选 summary / 待写入文本摘要
    rule_name: str = ""
    kind: str = "mutex"  # mutex（互斥规则） / override（属性覆盖，预留）
    detail: dict = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "open"  # open / resolved / dismissed
    resolved_by: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: datetime | None = None


class MemoryCheckpoint(SQLModel, table=True):
    id: str = Field(primary_key=True)
    memory_id: str = Field(index=True)
    version: int
    before: dict = Field(default_factory=dict, sa_column=Column(JSON))
    after: dict = Field(default_factory=dict, sa_column=Column(JSON))
    proposal_id: str | None = None
    trigger: str = "manual"
    created_at: datetime = Field(default_factory=utcnow)


class EpisodeRecord(SQLModel, table=True):
    """轨迹级奖励（v022 吸收票据 06）：一次会话多步检索-使用的成败登记。

    最小切片：只登记不接权重——察窗攒够数据再决定是否进入检索打分。"""

    __tablename__ = "episode_record"

    id: str = Field(primary_key=True)
    user_id: str | None = Field(default=None, index=True)
    session_id: str = Field(index=True)
    outcome: str = "neutral"  # success / failure / neutral
    step_count: int = 0
    created_at: datetime = Field(default_factory=utcnow, index=True)


class EpisodeStep(SQLModel, table=True):
    """轨迹内单步：被召回的记忆 + 位置信用权重（越靠近结果越重）。"""

    __tablename__ = "episode_step"

    id: str = Field(primary_key=True)
    episode_id: str = Field(index=True)
    position: int = 0  # 1 = 最早
    memory_id: str = Field(default="", index=True)
    rank: int | None = None  # 该步检索结果中的名次（可选）
    credit: float = 0.0  # w_i（和恒为 1，本步分得）
    created_at: datetime = Field(default_factory=utcnow)


class MemoryUsageFeedback(SQLModel, table=True):
    id: str = Field(primary_key=True)
    memory_id: str = Field(index=True)
    query: str = ""
    session_id: str = ""
    used: bool = True
    helped: bool = False
    user_accepted: bool = False
    hallucination_risk: float = 0.0
    score_delta: float = 0.0
    created_at: datetime = Field(default_factory=utcnow)


class Source(SQLModel, table=True):
    """外部来源（http/rss/obsidian 等）。

    归属（票 .scratch/readside-gaps/10）：`config` 是 JSON 列，按设计放的
    就是 http header、token、api key 这类连接凭证——`GET /sources`
    原本一个身份都不取、原样回显。真实库 source 0 行；
    迁移见 `migrations_v022.apply_v022_migrations`。
    """

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    kind: str
    config: dict = Field(default_factory=dict, sa_column=Column(JSON))
    enabled: bool = True
    trust_score: float = 0.7
    last_fetched_at: datetime | None = None


class IngestJob(SQLModel, table=True):
    id: str = Field(primary_key=True)
    source_id: str
    status: str = "pending"
    stats: dict = Field(default_factory=dict, sa_column=Column(JSON))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str = ""


# ---------------------------------------------------------------- 参数建议（论文驱动优化）


class ParamAdviceRun(SQLModel, table=True):
    """一次 LLM 建议生成运行。"""

    __tablename__ = "param_advice_run"

    id: str = Field(primary_key=True)
    status: str = "processing"  # processing|suggested|abstained|failed
    source_document_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    base_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    base_snapshot_hash: str = ""
    registry_version: str = ""
    llm_output: dict | None = Field(default=None, sa_column=Column(JSON))
    error_code: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None


class ParamAdvicePaper(SQLModel, table=True):
    """论文入队状态机：new|processing|retry|consumed|dead。"""

    __tablename__ = "param_advice_paper"

    id: str = Field(primary_key=True)
    raw_document_id: str = Field(index=True, unique=True, foreign_key="rawdocument.id")
    state: str = Field(default="new", index=True)
    attempt_count: int = 0
    run_id: str | None = Field(default=None, index=True)
    available_at: datetime = Field(default_factory=utcnow)
    claimed_at: datetime | None = None
    consumed_at: datetime | None = None
    last_error_code: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ParamSuggestion(SQLModel, table=True):
    """参数调整建议（pending → accepted/rejected，禁止反向）。"""

    __tablename__ = "param_suggestion"

    id: str = Field(primary_key=True)
    run_id: str = Field(index=True, foreign_key="param_advice_run.id")
    status: str = Field(default="pending", index=True)
    confidence: float = 0.0
    title: str = ""
    summary: str = ""
    rationale: str = ""
    expected_benefit: str = ""
    risk_notes: str = ""
    validation_plan: str = ""
    source_document_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    evidence: list = Field(default_factory=list, sa_column=Column(JSON))
    changes: list = Field(default_factory=list, sa_column=Column(JSON))
    before_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    after_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    base_snapshot_hash: str = Field(index=True)
    registry_version: str = ""
    fingerprint: str = Field(unique=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision_note: str | None = None
    override_id: str | None = Field(default=None, foreign_key="param_override.id")


class ParamOverride(SQLModel, table=True):
    """不可变追加式变更事件：apply / rollback。当前有效配置 = max(revision).after_snapshot。"""

    __tablename__ = "param_override"

    id: str = Field(primary_key=True)
    revision: int = Field(unique=True, index=True)
    operation: str = Field(index=True)  # apply | rollback
    suggestion_id: str | None = Field(default=None, foreign_key="param_suggestion.id")
    rollback_of_override_id: str | None = Field(default=None, foreign_key="param_override.id")
    before_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    after_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    before_snapshot_hash: str = ""
    after_snapshot_hash: str = Field(index=True)
    changes: list = Field(default_factory=list, sa_column=Column(JSON))
    registry_version: str = ""
    actor: str = ""
    note: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class RetrievalEvent(SQLModel, table=True):
    """检索事件日志（方向二弱标注源）：哪条记忆被召回、当时生效参数、延迟。

    归属（票 .scratch/readside-gaps/10）：`query_text` 是用户问过什么——
    比记忆正文更直接地暴露意图，`GET /retrieval/recent-events` 原本一个
    身份都不取。真实库 918 行（仅 68 行带 session_id），不回填老行，
    读侧靠 `OR IS NULL` 兜住；迁移见
    `migrations_v022.apply_v022_migrations`。
    """

    __tablename__ = "retrieval_event"

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    trace_id: str = Field(index=True)
    query_text: str = ""
    query_norm_hash: str = Field(index=True)
    lane: str = ""
    session_id: str | None = Field(
        default=None, index=True
    )  # 来源链（v022 票据 05）：带 session 的检索才算真实会话读
    intent_bucket: str | None = Field(default=None, index=True)
    param_snapshot_hash: str = Field(index=True)  # 当时生效参数快照 hash
    result_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    result_scores: list = Field(default_factory=list, sa_column=Column(JSON))
    used_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    latency_ms: int = 0
    zero_result: bool = Field(default=False, index=True)
    scene_ids: list = Field(
        default_factory=list, sa_column=Column(JSON)
    )  # 命中记忆所属场景（可观测性）
    estimated_tokens: int = 0  # 查询 + 注入结果 token 粗估（成本观测）
    is_system_noise: bool = Field(
        default=False, index=True
    )  # 系统注入噪音（技能库维护等），评估统计时排除
    fts_terms_truncated: bool = Field(
        default=False, index=True
    )  # 票 49：FTS 关键词超 _GRAM_TERMS_MAX 被截——长查询尾部 gram 静默丢失自此可见
    # 回执链（ADR-0049，票 04）：检索事件 → 注入 evidence → 宿主回执 → 可追溯出口
    request_id: str | None = Field(
        default=None, index=True
    )  # 一次注入调用的整体标识（new_id("req")），与 event_id/session_id 并列不替代
    receipt_status: str = Field(
        default="pending", index=True
    )  # pending（未回执）/ acked（宿主已回执）/ missed（超时未回执——事实非错误）/ vetoed（该轮被宿主否决，终态，ADR-0084）
    receipt_at: datetime | None = None  # 回执状态落定时刻（acked/missed/vetoed 置位时写）
    created_at: datetime = Field(default_factory=utcnow, index=True)


class IngestEvent(SQLModel, table=True):
    """One logical inbound write, with scalar attribution and committed outcomes only.

    No body, content hash or exception message is retained. An event may support an
    older memory without changing that memory's origin. Historical NULLs stay NULL.
    """

    __tablename__ = "ingest_event"

    id: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
    user_id: str = Field(default="default", index=True)
    tenant_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    request_session_id: str | None = Field(default=None, index=True)
    request_id: str | None = Field(default=None, index=True)
    channel: str = Field(index=True)
    attribution_state: str = Field(default="missing", index=True)
    outcome: str = Field(default="processing", index=True)
    candidate_id: str | None = Field(default=None, index=True)
    proposal_id: str | None = Field(default=None, index=True)
    memory_id: str | None = Field(default=None, index=True)
    reason_code: str | None = None


class LLMCallEvent(SQLModel, table=True):
    """LLM 外呼结局计数（票 J：司天 24h 降级率一级指标的数据源）。

    只记标量（channel/outcome/duration_ms），零正文零提示词——遥测
    不得把用户内容二次落库。outcome 语义：ok = tenacity 重试窗口内
    成功；error = 三次重试后仍失败（调用方走降级路径的间接信号：
    提取失败标 event_time_extract_failed、检索走拾遗等）。
    """

    __tablename__ = "llm_call_event"

    id: str = Field(primary_key=True)
    channel: str = Field(index=True)  # chat / vision / embed
    outcome: str = Field(index=True)  # ok / error
    duration_ms: int = 0
    created_at: datetime = Field(default_factory=utcnow, index=True)


class SchedulerRun(SQLModel, table=True):
    """worker 上次运行时间（观察期保底：/stats 持久化 + 每日任务启动补跑判定）。"""

    __tablename__ = "scheduler_run"

    name: str = Field(primary_key=True)
    last_run_utc: str = ""


class ReflectRun(SQLModel, table=True):
    """反思运行记录（观察期可审计）：每次运行的水位/跳过/产出/LLM 失败/异常。

    与 scheduler_run（时间戳）互补：scheduler_run 回答「跑没跑」，
    reflect_run 回答「跑得怎么样」（空闲/产出/失败，回填校准去噪输入）。
    """

    __tablename__ = "reflect_run"

    id: str = Field(primary_key=True)
    run_at: datetime = Field(index=True)
    source: str = "unknown"  # scheduled | manual | unknown（旧记录迁移后保守标 unknown）
    waterline: float = 0.0
    skipped: str = ""  # "" = 正常执行（含空产出）；"idle" = 空闲跳过
    curate_failed: bool = False  # curator LLM 调用失败（宁 miss 空降级，但不静默）
    rejecter_failed: int = 0  # rejecter LLM 调用失败次数（异常按不通过处理，留痕不静默）
    health_before: dict = Field(default_factory=dict, sa_column=Column(JSON))
    health_after: dict = Field(default_factory=dict, sa_column=Column(JSON))
    proposals_created: int = 0
    auto_applied: int = 0
    pending: int = 0
    discarded: int = 0
    error: str = ""  # 未捕获异常时记录（调度器重试前留痕）


class ConsolidationRun(SQLModel, table=True):
    """沉潜巩固运行留痕（ADR-0050 决策 9）：shadow/enforce 期每次运行一行，验收比例的分母地基。

    off 期不留痕（零漂移）。purified_ok 唯一定义＝本周期通过 LLM 提纯与 TrustMem 且进入
    「应落提案」判定（即去重/冷却/低质过滤之后）的簇数——提案数 ÷ purified_ok 校验
    「留痕 ↔ 提案」两路一致性；直写指纹以伪 id checkpoint（memory_id="cluster_consolidation"）
    新增行数独立承载（见 consolidation_service.consolidation_audit_report）。
    """

    __tablename__ = "consolidation_run"

    id: str = Field(primary_key=True)
    ran_at: datetime = Field(index=True)
    mode: str = "off"  # shadow | enforce（off 不留痕）
    clusters: int = 0
    purified_ok: int = 0
    proposals_created: int = 0
    skipped_dupes: int = 0  # 生成侧幂等去重跳过簇数（同 evidence_ids 已有 pending 提案）
    skipped_rejected_cooldown: int = (
        0  # 拒绝冷却期内跳过簇数（CONSOLIDATION_REJECTED_COOLDOWN_DAYS）
    )
    skipped_lowq: int = 0  # LLM 失败/输出无效/TrustMem 不过跳过簇数（宁 miss 不静默）
    pruned: int = 0
    error: str = ""  # 拒绝执行时记录原因（shadow 超期硬时限等；正常运行为空）


class SessionCheckpoint(SQLModel, table=True):
    """底本（ADR-0021，session checkpoint）：五段会话快照。

    五段块（cp_active_intent 在做 / cp_next_action 下一步 / cp_current_work 工作区 /
    cp_key_decisions 决策 / cp_open_notes 待办）——上下文压缩时写入，下次会话启动时
    注入（inject_checkpoint_context）；陈旧（> CHECKPOINT_STALENESS_DAYS）注入自动标注。
    同一 session 重写即替换（upsert 语义）；保留最近 CHECKPOINT_MAX_SESSIONS 个会话。
    """

    __tablename__ = "session_checkpoint"

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    block_key: str = ""
    content: str = ""
    created_at: datetime = Field(default_factory=utcnow, index=True)


class PersonaProfile(SQLModel, table=True):
    """器识（ADR-0029，Persona 人格基座）：L/G/E 三层认知模型。

    L (linguistic_style): 言语风格（诗词点缀、沉稳典雅）
    G (guidelines): 行为准则（宁 miss 不脏写、核心函数不 mock）
    E (epistemic_facts): 认知底色与核心事实（华硕天选三硬件环境、大哥为尊）
    """

    __tablename__ = "persona_profile"

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)
    name: str = Field(index=True, unique=True)
    is_active: bool = Field(default=False, index=True)
    linguistic_style: str = ""
    guidelines: str = ""
    epistemic_facts: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SessionScratchpad(SQLModel, table=True):
    """会话工作区暂存夹（ADR-0032 札记）。

    借鉴 Letta (MemGPT) 虚拟内存工作区思想，为 Agent 提供在对话中主动
    实时读写的小纸条区域（上限 1000 字符，宁 miss 不脏写截断）。
    """

    __tablename__ = "session_scratchpad"

    session_id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    content: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class WorkspaceMemory(SQLModel, table=True):
    """同袍工作区独立存储，旧通用记忆接口与后台扫描不隐式获得访问权。"""

    __tablename__ = "tongpao_workspace_memory"

    id: str = Field(primary_key=True)
    tenant_id: str = Field(index=True)
    user_id: str = Field(index=True)
    agent_id: str = Field(index=True)
    content: str
    shared_scope: str = Field(default="private", index=True)
    lane: str = Field(default="general", index=True)
    status: str = Field(default="active", index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ApiKey(SQLModel, table=True):
    __tablename__ = "api_keys"

    id: str = Field(primary_key=True)
    key_hash: str = Field(index=True, unique=True)
    user_id: str = Field(index=True)
    tenant_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    allowed_lanes: list = Field(default_factory=list, sa_column=Column(JSON))
    rate_limit_rpm: int = Field(default=60)
    created_at: datetime = Field(default_factory=utcnow)
    is_active: bool = Field(default=True)


class OperationLog(SQLModel, table=True):
    __tablename__ = "operation_logs"

    id: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    endpoint: str = Field(index=True)
    latency_ms: float = 0.0
    status_code: int = 200
    created_at: datetime = Field(default_factory=utcnow)


class PromptTemplate(SQLModel, table=True):
    """提示词模板（DB 覆盖 lantai.llm.prompts 的默认值）。

    归属（票 .scratch/readside-gaps/11）：模板正文是使用者反复打磨的
    方法论，`GET /prompts`、`GET /prompts/{id}` 原本一个身份都不取、
    全文可读。真实库 prompttemplate 1 行；迁移见
    `migrations_v022.apply_v022_migrations`。
    """

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    template: str
    description: str = ""
    updated_at: datetime = Field(default_factory=utcnow)


class MemoryAuditEvent(SQLModel, table=True):
    """笔削审计（ADR-0047）：四分操作留痕。

    铁律：永远不存正文——只记 hash 与长度；删除（隐私删除）后本表是唯一痕迹。
    """

    __tablename__ = "memory_audit_events"

    id: str = Field(primary_key=True)
    memory_id: str = Field(index=True)
    action: str = Field(index=True)  # correct/retract/unretract/archive/unarchive/delete
    actor: str = ""
    reason: str = ""
    content_hash: str = ""
    content_len: int = 0
    version_at: int = 0
    created_at: datetime = Field(default_factory=utcnow)


class IdempotencyKey(SQLModel, table=True):
    """勘合（票据 .scratch/kanhe-idempotency/01，潜移异步幂等回执）。

    写入键原子抢占防宿主重试重复入库。三种态：
    - accepted：租约窗内 provisional（自动指纹键终身 accepted 到过期；
      显式键由 worker settle 成 done）；
    - done：显式键持久回执（TTL 见 settings.IDEMPOTENCY_TTL_DAYS）；
    - 行被删除 = 失败释放，重试可重新执行。
    回执零正文：response_json 只存白名单标量——本表寿命长于记忆删除动作，
    正文进回执等于删除后仍可捞（宁 miss 不脏写）。时间一律 epoch 浮点秒
    （避 sqlmodel aware/naive 跨版本漂移）。
    """

    __tablename__ = "idempotency_keys"

    key: str = Field(primary_key=True)
    user_id: str = Field(primary_key=True)
    tenant_id: str = Field(primary_key=True, default="")
    fingerprint: str = ""
    response_json: str | None = None
    state: str = "accepted"
    created_at: float = Field(default_factory=lambda: utcnow().timestamp(), index=True)
    token: str | None = None


class FactAtomic(SQLModel, table=True):
    """完璧（ADR-0057）：多实体事实原子主表。

    一条涉及三个及以上实体的完整事实在抽取、存储、去重全链路保持为一条记录。
    主表是唯一权威。
    """

    __tablename__ = "fact_atomic"

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    statement: str = Field(index=True)
    predicate: str = Field(index=True)
    object: str | None = Field(default=None, index=True)
    confidence: float = Field(default=0.5)
    valid_from: str | None = Field(default=None)
    valid_to: str | None = Field(default=None)
    source_memory_id: str | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class FactEntity(SQLModel, table=True):
    """完璧（ADR-0057）：实体投影表。

    只做检索倒排索引，不是知识单元；可随时从 fact_atomic 重建。
    """

    __tablename__ = "fact_entity"

    fact_id: str = Field(
        sa_column=Column(
            "fact_id",
            ForeignKey("fact_atomic.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    entity_name: str = Field(primary_key=True, index=True)
    role: str = Field(primary_key=True)


# ============================================================================
# 卷宗（v0.42 ADR-0063）：长程复杂任务情境卷宗实体
# ============================================================================


class Dossier(SQLModel, table=True):
    """长程复杂任务情境卷宗实体（ADR-0063 卷宗）。

    管理多轮长程任务的顶层目标、里程碑状态机与关联记忆集合，支撑情境记忆聚焦（Context Focusing）。
    """

    __tablename__ = "dossier"

    id: str = Field(primary_key=True)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    session_id: str | None = Field(default=None, index=True)

    title: str = Field(index=True)
    goal: str = ""
    status: str = Field(default="active", index=True)  # active | completed | archived
    milestones: list = Field(default_factory=list, sa_column=Column(JSON))
    memory_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    metadata_json: dict = Field(default_factory=dict, sa_column=Column("metadata", JSON))

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class CehouWindow(SQLModel, table=True):
    """测候影子观察视窗（ADR-0073）持久层（票 60）。

    影子实验视窗的唯一真源——此前是 `cehou.py` 的进程内模块级 dict
    `_SHADOW_WINDOWS`：无属主校验可被任意覆盖夺权、多 worker 各一份、重启清零。
    window_id 即主键（调用方自由字符串，同 ID 重开 = 同属主 upsert / 他人 409 拒绝）。
    """

    __tablename__ = "cehou_window"

    window_id: str = Field(primary_key=True)
    target_type: str = Field(index=True)  # param | rule | proposal
    target_id: str = Field(index=True)
    state: str = Field(default="observing", index=True)  # observing | graduated | rolled_back
    days_observed: int = 0
    required_days: int = 7
    min_samples: int = 10
    sample_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    total_latency_ms: float = 0.0
    total_score_delta: float = 0.0
    alerts: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
    tenant_id: str | None = Field(default=None, index=True)
    user_id: str | None = Field(default=None, index=True)


class ConversationMessage(SQLModel, table=True):
    """One authenticated message occurrence; deletion retains only its replay identity."""

    __tablename__ = "conversation_message"

    id: str = Field(primary_key=True)
    user_id: str
    tenant_id: str = ""
    agent_id: str = ""
    workspace_id: str = ""
    host_id: str
    conversation_id: str
    source_message_id: str
    role: str
    completion: str = "completed"
    content: str
    content_hash: str | None = None
    occurred_at: datetime | None = None
    received_at: datetime = Field(default_factory=utcnow)
    status: str = "stored"

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "tenant_id",
            "agent_id",
            "workspace_id",
            "host_id",
            "conversation_id",
            "source_message_id",
            name="uq_conversation_message_source",
        ),
        CheckConstraint("user_id != ''", name="ck_conversation_message_owner"),
        CheckConstraint("role IN ('user', 'assistant')", name="ck_conversation_message_role"),
        CheckConstraint(
            "completion IN ('completed', 'failed', 'cancelled', 'partial')",
            name="ck_conversation_message_completion",
        ),
        CheckConstraint(
            "status IN ('stored', 'quarantined', 'deleted')",
            name="ck_conversation_message_status",
        ),
        CheckConstraint(
            "status != 'deleted' OR (content = '' AND content_hash IS NULL)",
            name="ck_conversation_message_deleted_body",
        ),
        Index(
            "ix_conversation_message_scope_time",
            "user_id",
            "tenant_id",
            "agent_id",
            "workspace_id",
            "host_id",
            "conversation_id",
            "received_at",
            "id",
        ),
    )


class ConversationJob(SQLModel, table=True):
    """Durable processing intent, without a second copy of the message body."""

    __tablename__ = "conversation_job"

    id: str = Field(primary_key=True)
    message_id: str = Field(foreign_key="conversation_message.id", unique=True)
    status: str = "pending"
    attempts: int = 0
    available_at: float = 0.0
    lease_until: float | None = None
    token: str | None = None
    reason_code: str | None = None
    created_at: datetime = Field(default_factory=utcnow)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'held', 'completed', 'cancelled')",
            name="ck_conversation_job_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_conversation_job_attempts"),
        Index("ix_conversation_job_due", "status", "available_at", "lease_until", "created_at"),
    )
