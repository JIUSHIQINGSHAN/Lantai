"""起居注（Qijuzhu）时序记忆脉络与每日全息纪事引擎 (ADR-0066)。

典籍出处：《汉书·艺文志》「古之人君，左史记言，右史记事」，逐日详录言行得失、政事变迁，为国史实录之源。
解决痛点：
1. 突破既有静态粗粒度每日盘点（digest_worker.py）仅离线生成纯指标 Markdown 的局限；
2. 构建多源认知变迁事件流（Chronicle Stream: 记忆摄入/规则确立/卷宗里程碑/提案演化）；
3. 提供全息日度简报与滑动时间轴脉络，正文由樊篱（wrap_as_data）防注入围栏严密包裹；
4. 严格落实行级租户与属主安全隔离（宁 miss 不脏写）。
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from lantai.core.auth import Principal
from lantai.core.time import ensure_aware, iso_utc, local_day_window_utc, utcnow
from lantai.llm.fence import wrap_as_data
from lantai.models.tables import (
    ConflictEvent,
    Dossier,
    MemoryCheckpoint,
    MemoryItem,
    MemoryProposal,
)
from lantai.storage import db


@dataclass
class ChronicleEvent:
    """起居注单项认知事件条目。"""

    event_type: str  # memory/rule/dossier/proposal/conflict lifecycle event
    timestamp: datetime
    title: str
    detail: str
    ref_id: str
    meta: dict[str, Any] = field(default_factory=dict)
    cluster_id: str | None = None
    event_time: datetime | None = None
    event_time_precision: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "timestamp": iso_utc(self.timestamp),
            "title": self.title,
            "detail": self.detail,
            "ref_id": self.ref_id,
            "meta": self.meta,
            "cluster_id": self.cluster_id,
            "event_time": iso_utc(self.event_time) or None,
            "event_time_precision": self.event_time_precision or None,
        }


class QijuzhuEngine:
    """起居注·时序记忆脉络与每日全息纪事聚合引擎。"""

    def __init__(
        self,
        session: Session | None = None,
        principal: Principal | None = None,
    ):
        self.session = session
        self.principal = principal

    def _check_memory_access(self, item: MemoryItem) -> bool:
        """MemoryItem 租户与 ACL 权限校验（宁 miss 不脏写）。"""
        if self.principal is None:
            return True
        if getattr(self.principal, "is_admin", False):
            return True
        if (
            self.principal.tenant_id
            and item.tenant_id
            and item.tenant_id != self.principal.tenant_id
        ):
            return False
        user_id = self.principal.user_id
        if user_id and item.user_id and item.user_id != user_id:
            return False
        if self.principal.allowed_lanes is not None:
            return item.lane in self.principal.allowed_lanes
        return True

    def _check_dossier_access(self, dossier: Dossier) -> bool:
        """Dossier 租户与属主校验。"""
        if self.principal is None:
            return True
        if getattr(self.principal, "is_admin", False):
            return True
        if (
            self.principal.tenant_id
            and dossier.tenant_id
            and dossier.tenant_id != self.principal.tenant_id
        ):
            return False
        user_id = self.principal.user_id
        if user_id and dossier.user_id:
            return dossier.user_id == user_id
        return True

    def _check_proposal_access(self, proposal: MemoryProposal) -> bool:
        """MemoryProposal 租户与属主校验。"""
        if self.principal is None:
            return True
        if getattr(self.principal, "is_admin", False):
            return True
        if (
            self.principal.tenant_id
            and proposal.tenant_id
            and proposal.tenant_id != self.principal.tenant_id
        ):
            return False
        user_id = self.principal.user_id
        if user_id and proposal.user_id:
            return proposal.user_id == user_id
        return True

    @staticmethod
    def _local_timestamp(timestamp: datetime) -> datetime:
        return ensure_aware(timestamp) or utcnow()

    def _fetch_events_between(
        self,
        session: Session,
        start_time: datetime,
        end_time: datetime,
    ) -> list[ChronicleEvent]:
        """抓取指定时间窗口内的多源认知演进事件。"""
        events: list[ChronicleEvent] = []

        # 1. 记忆条目事件（含普通记忆与程序铁律）
        mem_q = select(MemoryItem).where(
            MemoryItem.created_at >= start_time,
            MemoryItem.created_at < end_time,
        )
        memories = session.exec(mem_q).all()
        for m in memories:
            if not self._check_memory_access(m):
                continue
            is_rule = m.lane == "rule" or m.decay_class == "procedural"
            ev_type = "rule_established" if is_rule else "memory_ingested"
            title = "确立程序铁律" if is_rule else "摄入事实"
            safe_detail = wrap_as_data(m.content, item_id=m.id)
            events.append(
                ChronicleEvent(
                    event_type=ev_type,
                    timestamp=m.created_at,
                    title=title,
                    detail=safe_detail,
                    ref_id=m.id,
                    meta={"lane": m.lane, "decay_class": m.decay_class, "importance": m.importance},
                    event_time=m.event_time,
                    event_time_precision=m.event_time_precision,
                )
            )

        # A checkpoint is a recorded cognitive revision; its source memory owns its ACL.
        checkpoint_q = (
            select(MemoryCheckpoint, MemoryItem)
            .join(MemoryItem, MemoryItem.id == MemoryCheckpoint.memory_id)
            .where(
                MemoryCheckpoint.created_at >= start_time,
                MemoryCheckpoint.created_at < end_time,
            )
        )
        for checkpoint, source in session.exec(checkpoint_q).all():
            if not self._check_memory_access(source):
                continue
            change = json.dumps(
                {"before": checkpoint.before, "after": checkpoint.after},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            events.append(
                ChronicleEvent(
                    event_type="memory_revised",
                    timestamp=checkpoint.created_at,
                    title="记忆修订",
                    detail=wrap_as_data(change, item_id=checkpoint.id),
                    ref_id=checkpoint.id,
                    meta={
                        "memory_id": checkpoint.memory_id,
                        "version": checkpoint.version,
                        "trigger": checkpoint.trigger,
                    },
                    event_time=source.event_time,
                    event_time_precision=source.event_time_precision,
                )
            )

        # 2. 卷宗推进事件（Dossier）
        dos_q = select(Dossier).where(
            or_(
                and_(Dossier.created_at >= start_time, Dossier.created_at < end_time),
                and_(Dossier.updated_at >= start_time, Dossier.updated_at < end_time),
            )
        )
        for d in session.exec(dos_q).all():
            if not self._check_dossier_access(d):
                continue
            milestones_done = [ms for ms in (d.milestones or []) if ms.get("status") == "done"]
            ms_text = f"完成 {len(milestones_done)} 个里程碑" if milestones_done else "规划中"
            dos_detail = f"卷宗目标: {d.goal} | 进展: {ms_text}"
            timestamps = [(d.created_at, "created")]
            if d.updated_at != d.created_at:
                timestamps.append((d.updated_at, "updated"))
            for timestamp, phase in timestamps:
                if not start_time <= timestamp < end_time:
                    continue
                event_detail = "卷宗已创建" if phase == "created" else dos_detail
                meta = {"phase": phase}
                if phase == "updated":
                    meta.update({"status": d.status, "milestone_count": len(d.milestones or [])})
                events.append(
                    ChronicleEvent(
                        event_type="dossier_milestone",
                        timestamp=timestamp,
                        title="卷宗情境推进",
                        detail=wrap_as_data(event_detail, item_id=d.id),
                        ref_id=d.id,
                        meta=meta,
                    )
                )

        # 3. 提案应用事件（MemoryProposal）
        prop_q = select(MemoryProposal).where(
            or_(
                and_(MemoryProposal.created_at >= start_time, MemoryProposal.created_at < end_time),
                and_(MemoryProposal.decided_at >= start_time, MemoryProposal.decided_at < end_time),
                and_(MemoryProposal.applied_at >= start_time, MemoryProposal.applied_at < end_time),
            )
        )
        for p in session.exec(prop_q).all():
            if not self._check_proposal_access(p):
                continue
            title = "知识提案状态变更"
            detail = wrap_as_data(p.reason or "知识演化提案", item_id=p.id)
            has_lifecycle_timestamps = p.decided_at is not None or p.applied_at is not None
            if start_time <= p.created_at < end_time:
                # Preserve the legacy one-row shape when the database has no
                # separate decision/application timestamp.
                created_type = (
                    "proposal_applied"
                    if p.status == "applied" and not has_lifecycle_timestamps
                    else "proposal_created"
                )
                events.append(
                    ChronicleEvent(
                        event_type=created_type,
                        timestamp=p.created_at,
                        title=title,
                        detail=detail,
                        ref_id=p.id,
                        meta={
                            "proposal_type": p.proposal_type,
                            "status": p.status,
                            "phase": "created",
                        },
                    )
                )
            if p.decided_at is not None and start_time <= p.decided_at < end_time:
                events.append(
                    ChronicleEvent(
                        event_type="proposal_decided",
                        timestamp=p.decided_at,
                        title=title,
                        detail=detail,
                        ref_id=p.id,
                        meta={
                            "proposal_type": p.proposal_type,
                            "status": p.status,
                            "phase": "decided",
                        },
                    )
                )
            if p.applied_at is not None and start_time <= p.applied_at < end_time:
                events.append(
                    ChronicleEvent(
                        event_type="proposal_applied",
                        timestamp=p.applied_at,
                        title=title,
                        detail=detail,
                        ref_id=p.id,
                        meta={
                            "proposal_type": p.proposal_type,
                            "status": p.status,
                            "phase": "applied",
                        },
                    )
                )

        conflict_q = (
            select(ConflictEvent, MemoryItem)
            .join(MemoryItem, MemoryItem.id == ConflictEvent.memory_id)
            .where(
                or_(
                    and_(
                        ConflictEvent.created_at >= start_time,
                        ConflictEvent.created_at < end_time,
                    ),
                    and_(
                        ConflictEvent.resolved_at >= start_time,
                        ConflictEvent.resolved_at < end_time,
                    ),
                )
            )
        )
        for conflict, source in session.exec(conflict_q).all():
            if not self._check_memory_access(source):
                continue
            is_resolved = conflict.status in {"resolved", "dismissed"}
            if conflict.resolved_at == conflict.created_at and is_resolved:
                timestamps = [(conflict.created_at, "arbitrated")]
            else:
                timestamps = [(conflict.created_at, "open")]
                if is_resolved and conflict.resolved_at is not None:
                    timestamps.append((conflict.resolved_at, "arbitrated"))
            for timestamp, phase in timestamps:
                if not start_time <= timestamp < end_time:
                    continue
                event_status = conflict.status if phase == "arbitrated" else "open"
                phase_detail = (
                    f"冲突规则: {conflict.rule_name} | 触发: {conflict.incoming_ref} "
                    f"| 状态: {event_status}"
                )
                events.append(
                    ChronicleEvent(
                        event_type="conflict_arbitrated"
                        if phase == "arbitrated"
                        else "conflict_open",
                        timestamp=timestamp,
                        title="参商裁决" if phase == "arbitrated" else "参商冲突待决",
                        detail=wrap_as_data(phase_detail, item_id=conflict.id),
                        ref_id=conflict.id,
                        meta={
                            "memory_id": conflict.memory_id,
                            "rule_name": conflict.rule_name,
                            "status": event_status,
                            "current_status": conflict.status,
                            "phase": phase,
                        },
                    )
                )

        return events

    @staticmethod
    def _event_type_counts(events: list[ChronicleEvent]) -> dict[str, int]:
        return dict(sorted(Counter(event.event_type for event in events).items()))

    @staticmethod
    def _event_key(event: ChronicleEvent) -> str:
        """Return a stable key even when one record emits multiple lifecycle events."""
        phase = str(event.meta.get("phase", ""))
        return f"{event.event_type}:{event.ref_id}:{phase}:{iso_utc(event.timestamp)}"

    @staticmethod
    def _temporal_facets(
        events: list[ChronicleEvent], *, event_axis: bool = False
    ) -> list[dict[str, Any]]:
        grouped: dict[str, list[tuple[ChronicleEvent, datetime]]] = defaultdict(list)
        for event in events:
            timestamp = event.event_time if event_axis else event.timestamp
            if timestamp is None:
                continue
            normalized = QijuzhuEngine._local_timestamp(timestamp)
            local_day = normalized.astimezone().date().strftime("%Y-%m-%d")
            grouped[local_day].append((event, normalized))

        facets = []
        for day in sorted(grouped, reverse=True):
            bucket = sorted(
                grouped[day],
                key=lambda pair: (pair[1], pair[0].event_type, pair[0].ref_id),
            )
            bucket_events = [event for event, _ in bucket]
            facet = {
                "date": day,
                "event_count": len(bucket),
                "event_type_counts": QijuzhuEngine._event_type_counts(bucket_events),
                "lanes": sorted(
                    {str(event.meta["lane"]) for event in bucket_events if event.meta.get("lane")}
                ),
                "first_event_at": iso_utc(bucket[0][1]),
                "last_event_at": iso_utc(bucket[-1][1]),
            }
            if event_axis:
                facet["event_time_precision_counts"] = dict(
                    sorted(
                        Counter(
                            event.event_time_precision or "unspecified" for event in bucket_events
                        ).items()
                    )
                )
            facets.append(facet)
        return facets

    @staticmethod
    def _cluster_events(
        events: list[ChronicleEvent], *, gap_minutes: int = 180
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        chronological = sorted(
            events,
            key=lambda item: (
                QijuzhuEngine._local_timestamp(item.timestamp),
                item.event_type,
                item.ref_id,
                str(item.meta.get("phase", "")),
            ),
        )
        if not chronological:
            return [], {}
        gap = timedelta(minutes=max(1, int(gap_minutes)))
        groups: list[list[ChronicleEvent]] = [[chronological[0]]]
        for event in chronological[1:]:
            event_time = QijuzhuEngine._local_timestamp(event.timestamp)
            previous_time = QijuzhuEngine._local_timestamp(groups[-1][-1].timestamp)
            same_local_day = event_time.astimezone().date() == previous_time.astimezone().date()
            if same_local_day and event_time - previous_time <= gap:
                groups[-1].append(event)
            else:
                groups.append([event])

        clusters = []
        assignment: dict[str, str] = {}
        for index, group in enumerate(groups, 1):
            cluster_id = f"cluster-{index:04d}"
            counts = Counter(event.event_type for event in group)
            clusters.append(
                {
                    "cluster_id": cluster_id,
                    "event_ids": [QijuzhuEngine._event_key(event) for event in group],
                    "event_count": len(group),
                    "event_type_counts": dict(sorted(counts.items())),
                    "dominant_event_type": min(counts, key=lambda kind: (-counts[kind], kind)),
                    "start": iso_utc(group[0].timestamp),
                    "end": iso_utc(group[-1].timestamp),
                }
            )
            assignment.update({QijuzhuEngine._event_key(event): cluster_id for event in group})
        return clusters, assignment

    @staticmethod
    def _decorate_events(
        events: list[ChronicleEvent], assignment: dict[str, str]
    ) -> list[dict[str, Any]]:
        for event in events:
            event.cluster_id = assignment.get(QijuzhuEngine._event_key(event))
        return [event.to_dict() for event in events]

    def get_daily_chronicle(
        self,
        date: str | date | None = None,
        detail_level: str = "summary",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """获取指定日期的全息起居注纪事。

        Args:
            date: 日期字符串 (YYYY-MM-DD) 或 date 对象，默认今日。
            detail_level: "summary" 或 "full"。
            now: 冻结时钟注入缝（测试用；生产缺省 = 实时）。
        """
        # 票 67：with 语义，返回即关（对齐 diben 样板；本体挪 _get_daily_chronicle 单轨）
        if self.session is not None:
            return self._get_daily_chronicle(self.session, date, detail_level, now)
        with db.get_session() as session:
            return self._get_daily_chronicle(session, date, detail_level, now)

    def _get_daily_chronicle(
        self,
        session: Session,
        date: str | date | None,
        detail_level: str,
        now: datetime | None,
    ) -> dict[str, Any]:
        """单轨实现（会话由调用方管理生命周期）。"""
        target_date: date
        if date is None:
            # 票 32：「今日」按本地墙钟日——库存 UTC、报表按使用者日界
            # （core/time.local_day_window_utc 同一裁决）；UTC 日历日会把
            # 北京 00:00–08:00 的活动落进昨天的纪事。
            reference = ensure_aware(now or utcnow())
            target_date = reference.astimezone().date()
        elif isinstance(date, str):
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
        else:
            target_date = date

        # 票 32：显式日期同样按本地日→UTC 窗口（与每日盘点同一日界）
        start_time, end_time = local_day_window_utc(target_date)

        events = self._fetch_events_between(session, start_time, end_time)
        # 按时间正序
        events.sort(key=lambda x: (x.timestamp, x.event_type, x.ref_id))
        clusters, assignment = self._cluster_events(events)
        previous_start, previous_end = local_day_window_utc(target_date - timedelta(days=1))
        previous_events = self._fetch_events_between(session, previous_start, previous_end)

        # 统计度量指标
        total_events = len(events)
        new_memories = sum(
            1 for e in events if e.event_type in ("memory_ingested", "rule_established")
        )
        rules_established = sum(1 for e in events if e.event_type == "rule_established")
        dossier_events = sum(1 for e in events if e.event_type == "dossier_milestone")
        proposals_applied = sum(1 for e in events if e.event_type == "proposal_applied")
        event_type_counts = self._event_type_counts(events)
        previous_type_counts = self._event_type_counts(previous_events)
        event_type_delta = {
            kind: event_type_counts.get(kind, 0) - previous_type_counts.get(kind, 0)
            for kind in sorted(set(event_type_counts) | set(previous_type_counts))
        }
        cognitive_delta = {
            "previous_date": (target_date - timedelta(days=1)).strftime("%Y-%m-%d"),
            "previous_event_count": len(previous_events),
            "event_count_delta": len(events) - len(previous_events),
            "event_type_delta": event_type_delta,
        }
        temporal_facets = self._temporal_facets(events)
        event_time_facets = self._temporal_facets(events, event_axis=True)
        temporal_span = {
            "start": iso_utc(events[0].timestamp) if events else "",
            "end": iso_utc(events[-1].timestamp) if events else "",
        }
        event_times = [
            self._local_timestamp(event.event_time) for event in events if event.event_time
        ]
        event_time_span = {
            "start": iso_utc(min(event_times)) if event_times else "",
            "end": iso_utc(max(event_times)) if event_times else "",
        }
        lane_counts = Counter(str(e.meta["lane"]) for e in events if e.meta.get("lane"))
        lanes = sorted(lane_counts)
        dominant_lanes = (
            sorted(
                lane for lane, count in lane_counts.items() if count == max(lane_counts.values())
            )
            if lane_counts
            else []
        )

        summary_parts = [
            f"{target_date.strftime('%Y-%m-%d')} 全息纪事共记录 {total_events} 项变迁",
            f"新摄入记忆 {new_memories} 条",
        ]
        if rules_established > 0:
            summary_parts.append(f"确立操作铁律 {rules_established} 条")
        if dossier_events > 0:
            summary_parts.append(f"卷宗情境流转 {dossier_events} 起")
        if proposals_applied > 0:
            summary_parts.append(f"演化生效提案 {proposals_applied} 项")
        memories_revised = event_type_counts.get("memory_revised", 0)
        conflicts_arbitrated = event_type_counts.get("conflict_arbitrated", 0)
        if memories_revised > 0:
            summary_parts.append(f"修订既有记忆 {memories_revised} 项")
        if conflicts_arbitrated > 0:
            summary_parts.append(f"完成冲突裁决 {conflicts_arbitrated} 项")

        metrics = {
            "total_events": total_events,
            "new_memories": new_memories,
            "rules_established": rules_established,
            "dossier_events": dossier_events,
            "proposals_applied": proposals_applied,
            "conflicts_arbitrated": conflicts_arbitrated,
            "memories_revised": memories_revised,
            "event_type_counts": event_type_counts,
            "cluster_count": len(clusters),
            "temporal_span": temporal_span,
            "event_time_span": event_time_span,
            "lanes": lanes,
        }
        return {
            "date": target_date.strftime("%Y-%m-%d"),
            "summary": " · ".join(summary_parts),
            "holographic_summary": {
                "headline": " · ".join(summary_parts),
                "event_type_counts": event_type_counts,
                "temporal_span": temporal_span,
                "event_time_span": event_time_span,
                "event_time_facets": event_time_facets,
                "cognitive_delta": cognitive_delta,
                "dominant_lanes": dominant_lanes,
                "cluster_count": len(clusters),
            },
            "metrics": metrics,
            "temporal_facets": temporal_facets,
            "event_time_facets": event_time_facets,
            "facets": temporal_facets,
            "cognitive_delta": cognitive_delta,
            "clusters": clusters,
            "chronicle_events": self._decorate_events(events, assignment),
            "detail_level": detail_level,
            "generated_at": iso_utc(utcnow()),
        }

    def get_timeline(
        self,
        days: int = 3,
        limit: int = 50,
        now: datetime | None = None,
        cluster_gap_minutes: int = 180,
    ) -> dict[str, Any]:
        """获取滑动时间窗口内的时序记忆脉络事件流。

        Args:
            days: 回溯滑动天数，默认 3 天。
            limit: 最大返回事件数。
        """
        if self.session is not None:
            return self._get_timeline(self.session, days, limit, now, cluster_gap_minutes)
        with db.get_session() as session:  # 票 67
            return self._get_timeline(session, days, limit, now, cluster_gap_minutes)

    def _get_timeline(
        self,
        session: Session,
        days: int,
        limit: int,
        now: datetime | None,
        cluster_gap_minutes: int,
    ) -> dict[str, Any]:
        """单轨实现（会话由调用方管理生命周期）。"""
        reference = self._local_timestamp(now or utcnow())
        start_time = reference - timedelta(days=days)

        events = self._fetch_events_between(
            session,
            start_time,
            reference,
        )
        # 时间倒序排布（最近事件置顶）
        events.sort(key=lambda x: (x.timestamp, x.event_type, x.ref_id), reverse=True)
        truncated_events = events[:limit]
        clusters, assignment = self._cluster_events(
            truncated_events,
            gap_minutes=cluster_gap_minutes,
        )
        clusters.sort(key=lambda item: item["start"], reverse=True)
        facets = self._temporal_facets(truncated_events)
        event_time_facets = self._temporal_facets(truncated_events, event_axis=True)

        return {
            "days": days,
            "cluster_gap_minutes": cluster_gap_minutes,
            "total_matched": len(events),
            "events": self._decorate_events(truncated_events, assignment),
            "clusters": clusters,
            "temporal_facets": facets,
            "event_time_facets": event_time_facets,
            "facets": facets,
            "window_start": iso_utc(start_time),
            "window_end": iso_utc(reference),
        }
