from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from lantai.core.attribution import Attribution


def _validate_metadata_dict(v):
    """有界校验：扁平、小键、值仅标量，防认证客户端耗尽 DB/磁盘（Add/Raw 共用）。"""
    if not isinstance(v, dict):
        raise ValueError("metadata must be a dict")
    if len(v) > 10:
        raise ValueError("metadata too many keys (max 10)")
    for k, val in v.items():
        if not isinstance(k, str) or not k or len(k) > 64:
            raise ValueError("metadata key must be a short non-empty str")
        if isinstance(val, str):
            if len(val) > 500:
                raise ValueError("metadata string value too long (max 500)")
        elif val is not None and not isinstance(val, (int, float, bool)):
            raise ValueError("metadata value must be scalar (str/int/float/bool/None)")
    return v


class AddMemoryReq(BaseModel):
    source_type: str = "manual"
    title: str = Field(min_length=1, max_length=500)
    url: str = ""
    content: str = Field(default="", min_length=0, max_length=50000)
    media_url: str = Field(
        default="", max_length=15_000_000
    )  # 目识（vision）：图片地址/data URI（v0.10，v0.12 截屏放宽至 15MB 字符）
    authors: list[str] = []
    tags: list[str] = []
    lane: str = Field(default="general")  # fact/rule/experience/preference/chat/general
    domain: str | None = None  # 辨域（ADR-0034）：user/session/agent
    shared_scope: str = Field(
        default="private"
    )  # 同袍（ADR-0058）：private（私有）/ swarm_shared（公共知识殿堂）
    session_id: str = Field(default="", max_length=128)  # 来源链显式透传（v022 票据 01）
    attribution: Attribution | None = None  # Per-call labels; never used as ACL/scope.
    metadata: dict = {}  # 附加元数据，落 RawDocument.meta（如 source=host_tool）

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v):
        """有界校验：扁平、小键、值仅标量，防认证客户端耗尽 DB/磁盘。"""
        return _validate_metadata_dict(v)

    @model_validator(mode="after")
    def _check_content_or_media(self):
        """目识（vision）二选一：media_url 提供时 content 必须为空（图记忆
        由视觉描述自动生成）；两者皆空或同时提供都拒绝（宁 miss 不脏写，
        不静默丢弃 caption 或用户正文）。"""
        has_media = bool((self.media_url or "").strip())
        has_content = bool((self.content or "").strip())
        if not has_media and not has_content:
            raise ValueError("content required (or media_url for vision memory)")
        if has_media and has_content:
            raise ValueError("media_url 与 content 二选一：图记忆由视觉描述自动生成")
        if has_content and len(self.content.strip()) < 10:
            raise ValueError("content must be at least 10 characters")
        return self


class SearchReq(BaseModel):
    query: str = Field(min_length=1, max_length=8000)
    top_k: int = Field(5, ge=1, le=100)
    memory_types: list[str] = []
    lanes: list[str] = []
    domain: str | None = None  # 辨域（ADR-0034）：user/session/agent/all
    shared_scope: str | None = None  # 同袍（ADR-0058）：private/swarm_shared/all
    use_rerank: bool = True
    force: bool = False  # 显式透传：为 True 时绕过相关性闸门直接检索（拾遗 ADR-0028）
    # 更漏（ADR-0048/票 09）：时效视图参数——全部缺省 = 现行行为逐字节不变
    as_of: str | None = None  # 历史时点视图（ISO 8601，现实轴）
    as_of_recorded: str | None = None  # 事务轴近似（created_at <= 该时刻）
    time_from: str | None = None  # 事件轴窗口 [from, to)
    time_to: str | None = None
    attribution: Attribution | None = None  # Retrieval-event attribution only, not scope.
    namespace: str | None = None

    @field_validator("namespace", mode="before")
    @classmethod
    def _check_namespace(cls, value):
        from lantai.core.acl import validate_optional_namespace

        return validate_optional_namespace(value)


class GateReq(BaseModel):
    candidate_id: str


class ProposalDecisionReq(BaseModel):
    approve: bool
    reason: str = ""


class FeedbackReq(BaseModel):
    memory_id: str
    query: str = ""
    helped: bool | None = None
    user_accepted: bool | None = None
    hallucination_risk: float = 0.0


class CandidateReviewReq(BaseModel):
    approve: bool
    reason: str = ""


class CandidateDeferReq(BaseModel):
    days: Literal[3, 7]
    reason: str = ""
    expected_review_due_at: datetime | None = None


class CandidateDeferUndoReq(BaseModel):
    expected_review_due_at: datetime | None = None


class ImportJsonlReq(BaseModel):
    """冷启动导入请求：JSONL 文本（每行一个 JSON 对象）。"""

    text: str = Field(min_length=1, max_length=50_000_000)


class SourceReq(BaseModel):
    kind: str
    config: dict
    enabled: bool = True


class RawMemoryReq(BaseModel):
    """原文直存请求（verbatim 记忆）：内容直入 FTS5+向量，零 LLM，不走提取/闸门/演化。"""

    title: str = ""
    content: str = Field(min_length=1, max_length=200_000)
    lane: str = Field(default="general")  # 默认取 settings.RAW_MEMORY_DEFAULT_LANE
    shared_scope: str = Field(
        default="private"
    )  # 同袍（ADR-0058）：private（私有）/ swarm_shared（公共知识殿堂）
    tags: list[str] = []
    session_id: str = Field(default="", max_length=128)  # 来源链显式透传（v022 票据 01）
    attribution: Attribution | None = None  # Per-call labels; never used as ACL/scope.
    metadata: dict = {}

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v):
        return _validate_metadata_dict(v)


class ObsidianSyncReq(BaseModel):
    """Obsidian 笔记同步请求（Ticket 02）：原文直存 + [[双链]] 实体/边沉淀。"""

    title: str = ""
    # 票 41：与 verbatim 通道下游 RawMemoryReq.content（max_length=200_000）
    # 及 obsidian_service._VERBATIM_MAX_CHARS 同值——此前 50 万放行而 service
    # 20 万拒绝，两层阈值矛盾（可校验输入炸 500 的根）
    content: str = Field(min_length=1, max_length=200_000)
    lane: str = Field(default="general")
    tags: list[str] = []
    metadata: dict = {}

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v):
        return _validate_metadata_dict(v)


class TreeAddNodeReq(BaseModel):
    """新增分类树节点（v0.7）。"""

    name: str
    parent_path: str = "/"
    description: str = ""


class TreeAssignReq(BaseModel):
    """把记忆挂到分类树节点。"""

    memory_id: str
    node_path: str


class TreeUnassignReq(BaseModel):
    """解除记忆挂载。"""

    memory_id: str


class CrystalDecideReq(BaseModel):
    """技能结晶候选裁决：approve 必须带非空 steps（宁 miss 不脏写）。"""

    approve: bool
    steps: list[str] = []
    reason: str = ""


class CrystalPromoteReq(BaseModel):
    """技能结晶晋升请求；steps 为兼容字段，实际内容取已观察的 procedure。"""

    steps: list[str] = []
    min_success_count: int = 3


class ConflictResolveReq(BaseModel):
    """冲突事件人工裁决（ADR-0010）：理由走 body，避免中文长文本进 URL query。"""

    decision: str
    note: str = ""


class ConsistencyScanReq(BaseModel):
    """参商（ADR-0062）：信念一致性审计扫描请求。"""

    memory_ids: list[str] | None = None
    entity_name: str | None = None
    limit: int = Field(default=50, ge=1, le=500)


class DeepArbitrateReq(BaseModel):
    """参商（ADR-0062）：深度多方冲突仲裁请求。"""

    conflicting_ids: list[str] = Field(min_length=1)


class SetPersonaReq(BaseModel):
    """设置/更新器识（Persona 人格基座，ADR-0029）。"""

    name: str = Field(min_length=1, max_length=100)
    linguistic_style: str = Field(default="", max_length=2000)
    guidelines: str = Field(default="", max_length=2000)
    epistemic_facts: str = Field(default="", max_length=2000)
    is_active: bool = True


class DossierCreateReq(BaseModel):
    """创建长程任务情境卷宗请求（ADR-0063 卷宗）。"""

    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(default="", max_length=2000)
    milestones: list[dict[str, Any]] = Field(default_factory=list)
    memory_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class DossierBindReq(BaseModel):
    """卷宗绑定/解绑记忆项请求。"""

    memory_ids: list[str] = Field(min_length=1)


class DossierMilestoneUpdateReq(BaseModel):
    """卷宗里程碑状态更新请求。"""

    milestone_id: str = Field(min_length=1)
    status: Literal["pending", "in_progress", "done"] = Field(default="pending")
    notes: str = ""


class DossierFocusReq(BaseModel):
    """卷宗情境聚焦检索请求。"""

    query: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class DossierCloseReq(BaseModel):
    """卷宗办结/归档请求。"""

    summary: str = ""
    archived: bool = False


class ZhishuMatchReq(BaseModel):
    """直书规则匹配诊断请求。"""

    text: str = Field(min_length=1, max_length=10000, description="待检测文本")
