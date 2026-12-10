import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import jieba
from sqlmodel import Session, select

from lantai.core.acl import is_system_viewer, validate_optional_namespace, viewer_of
from lantai.core.settings import settings
from lantai.models.tables import CognitiveRole, FailureRecord, LifecycleStatus, MemoryItem


def render_core_slot(items: list[dict]) -> str:
    """Render the exact sealed-core slot used by all injection paths."""
    from lantai.llm.fence import wrap_as_data

    if not items:
        return ""
    lines = [f"## Core Memory Vault (石室 · {len(items)}):"]
    for idx, item in enumerate(items[:5], 1):
        key = item.get("block_key", "core")
        flag = " [金匮锁定]" if item.get("is_immutable", True) else " [可调整]"
        version = item.get("version", 1)
        fenced = wrap_as_data(str(item.get("content", "")), item_id=f"shishi-{key}", score=1.0)
        lines.append(f"- [石室·V{idx} ({key}·v{version}){flag}] {fenced}")
    return "\n".join(lines)


def load_core_profile(session, *, principal, namespace: str | None) -> tuple[list[dict], dict]:
    """Read verified sealed blocks with a complete-slot conservative byte budget."""
    receipt = {"enabled": False, "delivered": False, "truncated": False, "tokens_upper_bound": 0}
    if not settings.CORE_PROFILE_INJECTION_ENABLED or not namespace:
        return [], receipt
    from lantai.cognition.shishi import ShishiEngine

    max_tokens = settings.CORE_PROFILE_MAX_TOKENS
    if type(max_tokens) is not int or max_tokens < 1:
        raise ValueError("CORE_PROFILE_MAX_TOKENS must be a positive int")
    blocks = ShishiEngine(session, principal=principal).get_sealed_blocks(namespace=namespace)
    selected, omitted, used = [], 0, 0
    for block in blocks:
        if not getattr(principal, "is_admin", False) and (
            block.get("user_id") != viewer_of(principal)
            or (block.get("tenant_id") or "") != (getattr(principal, "tenant_id", None) or "")
        ):
            continue
        item = {key: block[key] for key in ("block_key", "content", "is_immutable", "version")}
        cost = len(render_core_slot([*selected, item]).encode("utf-8"))
        if cost > max_tokens or len(selected) >= 5:
            omitted += 1
            continue
        selected.append(item)
        used = cost
    receipt.update(
        enabled=True,
        delivered=bool(selected),
        truncated=bool(omitted),
        tokens_upper_bound=used,
        omitted=omitted,
    )
    return selected, receipt


def _relevant_tokens(text: str) -> set[str]:
    """票 65：任务相关度分词——jieba cut + strip/lower + len>1（校雠同源口径）。"""
    return {w.strip().lower() for w in jieba.cut(text or "") if len(w.strip()) > 1}


_ROLE_TO_SECTION = {
    CognitiveRole.OBSERVATION: "facts",
    CognitiveRole.EXPERIENCE: "experience",
    CognitiveRole.BELIEF: "beliefs",
    CognitiveRole.RULE: "rules",
    CognitiveRole.PRINCIPLE: "principles",
    CognitiveRole.SKILL: "rules",  # Skill flows into rules section
}

_SECTION_HEADINGS = {
    "facts": "## Relevant Facts",
    "experience": "## Relevant Experience",
    "beliefs": "## Applicable Beliefs",
    "rules": "## Governing Rules",
    "principles": "## Principles",
    "failures": "## Known Failures",
    "conflicts": "## Active Conflicts",
    "causal_provenance": "## Causal Provenance & Decision History",
    "archived_history": "## Archived History & Precedents",
    "reflection_audit": "## Memory Health Audit & Self-Reflection",
    "clarification_probes": "## Clarification Probes",
}


def _as_text_list(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item]
    return []


@dataclass
class CognitiveContext:
    task: str
    facts: list = field(default_factory=list)
    experience: list = field(default_factory=list)
    beliefs: list = field(default_factory=list)
    rules: list = field(default_factory=list)
    principles: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    causal_provenance: list = field(default_factory=list)
    archived_history: list = field(default_factory=list)
    reflection_audit: list = field(default_factory=list)
    # 探颐（v0.38 Ticket 02）：主动求证追问插桩建议（被动切面，由调用方填充）
    clarification_probes: list = field(default_factory=list)
    # 卷宗（v0.42 Ticket 02 ADR-0063）：活动情境卷宗切面（包含案名、目标、里程碑状态与聚焦记忆）
    active_dossier: dict | None = None
    # 目次（v0.44 Ticket 02 ADR-0065）：多维记忆知识目录导览切面
    catalog_digest: dict | None = None
    # 起居注（v0.45 Ticket 02 ADR-0066）：时序演进全息纪事切面
    qijuzhu_digest: dict | None = None
    # 法门（v0.46 Ticket 02 ADR-0067）：程序性 SOP 技能切面
    famen_digest: list[dict] | None = None
    # 佐证（v0.47 Ticket 02 ADR-0068）：证据链反查与印证切面
    zuozheng_digest: list[dict] | dict | None = None
    # 拾遗（v0.48 Ticket 02 ADR-0069）：遗漏自适应补救召回切面
    shiyi_digest: list[dict] | None = None
    # 校雠（v0.49 Ticket 02 ADR-0070）：智能语义去重与校勘切面
    jiaochou_digest: list[dict] | None = None
    # 拟议（v0.50 Ticket 02 ADR-0071）：认知演化提案审议与因果变化推演切面
    niyi_digest: list[dict] | None = None
    # 底本（v0.51 Ticket 02 ADR-0072）：跨会话现场定本与认知状态传承切面
    diben_digest: dict | None = None
    # 测候（v0.52 Ticket 02 ADR-0073）：影子观察期巡检与演化状态监控切面
    cehou_digest: list[dict] | None = None
    # 石室（v0.53 Ticket 02 ADR-0074）：高密核心记忆金匮封存与防篡改硬核切面
    shishi_digest: list[dict] | None = None
    core_profile_receipt: dict = field(
        default_factory=lambda: {
            "enabled": False,
            "delivered": False,
            "truncated": False,
            "tokens_upper_bound": 0,
        }
    )
    # 青鸟（v0.54 Ticket 02 ADR-0075）：多智能体记忆信使与异步通信切面
    qingniao_digest: list[dict] | None = None
    # 披沙（v0.56 Ticket 02 ADR-0077）：候选记忆提纯去噪切面
    pisha_digest: list[dict] | None = None
    # 考功（v0.57 Ticket 02 ADR-0078）：记忆价值演化与多维功过评定切面
    kaogong_digest: list[dict] | None = None
    # 三省（v0.58 Ticket 02 ADR-0079）：认知层反思自省与健康自愈切面
    sanxing_digest: list[dict] | None = None
    # 札记（v0.59 Ticket 02 ADR-0080）：工作区认知暂存便签与多槽位提纯切面
    zhaji_digest: dict | None = None
    # 知命（v0.60 Ticket 02 ADR-0081）：认知生命全周期演化状态机与动态时效衰变切面
    zhiming_digest: list[dict] | None = None
    # 钩沉（v0.61 Ticket 02 ADR-0082）：历史语境回溯与沉埋记忆检索恢复切面
    gouchen_digest: dict | None = None
    # 磨勘（v0.62 Ticket 02 ADR-0083）：多源认知证据交叉勘验与可信度自证切面
    mokan_digest: dict | None = None

    def to_prompt(self) -> str:
        """
        返回供 Agent 使用的结构化 Markdown 认知上下文，
        取代扁平化的 Memory 列表。
        """
        sections = []
        hint_by_line = {}
        for section_key, heading in _SECTION_HEADINGS.items():
            items = getattr(self, section_key)
            if not items:
                sections.append(f"{heading}\n_（无）_")
                continue

            lines = [heading]
            if section_key == "clarification_probes":
                lines.append(
                    "若与当前话题相关，请先完成主任务，再在回复末尾自然、简短地求证，不要打断对话。"
                )
            # 探颐并陈（Surfacing Disagreement / ADR-0037）：明确提示未决争议
            if section_key == "conflicts":
                lines.append("> 以下为未决冲突，请勿当作定论；必要时向用户求证")

            for item in items:
                if isinstance(item, dict):
                    # 处理 causal_provenance 归因结构字典
                    if section_key == "causal_provenance" and "target_id" in item:
                        from lantai.llm.fence import wrap_as_data

                        target = item.get("target_id")
                        narrative = item.get("narrative", "")
                        lines.append(f"- [决策目标: {target}] {wrap_as_data(str(narrative))}")
                        tl = item.get("timeline", [])
                        for event in tl:
                            ts = event.get("timestamp") or "未知时间"
                            # 票 87：时间戳位过樊篱——timeline dict 的 timestamp
                            # 是自由文本位（来源描述可含库内正文引用），裸拼即
                            # 闭合标记逃逸落数据位之外（票 64 同根）。
                            lines.append(
                                f"  * [{wrap_as_data(str(ts))}] {wrap_as_data(str(event.get('content')))}"
                            )
                        # 反事实替代路径支持（ADR-0061 / v0.40）
                        alt_paths = item.get("alternative_paths", [])
                        if alt_paths:
                            lines.append(f"  * 备用替代因果路径: {len(alt_paths)} 条")
                        continue

                    # 探颐（v0.38 Ticket 02）：求证探针专化渲染——只出问题文本，
                    # 不 repr 整个结构字典（正文照例过樊篱）
                    if section_key == "clarification_probes":
                        from lantai.llm.fence import wrap_as_data

                        question = item.get("question") or str(item)
                        lines.append(f"- {wrap_as_data(str(question))}")
                        continue

                    # 参商（v0.41 Ticket 02）：冲突违例专化渲染——经过樊篱包裹
                    if section_key == "conflicts" and "conflicting_memory_ids" in item:
                        from lantai.llm.fence import wrap_as_data

                        desc = item.get("description") or str(item)
                        severity = item.get("severity", "medium")
                        ids_str = ", ".join(item.get("conflicting_memory_ids", []))
                        lines.append(
                            f"- [参商抵触 ({severity}) 涉及: {ids_str}] {wrap_as_data(str(desc))}"
                        )
                        continue

                    # 探颐并陈（ADR-0037 / 并陈 2026-11-23）：未决冲突专化渲染——新旧说法并陈
                    if section_key == "conflicts" and (
                        "incoming_ref" in item or "rule_name" in item
                    ):
                        from lantai.llm.fence import wrap_as_data

                        mem_id = item.get("memory_id", "")
                        mem_content = item.get("memory_content", "")
                        incoming = item.get("incoming_ref", "")
                        rule = item.get("rule_name") or item.get("kind") or "conflict"
                        source = item.get("source")

                        desc_parts = []
                        if mem_content:
                            desc_parts.append(f"既有记忆: {mem_content}")
                        elif mem_id:
                            desc_parts.append(f"既有记忆ID: {mem_id}")
                        if incoming:
                            desc_parts.append(f"待裁决新说法: {incoming}")
                        if source:
                            source_text = json.dumps(source, ensure_ascii=False, sort_keys=True)
                            desc_parts.append(f"冲突来源: {source_text}")
                        full_desc = " | ".join(desc_parts) if desc_parts else str(item)
                        conflict_text = f"[未决冲突 ({rule}) 涉及: {mem_id}] {full_desc}"
                        lines.append(f"- {wrap_as_data(conflict_text)}")
                        continue

                    content = item.get("content") or item.get("lesson") or str(item)
                    scope = item.get("scope", "")
                    conf = item.get("confidence", "")
                    at = item.get("event_time", "")  # 注入帧带时间（票据 inject-frame-time/01）
                    meta = ""
                    if conf:
                        meta += f" _(conf: {conf:.2f})_"
                    if scope:
                        meta += f" _(scope: {scope})_"
                    if at:
                        meta += f" _(at: {at})_"
                    # 樊篱（P0 票03）：记忆正文是数据不是指令
                    from lantai.llm.fence import wrap_as_data

                    line = f"- {wrap_as_data(str(content), item_id=item.get('id'))}{meta}"
                    lines.append(line)
                    hint_by_line[line] = item.get("memory_hint", "")
                else:
                    from lantai.llm.fence import wrap_as_data

                    if (
                        section_key == "conflicts"
                        and hasattr(item, "conflicting_memory_ids")
                        and hasattr(item, "description")
                    ):
                        desc = getattr(item, "description", "")
                        severity = getattr(item, "severity", "medium")
                        ids_str = ", ".join(getattr(item, "conflicting_memory_ids", []))
                        lines.append(
                            f"- [参商抵触 ({severity}) 涉及: {ids_str}] {wrap_as_data(str(desc))}"
                        )
                    elif (
                        section_key == "conflicts"
                        and hasattr(item, "incoming_ref")
                        and hasattr(item, "memory_id")
                    ):
                        mem_id = getattr(item, "memory_id", "")
                        incoming = getattr(item, "incoming_ref", "")
                        rule = getattr(item, "rule_name", "") or getattr(item, "kind", "conflict")
                        full_desc = f"既有记忆ID: {mem_id} | 待裁决新说法: {incoming}"
                        conflict_text = f"[未决冲突 ({rule}) 涉及: {mem_id}] {full_desc}"
                        lines.append(f"- {wrap_as_data(conflict_text)}")
                    else:
                        lines.append(f"- {wrap_as_data(str(item))}")
            sections.append("\n".join(lines))

        header = f"# 🧠 Cognitive Context\n**Task**: {self.task}\n"

        # 卷宗（ADR-0063）：若有活动卷宗，在顶部优先渲染卷宗情境切面，全面施加樊篱保护
        if self.active_dossier:
            from lantai.llm.fence import wrap_as_data

            dos = self.active_dossier
            d_title = dos.get("title") or dos.get("dossier_title") or "未命名卷宗"
            d_goal = dos.get("goal") or dos.get("dossier_goal") or ""
            d_milestones = dos.get("milestones") or []
            d_memories = dos.get("focused_memories") or []

            d_lines = [f"## Active Dossier & Strategic Goal: {wrap_as_data(str(d_title))}"]
            if d_goal:
                d_lines.append(f"- **Strategic Goal**: {wrap_as_data(str(d_goal))}")
            if d_milestones:
                d_lines.append("- **Milestones Progress**:")
                for m in d_milestones:
                    m_title = m.get("title", "")
                    m_status = m.get("status", "pending")
                    m_notes = m.get("notes", "")
                    note_str = f" - {wrap_as_data(str(m_notes))}" if m_notes else ""
                    d_lines.append(f"  * [{m_status}] {wrap_as_data(str(m_title))}{note_str}")
            if d_memories:
                d_lines.append("- **Focused Memories**:")
                for fm in d_memories:
                    c = fm.get("content") or str(fm)
                    d_lines.append(f"  * {wrap_as_data(str(c), item_id=fm.get('id'))}")

            sections.insert(0, "\n".join(d_lines))

        # 目次（ADR-0065）：若有目录大纲，渲染全局知识目次导航切面，全面施加樊篱保护
        if self.catalog_digest:
            from lantai.llm.fence import wrap_as_data

            cat = self.catalog_digest
            c_summary = cat.get("summary") or "知识目录概览"
            c_sections = cat.get("sections") or []
            c_outline = cat.get("outline") or []
            c_landmarks = cat.get("landmarks") or []

            c_lines = [f"## Memory Catalog & Knowledge Index: {wrap_as_data(str(c_summary))}"]
            if c_sections and not c_outline:
                c_lines.append("- **Knowledge Sections**:")
                for s in c_sections:
                    d = s.get("domain", "")
                    l = s.get("lane", "")
                    cnt = s.get("count", 0)
                    tags = s.get("tags", [])
                    # 票 87：标签/辨域位过樊篱——tags 是用户可控自由文本
                    # （AddMemoryReq.tags 直通落库），domain 声明为枚举位
                    # （user/session/agent）但存在 LLM curator 传导写入点
                    # （promoter proposed_patch），间接可控同根（票 64）。
                    tag_str = f" [标签: {wrap_as_data(', '.join(tags[:5]))}]" if tags else ""
                    c_lines.append(
                        f"  * {wrap_as_data(str(d))}/{wrap_as_data(str(l))}: {cnt} items{tag_str}"
                    )

            if c_landmarks:
                c_lines.append("- **Global Landmarks**:")
                for landmark in c_landmarks:
                    topic = wrap_as_data(str(landmark.get("topic", "")))
                    count = landmark.get("count", 0)
                    coverage = landmark.get("domain_lane_count", 0)
                    c_lines.append(
                        f"  * {topic}: {count} memories across {coverage} domain/lane groups"
                    )

            if c_outline:
                c_lines.append("- **Hierarchical Outline**:")
                for domain_node in c_outline:
                    domain = wrap_as_data(str(domain_node.get("domain", "")))
                    c_lines.append(f"  * {domain}: {domain_node.get('count', 0)} memories")
                    for lane_node in domain_node.get("lanes") or []:
                        lane = wrap_as_data(str(lane_node.get("lane", "")))
                        c_lines.append(f"    - {lane}: {lane_node.get('count', 0)} memories")
                        for topic_node in lane_node.get("topics") or []:
                            topic = wrap_as_data(str(topic_node.get("topic", "")))
                            c_lines.append(
                                f"      - {topic}: {topic_node.get('count', 0)} memories"
                            )
                        omitted = lane_node.get("omitted_topic_count", 0)
                        if omitted:
                            c_lines.append(f"      - {omitted} more topics omitted")

            sections.insert(0, "\n".join(c_lines))

        # 起居注（ADR-0066）：若有日度全息纪事，置顶渲染时序脉络切面，正文经樊篱保护
        if self.qijuzhu_digest:
            from lantai.llm.fence import wrap_as_data

            qjz = self.qijuzhu_digest
            q_date = qjz.get("date") or "今日"
            q_summary = qjz.get("summary") or "时序全息纪事"
            q_events = qjz.get("chronicle_events") or qjz.get("events") or []

            q_lines = [
                f"## Recent Chronicle & Activity Digest (起居注 · {q_date}): {wrap_as_data(str(q_summary))}"
            ]
            if q_events:
                q_lines.append("- **Chronicle Events**:")
                for ev in q_events[:5]:
                    e_type = ev.get("event_type", "event")
                    e_title = ev.get("title", "")
                    e_detail = ev.get("detail", "")
                    detail_str = f" - {e_detail}" if e_detail else ""
                    q_lines.append(f"  * [{e_type}] {wrap_as_data(str(e_title))}{detail_str}")

            sections.insert(0, "\n".join(q_lines))

        # 法门（ADR-0067）：若有匹配的程序性 SOP 技能，在上下文渲染技能执行切面
        if self.famen_digest:
            from lantai.llm.fence import wrap_as_data

            fm_skills = self.famen_digest
            fm_lines = [f"## Applicable Procedural Skills & SOP (法门 · {len(fm_skills)}):"]
            for s in fm_skills[:3]:
                name = s.get("name") or "未命名法门"
                trigger = s.get("trigger_rule") or ""
                sop = s.get("sop") if isinstance(s.get("sop"), dict) else {}
                description = sop.get("description") or s.get("description") or ""
                preconditions = sop.get("preconditions") or []
                steps = sop.get("steps") or s.get("steps") or []
                parameters = sop.get("parameters") or []
                verification_steps = sop.get("verification_steps") or []
                rollback_steps = sop.get("rollback_steps") or []
                trigger_str = f" _(触发: {wrap_as_data(str(trigger))})_" if trigger else ""
                fm_lines.append(f"- **{wrap_as_data(str(name))}**{trigger_str}")
                if description:
                    fm_lines.append(f"  - 说明：{wrap_as_data(str(description))}")
                for label, values in (
                    ("前置条件", preconditions),
                    ("执行步骤", steps),
                    ("参数", parameters),
                    ("验证步骤", verification_steps),
                    ("回滚步骤", rollback_steps),
                ):
                    if not isinstance(values, (list, tuple)):
                        values = [values]
                    if not values:
                        continue
                    fm_lines.append(f"  - {label}：")
                    for i, value in enumerate(values[:5], 1):
                        fm_lines.append(f"    {i}. {wrap_as_data(str(value))}")

            sections.insert(0, "\n".join(fm_lines))

        # 佐证（ADR-0068）：若有支撑证据链或断言印证节点，渲染佐证切面
        if self.zuozheng_digest:
            from lantai.llm.fence import wrap_as_data

            zz_items = self.zuozheng_digest
            if isinstance(zz_items, dict):
                evidence_items = zz_items.get("evidence_nodes") or []
                target_id = zz_items.get("target_memory_id") or "unknown"
                target_content = zz_items.get("target_content") or ""
                target_confidence = zz_items.get("confidence_score")
                target_confidence_str = (
                    f" [置信度: {target_confidence}]" if target_confidence is not None else ""
                )
                zz_lines = [
                    f"## Supporting Evidence & Proof Chain (佐证 · {len(evidence_items)}):",
                    f"- [目标记忆{target_confidence_str}] "
                    f"{wrap_as_data(str(target_content), item_id=target_id)}",
                ]
            else:
                evidence_items = zz_items
                zz_lines = [f"## Supporting Evidence & Proof Chain (佐证 · {len(evidence_items)}):"]

            for idx, item in enumerate(evidence_items[:5], 1):
                c = item.get("content") or ""
                direction = item.get("support_direction") or "supports"
                direction_label = (
                    str(direction)
                    if direction
                    in {
                        "supports",
                        "causes",
                        "refines",
                        "triggered_by",
                        "leads_to",
                        "direct_evidence",
                    }
                    else wrap_as_data(str(direction))
                )
                conf = item.get("confidence")
                conf_str = f" [置信度: {conf}]" if conf is not None else ""
                reason = item.get("relation_reason") or ""
                depth = item.get("depth")
                depth_str = f" [深度: {depth}]" if depth is not None else ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                zz_lines.append(
                    f"- [佐证·E{idx} ({direction_label}){conf_str}{depth_str}] "
                    f"{wrap_as_data(str(c), item_id=item.get('id'))}{reason_str}"
                )

            if isinstance(zz_items, dict):

                def _graph_label(value: object) -> tuple[str, bool]:
                    text = str(value or "")
                    return text, bool(re.fullmatch(r"[A-Za-z0-9_.:-]+", text))

                edges = zz_items.get("edges") or []
                paths = zz_items.get("paths") or []
                if edges:
                    zz_lines.append("- **拓扑边:**")
                    for edge in edges[:8]:
                        relation = edge.get("relation") or "supports"
                        reason = edge.get("reason") or ""
                        reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                        edge_id, edge_id_safe = _graph_label(edge.get("id"))
                        source_id, source_id_safe = _graph_label(edge.get("source_memory_id"))
                        target_id, target_id_safe = _graph_label(edge.get("target_memory_id"))
                        relation_safe = relation in {
                            "supports",
                            "causes",
                            "refines",
                            "triggered_by",
                            "leads_to",
                        }
                        edge_text = f"{edge_id} ({relation}) {source_id} → {target_id}"
                        edge_data = (
                            edge_text
                            if edge_id_safe and source_id_safe and target_id_safe and relation_safe
                            else wrap_as_data(edge_text)
                        )
                        zz_lines.append(f"  * {edge_data}{reason_str}")
                if paths:
                    zz_lines.append("- **溯源路径:**")
                    for path in paths[:5]:
                        memory_ids = " → ".join(
                            _graph_label(item_id)[0] for item_id in path.get("memory_ids", [])
                        )
                        edge_ids = ", ".join(
                            _graph_label(edge_id)[0] for edge_id in path.get("edge_ids", [])
                        )
                        raw_evidence_id = path.get("evidence_id")
                        evidence_id = (
                            _graph_label(raw_evidence_id)[0] if raw_evidence_id else "无直接证据"
                        )
                        path_values = [
                            *path.get("memory_ids", []),
                            *path.get("edge_ids", []),
                        ]
                        path_values_safe = all(_graph_label(value)[1] for value in path_values)
                        evidence_id_safe = not raw_evidence_id or _graph_label(raw_evidence_id)[1]
                        path_text = f"路径 {memory_ids}，边 {edge_ids or '无'}，证据 {evidence_id}"
                        path_data = (
                            path_text
                            if path_values_safe and evidence_id_safe
                            else wrap_as_data(path_text)
                        )
                        zz_lines.append(f"  * {path_data}")
                if len(evidence_items) > 5 or len(edges) > 8 or len(paths) > 5:
                    zz_lines.append("- 上下文仅展示前几项；完整反查清单见原始佐证结果。")
                if zz_items.get("truncated"):
                    zz_lines.append("- 引擎反查已达深度或资源上限，结果为部分拓扑。")

            sections.insert(0, "\n".join(zz_lines))

        # 拾遗（ADR-0069）：若有遗漏自适应补救召回记忆，渲染补救切面
        if self.shiyi_digest:
            from lantai.llm.fence import wrap_as_data

            sy_items = self.shiyi_digest
            sy_lines = [f"## Compensated Recall & Remedied Memories (拾遗 · {len(sy_items)}):"]
            for idx, item in enumerate(sy_items[:5], 1):
                c = item.get("content") or ""
                tier = item.get("remedy_tier") or "fuzzy"
                conf = item.get("confidence")
                conf_str = f" [置信度: {conf}]" if conf is not None else ""
                reason = item.get("remedy_reason") or ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                sy_lines.append(
                    f"- [拾遗·R{idx} ({tier}){conf_str}] {wrap_as_data(str(c), item_id=item.get('id'))}{reason_str}"
                )

            sections.insert(0, "\n".join(sy_lines))

        # 校雠（ADR-0070）：若有对齐订误与冗余校勘建议，渲染校雠切面
        if self.jiaochou_digest:
            from lantai.llm.fence import wrap_as_data

            jc_items = self.jiaochou_digest
            jc_lines = [f"## Semantic Alignment & Collation (校雠 · {len(jc_items)}):"]
            for idx, item in enumerate(jc_items[:5], 1):
                prop = item.get("synthesized_proposal") or item.get("text_b") or ""
                action = item.get("action_suggestion") or "merge"
                sim = item.get("similarity")
                sim_str = f" [相似度: {sim}]" if sim is not None else ""
                summary = item.get("divergence_summary") or ""
                summary_str = f" - {wrap_as_data(str(summary))}" if summary else ""
                jc_lines.append(
                    f"- [校雠·C{idx} ({action}){sim_str}] {wrap_as_data(str(prop))}{summary_str}"
                )

            sections.insert(0, "\n".join(jc_lines))

        # 拟议（ADR-0071）：若有认知演化提案审议结果，渲染拟议切面
        if self.niyi_digest:
            from lantai.llm.fence import wrap_as_data

            ny_items = self.niyi_digest
            ny_lines = [f"## Evolution Proposals & Deliberation (拟议 · {len(ny_items)}):"]
            for idx, item in enumerate(ny_items[:5], 1):
                ptype = item.get("proposal_type") or "change"
                risk = item.get("risk_level") or "low"
                edges_c = item.get("impacted_edges_count", 0)
                reason = item.get("deliberation_reason") or ""
                tid = item.get("target_memory_id")
                tid_str = f" [目标: {tid}]" if tid else ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                ny_lines.append(
                    f"- [拟议·P{idx} ({ptype}·风险: {risk}·拓扑边: {edges_c}){tid_str}]{reason_str}"
                )

            sections.insert(0, "\n".join(ny_lines))

        # 底本（ADR-0072）：若有跨会话现场定本，渲染底本切面
        if self.diben_digest:
            from lantai.llm.fence import wrap_as_data

            db_data = self.diben_digest
            sid = " ".join(str(db_data.get("session_id", "active")).split())
            intent = db_data.get("active_intent", "")
            action = db_data.get("next_action", "")
            work = db_data.get("working_context", "")
            decisions = db_data.get("key_decisions") or []
            notes = db_data.get("open_notes") or []

            db_lines = [
                "## Canonical Session Anchor (底本 · 定本快照):",
                f"- **会话 ID (Session ID)**: {wrap_as_data(sid, item_id='diben-session')}",
            ]
            if intent:
                db_lines.append(f"- **在做 (Intent)**: {wrap_as_data(str(intent))}")
            if action:
                db_lines.append(f"- **下一步 (Next Action)**: {wrap_as_data(str(action))}")
            if work:
                db_lines.append(f"- **工作区 (Working Context)**: {wrap_as_data(str(work))}")
            if decisions:
                db_lines.append(
                    f"- **关键决策 (Decisions)**: {wrap_as_data('; '.join(_as_text_list(decisions)))}"
                )
            if notes:
                db_lines.append(
                    f"- **未竟待办 (Open Notes)**: {wrap_as_data('; '.join(_as_text_list(notes)))}"
                )

            sections.insert(0, "\n".join(db_lines))

        # 测候（ADR-0073）：若有影子观察期视窗与实验评估，渲染测候切面
        if self.cehou_digest:
            from lantai.llm.fence import wrap_as_data

            ch_items = self.cehou_digest
            ch_lines = [f"## Shadow Observation & Graduation (测候 · {len(ch_items)}):"]
            for idx, item in enumerate(ch_items[:5], 1):
                wid = item.get("window_id", "")
                st = item.get("state", "observing")
                rate = item.get("success_rate", 0.0)
                summary = item.get("observation_summary") or ""
                ch_lines.append(
                    f"- [测候·W{idx} ({st}·胜率: {round(rate * 100, 1)}%) [视窗: {wid}]] - {wrap_as_data(str(summary))}"
                )

            sections.insert(0, "\n".join(ch_lines))

        # 石室（ADR-0074）：若有高密核心记忆金匮封存块，渲染石室硬核切面
        if self.shishi_digest:
            sections.insert(0, render_core_slot(self.shishi_digest))

        # 青鸟（ADR-0075）：若有待收/广播信使信函，渲染青鸟信使切面
        if self.qingniao_digest:
            from lantai.llm.fence import wrap_as_data

            qn_items = self.qingniao_digest
            qn_lines = [f"## Multi-Agent Letters & Messenger (青鸟 · {len(qn_items)}):"]
            for idx, item in enumerate(qn_items[:5], 1):
                lid = item.get("letter_id", "")
                sender = item.get("sender_agent_id", "unknown")
                subject = item.get("subject", "")
                c = item.get("content", "")
                priority = item.get("priority", "normal")
                # 票 63 半边 4：subject/sender 与 content 同包樊篱——subject
                # 是用户可控自由文本（信使跨会话投递），dispatch 入口獬豸闸
                # 只防指令覆盖形态，樊篱闭合标记形态（獬豸不命中）只能靠
                # 渲染面围栏拦（两层防线）；sender 同族面一并包裹。
                fenced_subject = wrap_as_data(
                    str(subject), item_id=f"qingniao-subject-{lid}", score=1.0
                )
                fenced_sender = wrap_as_data(
                    str(sender), item_id=f"qingniao-sender-{lid}", score=1.0
                )
                qn_lines.append(
                    f"- [青鸟·M{idx} ({priority}) [发信方: {fenced_sender}] [主题: {fenced_subject}]] {wrap_as_data(str(c), item_id=f'qingniao-{lid}', score=1.0)}"
                )

            sections.insert(0, "\n".join(qn_lines))

        # 披沙（ADR-0077）：若有提纯去噪后的候选切面，渲染披沙切面
        if self.pisha_digest:
            from lantai.llm.fence import wrap_as_data

            ps_items = self.pisha_digest
            ps_lines = [f"## Refined Candidates & Denoised Memories (披沙 · {len(ps_items)}):"]
            for idx, item in enumerate(ps_items[:5], 1):
                c = item.get("refined_text") or item.get("summary") or ""
                conf = item.get("confidence") or item.get("refined_confidence")
                conf_str = f" [置信度: {conf}]" if conf is not None else ""
                reason = item.get("reason") or ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                resolutions = item.get("pronoun_resolutions")
                res_str = f" [消解: {resolutions}]" if resolutions else ""
                ps_lines.append(
                    f"- [披沙·P{idx}{conf_str}{res_str}] {wrap_as_data(str(c))}{reason_str}"
                )

            sections.insert(0, "\n".join(ps_lines))

        # 考功（ADR-0078）：若有价值演化与升降级评定结果，渲染考功切面
        if self.kaogong_digest:
            from lantai.llm.fence import wrap_as_data

            kg_items = self.kaogong_digest
            kg_lines = [f"## Memory Merit & Value Evolution (考功 · {len(kg_items)}):"]
            for idx, item in enumerate(kg_items[:5], 1):
                mid = item.get("memory_id") or ""
                action = item.get("action") or "keep_neutral"
                score = item.get("score")
                score_str = f" [功过分: {score}]" if score is not None else ""
                reason = item.get("reason") or ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                fenced_c = item.get("fenced_content") or ""
                content_display = (
                    fenced_c
                    if fenced_c
                    else wrap_as_data(str(item.get("content", "")), item_id=mid)
                )
                kg_lines.append(
                    f"- [考功·K{idx} ({action}){score_str}] {content_display}{reason_str}"
                )

            sections.insert(0, "\n".join(kg_lines))

        # 三省（ADR-0079）：若有反思自省与健康自愈建议，渲染三省切面
        if self.sanxing_digest:
            from lantai.llm.fence import wrap_as_data

            sx_items = self.sanxing_digest
            sx_lines = [f"## Memory Health Remediation & Reflection (三省 · {len(sx_items)}):"]
            for idx, item in enumerate(sx_items[:5], 1):
                tid = item.get("target_id") or ""
                defect = item.get("defect_type") or "defect"
                action = item.get("recommended_action") or "remedy"
                risk = item.get("risk_level") or "low"
                reason = item.get("reason") or ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                fenced_c = item.get("fenced_content") or ""
                content_display = (
                    fenced_c
                    if fenced_c
                    else wrap_as_data(str(item.get("content", "")), item_id=tid)
                )
                sx_lines.append(
                    f"- [三省·S{idx} ({action}) [缺陷: {defect}] [风险: {risk}]] {content_display}{reason_str}"
                )

            sections.insert(0, "\n".join(sx_lines))

        # 札记（ADR-0080）：若有工作区提纯便签，渲染札记切面（防注入樊篱保护）
        if self.zhaji_digest:
            from lantai.llm.fence import wrap_as_data

            zj = self.zhaji_digest
            sid = zj.get("session_id", "default")
            compact = zj.get("compact_text", "")
            fenced_c = zj.get("fenced_content", "")
            content_display = (
                fenced_c
                if fenced_c
                else (
                    wrap_as_data(str(compact), item_id=f"zhaji-{sid}", score=0.95)
                    if compact
                    else ""
                )
            )
            if content_display:
                zj_lines = [
                    f"## Working Scratchpad & Distilled Notes (札记 · 会话 {sid}):",
                    f"- {content_display}",
                ]
                sections.insert(0, "\n".join(zj_lines))

        # 知命（ADR-0081）：若有生命周期度量或状态变迁，渲染知命切面
        if self.zhiming_digest:
            from lantai.llm.fence import wrap_as_data

            zm_items = self.zhiming_digest
            zm_lines = [f"## Knowledge Lifecycle & Decay State (知命 · {len(zm_items)}):"]
            for idx, item in enumerate(zm_items[:5], 1):
                mid = item.get("memory_id") or ""
                phase = item.get("phase") or item.get("to_phase") or "active"
                eff_conf = item.get("effective_confidence")
                conf_str = f" [有效置信度: {eff_conf}]" if eff_conf is not None else ""
                reason = item.get("reason") or ""
                reason_str = f" - {wrap_as_data(str(reason))}" if reason else ""
                fenced_c = item.get("fenced_content") or ""
                content_display = (
                    fenced_c
                    if fenced_c
                    else wrap_as_data(str(item.get("content", "")), item_id=mid)
                )
                zm_lines.append(
                    f"- [知命·L{idx} ({phase}){conf_str}] {content_display}{reason_str}"
                )

            sections.insert(0, "\n".join(zm_lines))

        # 钩沉（ADR-0082）：若有沉埋记忆打捞或历史语境快照，渲染钩沉切面
        if self.gouchen_digest:
            from lantai.llm.fence import wrap_as_data

            gc = self.gouchen_digest
            total = gc.get("total_dredged") or gc.get("total_count") or 0
            gc_lines = [f"## Sunken Memory Dredge & Historical Context (钩沉 · {total}):"]
            items = gc.get("items") or gc.get("memories") or []
            for idx, item in enumerate(items[:5], 1):
                mid = item.get("memory_id") or ""
                sunken = item.get("sunken_score")
                sunken_str = f" [沉没度: {round(sunken, 3)}]" if sunken is not None else ""
                fenced_c = item.get("fenced_content") or ""
                content_display = (
                    fenced_c
                    if fenced_c
                    else wrap_as_data(str(item.get("content", "")), item_id=mid)
                )
                gc_lines.append(f"- [钩沉·G{idx}{sunken_str}] {content_display}")
            sections.insert(0, "\n".join(gc_lines))

        # 磨勘（ADR-0083）：若有多源证据交叉勘验或可信度自证审计结果，渲染磨勘切面
        if self.mokan_digest:
            from lantai.llm.fence import wrap_as_data

            mk = self.mokan_digest
            total = mk.get("total_audited") or mk.get("total_verified") or 0
            verified_c = mk.get("verified_count", 0)
            disputed_c = mk.get("disputed_count", 0)
            mk_lines = [
                f"## Cross-Verification & Trust Proof (磨勘 · 总计 {total} | 证实 {verified_c} | 争议 {disputed_c}):"
            ]
            items = mk.get("items") or []
            for idx, item in enumerate(items[:5], 1):
                mid = item.get("memory_id") or ""
                status = item.get("verification_status") or "unverified"
                trust = item.get("trust_score")
                trust_str = f" [可信度: {round(trust, 3)}]" if trust is not None else ""
                fenced_c = item.get("fenced_content") or ""
                content_display = (
                    fenced_c
                    if fenced_c
                    else wrap_as_data(str(item.get("content", "")), item_id=mid)
                )
                mk_lines.append(f"- [磨勘·M{idx} ({status}){trust_str}] {content_display}")
            sections.insert(0, "\n".join(mk_lines))

        from lantai.llm.fence import fence_declaration

        decl = fence_declaration()
        if decl:
            header += f"\n> {decl}\n"
        from lantai.core.memory_hints import append_memory_hints

        prompt = header + "\n\n".join(sections)
        if not hint_by_line:
            return prompt
        # Preserve full memory chunks, including embedded newlines, for hint binding.
        chunks = re.split("(" + "|".join(map(re.escape, hint_by_line)) + ")", prompt)
        return "".join(append_memory_hints(chunks, [hint_by_line.get(c, "") for c in chunks]))


class CognitiveContextBuilder:
    """
    从 DB 中按 CognitiveRole 分流拉取记忆，构建结构化认知上下文。

    归属收窄（票 .scratch/readside-gaps/03）：此前 `select(MemoryItem)`
    是全表，而 `content` 一字不漏、还带记忆 ULID `id`——A 调一次
    `/cognitive/context` 就拿到全库最敏感的正文，而这个端点的用途正是
    「把记忆喂给 Agent」，泄漏面直接是模型上下文。三个 handler
    （`/context`、`/context/prompt`、`/summary`）此前一个身份都不取。

    `principal=None` 仅限内部调用（`runtime/middleware.py` 的
    `build_cognitive_summary` 是环境式中间件、`cli/mcp.py` 的工具没有
    调用方身份），按 `"default"` 收敛。
    """

    def __init__(self, db: Session, *, principal=None, namespace: str | None = None):
        self.db = db
        self.principal = principal
        self.namespace = validate_optional_namespace(namespace)

    def _owned_memory_stmt(self):
        """带归属与状态条件的 MemoryItem 查询（票 .scratch/readside-gaps/03）。

        判据复用 `core.acl.viewer_of`，但**可见性口径与票 01/02 刻意
        分歧**：这里是 `user_id == viewer OR user_id IS NULL`。

        分歧的理由是部署事实，不是偏好：真实库 `memoryitem` 650 行里
        629 行 `user_id IS NULL`，4 把 API key 全是 `user_id='default'`
        ——单人部署。照票 01 判「NULL 一律不可见」会让本端点对唯一的真实
        用户返回空上下文，Agent 直接失明；那是把功能修废，不是收窄泄漏。
        NULL 是「未记录」的事实状态，不是「属于所有人」——同
        `memory_service.get_core_memory` 那一支的口径。

        status 过滤（票 review-fixes-2026-10/06）：与全库读侧口径对齐，
        只注入 `status == "active"`——撤回/归档/已巩固的主张不得再进
        Agent 提示词（同 `hybrid.py` 读侧三处的无条件 active 过滤，
        admin 也不例外：retracted 对 admin 同样是"已停止使用"）。
        归档例外白名单若将来有产品诉求，须开票明列。

        lifecycle 过滤（v0.68 票 02）：被更正的旧说（lifecycle_status=superseded）
        不进产物——build() 无问句语境、无「新值在场」可判，直接不进是最小正确
        语义（tables.py 枚举自述 superseded「退出检索」）；历史回看场景不经此
        入口（MCP search 带 as_of 的时效视图才是历史查询面）。刻意与注入面
        `_apply_supersede_guard` 口径不同、不统一：闸丢弃要「superseded 且
        superseded_by 非空且新值在场」，这里无条件排除（DDL NOT NULL
        DEFAULT 'active'，无 NULL 误杀面）。排序与七切面分流不动。
        已退役（retired，枚举语义等同 archived）的知识同样退出当前注入，
        不依赖管道 status 同步归档；weakened 仍可参与排序。

        显式 namespace 和主体授权 lane 是独立 AND 条件，admin/system 也不豁免。
        非管理员同时受 tenant、Agent 私有范围、联邦与 lane 约束；NULL 联邦
        保留历史归属兼容，已绑定联邦行要求租户、用户、联邦完整匹配。
        空分区授权表示没有可读分区。过滤在排序、切面、冲突和追问生成之前生效。
        本入口只构建当前上下文，未到 valid_from 的行不注入；NULL 时间仍保留，
        已过 valid_to 不在本票收紧（ADR-0048 当前态兼容口径）。
        """
        from lantai.core.acl import active_bindings, allowed_lanes
        from lantai.core.time import utcnow

        stmt = select(MemoryItem).where(
            MemoryItem.status == "active",
            MemoryItem.lifecycle_status != LifecycleStatus.SUPERSEDED,
            MemoryItem.lifecycle_status != LifecycleStatus.RETIRED,
            MemoryItem.valid_from.is_(None) | (MemoryItem.valid_from <= utcnow()),
        )
        if self.namespace is not None:
            stmt = stmt.where(MemoryItem.namespace == self.namespace)
        principal = self.principal
        lanes = getattr(principal, "allowed_lanes", None)
        if lanes is not None:
            stmt = stmt.where(MemoryItem.lane.in_(lanes))
        if bool(getattr(principal, "is_admin", False)) or is_system_viewer(principal):
            return stmt
        viewer = viewer_of(principal)
        stmt = stmt.where((MemoryItem.user_id == viewer) | (MemoryItem.user_id.is_(None)))
        tenant = getattr(principal, "tenant_id", None)
        if tenant:
            stmt = stmt.where((MemoryItem.tenant_id == tenant) | MemoryItem.tenant_id.is_(None))
        agent_id = getattr(principal, "agent_id", None)
        if agent_id:
            stmt = stmt.where(
                (MemoryItem.agent_id == agent_id)
                | MemoryItem.agent_id.is_(None)
                | (MemoryItem.shared_scope == "swarm_shared")
            )
        federation_id = getattr(principal, "federation_id", None)
        user_id = getattr(principal, "user_id", None)
        federation_scope = MemoryItem.federation_id.is_(None)
        if federation_id and tenant and user_id:
            federation_scope = federation_scope | (
                (MemoryItem.federation_id == federation_id)
                & (MemoryItem.tenant_id == tenant)
                & (MemoryItem.user_id == user_id)
            )
        stmt = stmt.where(federation_scope)
        if agent_id and active_bindings():
            bound_lanes = allowed_lanes(agent_id) or []
            lanes = (
                bound_lanes if lanes is None else [lane for lane in lanes if lane in bound_lanes]
            )
        if lanes is not None:
            stmt = stmt.where(MemoryItem.lane.in_(lanes))
        return stmt

    @staticmethod
    def _task_relevance(content: str, task: str, task_words: set[str] | None = None) -> float:
        """计算内容与任务的词汇重叠相关度（Jaccard 系数）。

        票 65：jieba 分词（校雠 jiaochou.py 同源口径：cut + strip/lower +
        len>1 过滤单字与标点）——原空白分词下中文整句成单 token，交集恒空、
        Jaccard 恒 0，/cognitive/context 与 /context/prompt 两面排序退化
        纯置信度；英语标点粘着 token（"deploy!"）同病，一并收口。

        task_words（2026-11-24 优化）：`task` 在整次构建里不变，而原实现对
        **每条记忆**都把它重新 `jieba.cut` 一遍（构建是 O(库容) 次分词，
        `/cognitive/context/prompt` 每次请求都走）。调用方算好传入即可；
        不传时按原样自算，保持单测与外部调用的旧行为。
        """
        if task_words is None:
            task_words = _relevant_tokens(task)
        content_words = _relevant_tokens(content)
        if not task_words or not content_words:
            return 0.0
        return len(task_words & content_words) / len(task_words | content_words)

    def build(self, task: str, top_k: int = 12) -> CognitiveContext:
        # top_k 先验（票 61 自审）：拒绝语义须在入口生效——放第 3 步失败切面处
        # 时第 2 步记忆切面已用未校验 top_k 切过一轮（负值各切面恰好为空纯属
        # 巧合，票 66 口径「拒绝而非静默修正」按入口先验执行）
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
            raise ValueError("top_k must be a positive int")
        ctx = CognitiveContext(task=task)

        selected, receipt = load_core_profile(
            self.db, principal=self.principal, namespace=self.namespace
        )
        ctx.shishi_digest = selected or None
        ctx.core_profile_receipt = receipt

        # 1. 拉取归属范围内的 MemoryItem，按综合分（task_relevance + confidence）排序
        memories = self.db.exec(self._owned_memory_stmt()).all()
        from lantai.retrieval.hybrid import _chronos_filter

        memories = _chronos_filter(memories)

        # 任务词集只算一次（原实现每条记忆重切一遍 task，见 `_task_relevance`）
        task_words = _relevant_tokens(task)

        def _score(mem: MemoryItem) -> float:
            relevance = self._task_relevance(mem.content or "", task, task_words)
            confidence = mem.confidence if mem.confidence is not None else 0.0
            return 0.6 * relevance + 0.4 * confidence

        memories_sorted = sorted(memories, key=_score, reverse=True)

        # 2. 按 role 分流到各切面，每切面最多 top_k 条
        from lantai.core.memory_hints import render_memory_hint
        from lantai.core.time import utcnow

        hint_now = utcnow()
        for mem in memories_sorted:
            section_key = _ROLE_TO_SECTION.get(mem.role)
            if section_key is None:
                continue

            target: list = getattr(ctx, section_key)
            if len(target) >= top_k:
                continue

            record = {
                "id": mem.id,
                "content": mem.content,
                "confidence": mem.confidence,
                "role": mem.role,
            }
            # 注入帧带时间（票据 .scratch/inject-frame-time/01）：双轴优先
            # event_time，回落 valid_from；渲染走 core.time.render_event_time
            # 单一真源（粒度 SHELL_HOOK_INJECT_DATE，off 时空串不加 meta）。
            from lantai.core.time import render_event_time

            time_str = render_event_time(
                mem, settings.SHELL_HOOK_INJECT_DATE, settings.SHELL_HOOK_INJECT_TZ
            )
            if time_str:
                record["event_time"] = time_str
            hint = render_memory_hint(
                mem,
                now=hint_now,
                granularity=settings.SHELL_HOOK_INJECT_DATE,
                tz=settings.SHELL_HOOK_INJECT_TZ,
            )
            if hint:
                record["memory_hint"] = hint
            if mem.role == CognitiveRole.PRINCIPLE and isinstance(mem.structure, dict):
                scope = mem.structure.get("scope", {})
                record["scope"] = scope.get("domain", "")

            target.append(record)

        # 3. 拉取 FailureRecord（票 61）：归属收敛 + 排序——
        # 此前全库裸拉、无排序、`failures[:top_k]` 负值反向切片把最旧失败
        # 喂进 prompt。口径同 `_owned_memory_stmt`：viewer_of 收敛
        # （None→"default"），租户按调用身份收窄，NULL 老行保留兼容；admin/system 全量；
        # 按 created_at 降序取最新 k 条（NULL created_at 沉底——旧行「未记录」
        # 不冒充最新）；top_k 拒绝语义已在 build() 入口先验。
        failures_stmt = select(FailureRecord)
        principal = self.principal
        if not (bool(getattr(principal, "is_admin", False)) or is_system_viewer(principal)):
            viewer = viewer_of(principal)
            failures_stmt = failures_stmt.where(
                (FailureRecord.user_id == viewer) | (FailureRecord.user_id.is_(None))
            )
            tenant = getattr(principal, "tenant_id", None)
            if tenant is not None:
                failures_stmt = failures_stmt.where(
                    (FailureRecord.tenant_id == tenant) | FailureRecord.tenant_id.is_(None)
                )
        # FailureRecord 没有 namespace/lane/agent，不能替它推定细分归属。
        lanes = getattr(principal, "allowed_lanes", None)
        agent = getattr(principal, "agent_id", None)
        failures = []
        if self.namespace is None and lanes is None and agent is None:
            failures = self.db.exec(failures_stmt).all()
        # NULL created_at 沉底（created_at 有 default_factory，实践中难触达；
        # 边角防御：min 表示「最旧」，reverse 后排最后）
        failures.sort(key=lambda f: f.created_at or datetime.min.replace(tzinfo=UTC), reverse=True)
        for f in failures[:top_k]:
            ctx.failures.append(
                {
                    "id": f.id,
                    "task": f.task,
                    "action": f.action,
                    "content": f.lesson or f.actual,
                    "severity": f.severity,
                }
            )

        # 4. 探颐并陈与主动探针：Level 1 并列展示分歧，Level 2 只生成温和求证建议。
        ctx.conflicts = []
        surface_conflicts = getattr(settings, "COGNITION_CONFLICTS_SURFACING_ENABLED", True)
        generate_probes = getattr(settings, "ENABLE_PROACTIVE_PROBING", True)
        selected_mem_ids = {
            item["id"]
            for section in ("facts", "experience", "beliefs", "rules", "principles", "memories")
            for item in getattr(ctx, section, [])
            if isinstance(item, dict) and item.get("id")
        }

        if selected_mem_ids and (surface_conflicts or generate_probes):
            from lantai.models.tables import ConflictEvent
            from lantai.security.injection_guard import is_blocked_by_injection_guard
            from lantai.services.conflict_service import _visible_conflict_ids

            # 属主可见性过滤（宁漏不放）
            visible_cids = _visible_conflict_ids(self.db, self.principal)
            safe_candidates = []
            if visible_cids is None or visible_cids:
                q = (
                    select(ConflictEvent)
                    .where(
                        ConflictEvent.status == "open",
                        ConflictEvent.memory_id.in_(selected_mem_ids),
                    )
                    .order_by(ConflictEvent.created_at.desc())
                )
                if visible_cids is not None:
                    q = q.where(ConflictEvent.id.in_(visible_cids))

                max_conflicts = getattr(settings, "COGNITION_CONFLICTS_MAX_IN_CONTEXT", 3)
                mem_content_map = {m.id: (m.content or "") for m in memories if hasattr(m, "id")}
                candidates = self.db.exec(q.limit(max_conflicts * 2)).all()
                for conf in candidates:
                    incoming_ref = conf.incoming_ref or ""
                    # 獬豸防注入护栏：命中的新说法既不并陈，也不生成追问。
                    if is_blocked_by_injection_guard(incoming_ref):
                        continue
                    safe_candidates.append(conf)

                    if surface_conflicts and len(ctx.conflicts) < max_conflicts:
                        ctx.conflicts.append(
                            {
                                "id": conf.id,
                                "memory_id": conf.memory_id,
                                "incoming_ref": incoming_ref,
                                "rule_name": conf.rule_name,
                                "kind": conf.kind,
                                "status": conf.status,
                                "memory_content": mem_content_map.get(conf.memory_id, ""),
                                "source": conf.detail or {},
                                "created_at": conf.created_at,
                            }
                        )

            if generate_probes:
                from lantai.cognition.tanyi import TanyiProbingEngine

                max_conflicts = getattr(settings, "COGNITION_CONFLICTS_MAX_IN_CONTEXT", 3)
                selected_memories = [
                    m
                    for m in memories
                    if m.id in selected_mem_ids
                    and m.role == CognitiveRole.OBSERVATION
                    and 0.3 <= float(m.confidence or 0.0) <= 0.6
                ]
                probes = TanyiProbingEngine().generate_probes(
                    query=task,
                    recalled_memories=selected_memories,
                    unresolved_conflicts=safe_candidates,
                    session=self.db,
                    principal=self.principal,
                    limit=min(5, max_conflicts),
                )
                ctx.clarification_probes = [probe.to_dict() for probe in probes]

        return ctx
