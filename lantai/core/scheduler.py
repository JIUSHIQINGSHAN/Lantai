from datetime import UTC, datetime, timedelta
from functools import partial

from apscheduler.jobstores.memory import MemoryJobStore

from lantai.core.logger import logger
from lantai.core.scheduler_loop import RecoveringScheduler as BackgroundScheduler
from lantai.core.settings import settings

_scheduler: BackgroundScheduler | None = None

# F8: worker 上次运行时间记录（供 /stats 暴露；观察期保底 v8 起同时落库持久化）
WORKER_LAST_RUN: dict[str, str] = {}

# 每日 cron 任务分钟位（启动补跑与 cron 注册共用一处，改调度点不用同步改两处）
# 票 31：digest 触发点 UTC 15:55 = 本地(Asia/Shanghai) 23:55——贴近它所报告
# 本地日的日界（早晨触发只覆盖当天前几小时，触发后到达的数据永远缺席当日报告）。
_DIGEST_CRON_MINUTE = 55
_REFLECT_CRON_MINUTE = 1


def _last_run_from_db(name: str) -> str | None:
    """读 DB 持久化的上次运行时间；异常降级返回 None（不影响运行）。"""
    try:
        from sqlalchemy import text

        from lantai.storage.db import get_session

        with get_session() as s:
            row = s.exec(
                text("SELECT last_run_utc FROM scheduler_run WHERE name=:n"), params={"n": name}
            ).first()
            return row[0] if row else None
    except Exception:
        return None


def record_run(name: str) -> None:
    """记录 worker 本次运行完成时间：内存（/stats 即时）+ DB（重启不丢）。"""
    from lantai.core.time import iso_utc, utcnow

    stamp = iso_utc(utcnow())
    WORKER_LAST_RUN[name] = stamp
    try:
        from sqlalchemy import text

        from lantai.storage.db import get_session

        with get_session() as s:
            s.exec(
                text(
                    "INSERT INTO scheduler_run(name, last_run_utc) "
                    "VALUES(:n, :t) ON CONFLICT(name) "
                    "DO UPDATE SET last_run_utc=:t"
                ),
                params={"n": name, "t": stamp},
            )
            s.commit()
    except Exception:
        # L5（票 16）：落库失败不得静默吞——留痕（内存态兜底保留，/stats 仍可用）
        logger.exception("record_run 落库失败（name=%s，内存态兜底保留）", name)


def get_last_run(name: str) -> str | None:
    """上次运行时间：DB 为准，内存兜底（首次重启前 DB 尚未写入时）。"""
    return _last_run_from_db(name) or WORKER_LAST_RUN.get(name)


def scheduler_health() -> dict:
    """只读内存快照；公开探针也可安全调用，不查库、不等调度锁。"""
    current = _scheduler
    configured = bool(settings.LANTAI_RUN_SCHEDULER)
    if current is not None and hasattr(current, "loop_status"):
        status = current.loop_status()
    else:
        thread = getattr(current, "_thread", None)
        alive = bool(thread is not None and thread.is_alive())
        status = {
            "running": bool(current is not None and current.running and alive),
            "thread_alive": alive,
            "healthy": False,
            "reason": "not_started" if current is None else "unobserved",
            "last_tick_at": None,
            "last_progress_at": None,
            "progress_age_seconds": None,
            "stale_after_seconds": BackgroundScheduler.LOOP_STALE_SECONDS
            if hasattr(BackgroundScheduler, "LOOP_STALE_SECONDS")
            else None,
            "error_count": 0,
            "consecutive_errors": 0,
            "last_error": None,
            "last_error_at": None,
            "retry_delay_seconds": 0.0,
        }
    if not configured:
        status = {**status, "healthy": True, "reason": "disabled"}
    return {**status, "configured": configured}


def is_running() -> bool:
    """运行标志与实际线程均存活；完整循环进展另由 scheduler_health 判定。"""
    return scheduler_health()["running"]


def scheduler_status() -> dict:
    """调度活性与作业清单；拿不到调度锁时清单标为不可用，绝不阻塞探针。"""
    from lantai.core.time import iso_utc

    current = _scheduler
    status = scheduler_health()
    jobs = []
    available = True
    now = datetime.now(UTC)
    lock = getattr(current, "_jobstores_lock", None)
    acquired = lock is None or lock.acquire(blocking=False)
    try:
        if not acquired:
            available = False
        elif current is not None:
            for job in current.get_jobs():
                next_run = job.next_run_time
                if next_run is not None and next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=UTC)
                jobs.append(
                    {
                        "id": job.id,
                        "name": getattr(job, "name", job.id),
                        "trigger": str(job.trigger),
                        "next_run_time": iso_utc(next_run) or None,
                        "next_run_in_seconds": (
                            round((next_run - now).total_seconds(), 1) if next_run else None
                        ),
                        "paused": next_run is None,
                    }
                )
    except Exception:
        available = False
        logger.exception("读取调度器作业清单失败（清单标为不可用）")
    finally:
        if lock is not None and acquired:
            lock.release()
    jobs.sort(
        key=lambda row: (
            row["next_run_in_seconds"] is None,
            row["next_run_in_seconds"] or 0,
            row["id"],
        )
    )
    return {
        **status,
        "jobs_available": available,
        "job_count": len(jobs),
        "jobs": jobs,
    }


def worker_staleness(
    name: str,
    *,
    period_seconds: int,
    last_run: datetime | None,
    now: datetime | None = None,
    process_started_at: datetime | None = None,
    grace_factor: float | None = None,
    critical_factor: float | None = None,
) -> dict:
    """worker 逾期判定（纯函数，司天与案牍共用同一口径）。

    规则（与案牍 `runtime_status` 投影一致）：
    - 基线 = 上次运行时间，缺失则退到进程启动时间（宁保守不误报）；
    - 宽限 = max(周期 × grace_factor, 15 分钟)，吸收调度抖动；
    - 超过基线 + 周期 + 宽限 = overdue；超过 critical_factor 个完整周期 = critical。
    """
    from lantai.core.time import iso_utc, utcnow

    grace_ratio = (
        float(settings.MONITOR_WORKER_GRACE_FACTOR) if grace_factor is None else float(grace_factor)
    )
    critical_ratio = (
        float(settings.MONITOR_WORKER_CRITICAL_FACTOR)
        if critical_factor is None
        else float(critical_factor)
    )
    now = now or utcnow()
    period = timedelta(seconds=max(1, int(period_seconds)))
    grace = max(period * grace_ratio, timedelta(minutes=15))
    baseline = last_run or process_started_at
    if baseline is None:
        return {
            "name": name,
            "period_seconds": int(period.total_seconds()),
            "last_run": None,
            "last_run_age_seconds": None,
            "baseline": None,
            "due_at": None,
            "overdue": False,
            "overdue_seconds": 0.0,
            "critical": False,
            "status": "unknown",
        }
    due = baseline + period + grace
    elapsed = now - baseline
    overdue = now > due
    critical = bool(overdue and elapsed > period * critical_ratio)
    if not overdue:
        status = "ok" if last_run is not None else "never"
    else:
        status = "critical" if critical else "overdue"
    return {
        "name": name,
        "period_seconds": int(period.total_seconds()),
        "last_run": iso_utc(last_run) or None,
        "last_run_age_seconds": (
            round((last_run - now).total_seconds() * -1, 1) if last_run else None
        ),
        "baseline": iso_utc(baseline),
        "due_at": iso_utc(due),
        "overdue": bool(overdue),
        "overdue_seconds": round(max(0.0, (now - due).total_seconds()), 1),
        "critical": critical,
        "status": status,
    }


def _parse_utc_iso(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def _most_recent_daily_fire(now: datetime, cron_hour: int, cron_minute: int) -> datetime:
    """最近一次已到点的每日调度时刻（UTC）：now 未到今日触发点则取昨日。"""
    today_fire = now.replace(hour=cron_hour, minute=cron_minute, second=0, microsecond=0)
    return today_fire if now >= today_fire else today_fire - timedelta(days=1)


def should_catch_up(
    name: str,
    cron_hour: int,
    cron_minute: int = 0,
    now: datetime | None = None,
    last_run: str | None = None,
) -> bool:
    """每日 cron 任务漏跑判定（观察期保底）：上次运行早于最近一次已到点的
    调度时间 → 需补跑。未记录/无法解析按未跑处理（宁补跑不静默缺样本）。"""
    if last_run is None:
        last_run = get_last_run(name)
    now = now or datetime.now(UTC)
    most_recent_fire = _most_recent_daily_fire(now, cron_hour, cron_minute)
    if last_run is None:
        return True
    last_dt = _parse_utc_iso(last_run)
    if last_dt is None:
        return True
    return last_dt < most_recent_fire


def _catch_up_daily_jobs(now: datetime | None = None) -> None:
    """启动补跑：每日 cron 任务错过调度点（进程当时未运行）时补跑一次，
    观察期样本不因重启/关机断档。

    now 参数供测试注入冻结时钟（生产调用缺省 = 实时）。
    """
    if _scheduler is None:
        return
    now = now or datetime.now(UTC)
    jobs = []
    if settings.DIGEST_ENABLED:
        from lantai.workers.digest_worker import run_digest_once

        # 票 31：补跑锚定错过触发点所报告的本地日（触发点 UTC 换系统本地日，
        # 与 _local_day_window_utc 同一口径），不锚启动时刻——否则错过的那日
        # 数据会被写成启动日残报。
        fire_utc = _most_recent_daily_fire(now, settings.DIGEST_CRON_HOUR, _DIGEST_CRON_MINUTE)
        jobs.append(
            (
                "digest",
                partial(run_digest_once, day=fire_utc.astimezone().date()),
                settings.DIGEST_CRON_HOUR,
                _DIGEST_CRON_MINUTE,
            )
        )
    if settings.REFLECT_ENABLED:
        from lantai.workers.reflect_worker import run_reflect_once

        jobs.append(("reflect", run_reflect_once, settings.REFLECT_CRON_HOUR, _REFLECT_CRON_MINUTE))
    for name, fn, hour, minute in jobs:
        if should_catch_up(name, hour, minute, now=now):
            run_at = now + timedelta(seconds=2)
            _scheduler.add_job(
                fn, "date", run_date=run_at, id=f"{name}_catchup", replace_existing=True
            )
            logger.info("启动补跑：%s 错过调度点，立即补跑一次", name)


def start_scheduler():
    global _scheduler
    from lantai.workers.evolve_worker import run_evolve_once
    from lantai.workers.forgetting_worker import run_forgetting_once
    from lantai.workers.ingest_worker import run_ingest_once

    _scheduler = BackgroundScheduler(
        jobstores={"default": MemoryJobStore()},
        timezone="UTC",
        job_defaults={"coalesce": True, "max_instances": 1},
    )
    # 所有计划每次启动重注册；完成戳另存 scheduler_run，每日漏跑由 catchup 补齐。
    # 持久 store 在提交任务后 update_job 被 SQLite 写锁打断，重试会重放已提交任务。
    # 内存 store 撤掉这条非原子的持久化边界；旧 apscheduler_jobs 表保留、不再读取。
    _scheduler.add_job(
        run_ingest_once,
        "interval",
        minutes=settings.INGEST_CRON_MINUTES,
        id="ingest",
        replace_existing=True,
    )
    if settings.FEATURE_CONVERSATION_CAPTURE:
        from lantai.workers.ingest_worker import run_conversation_ingest_once

        _scheduler.add_job(
            run_conversation_ingest_once,
            "interval",
            seconds=2,
            id="conversation_ingest",
            replace_existing=True,
        )
    _scheduler.add_job(
        run_evolve_once,
        "interval",
        minutes=settings.EVOLVE_CRON_MINUTES,
        id="evolve",
        replace_existing=True,
    )
    _scheduler.add_job(
        run_forgetting_once,
        "interval",
        hours=settings.FORGET_CRON_HOURS,
        id="forget",
        replace_existing=True,
    )
    # Ticket 02: 候选待审队列 TTL 归档
    from lantai.workers.digest_worker import run_candidate_ttl

    _scheduler.add_job(
        run_candidate_ttl,
        "interval",
        hours=settings.CANDIDATE_TTL_CRON_HOURS,
        id="candidate_ttl",
        replace_existing=True,
    )

    # v0.68 票 10（ADR-0084 §2.6）：回执缺失扫描——超龄 pending 置 missed 并抹原话
    from lantai.workers.digest_worker import run_receipt_miss_scan

    _scheduler.add_job(
        run_receipt_miss_scan,
        "interval",
        minutes=settings.RECEIPT_MISS_CRON_MINUTES,
        id="receipt_miss",
        replace_existing=True,
    )

    # Ticket 03: Daily Digest 每日盘点报告（票 31：本地日末——UTC 15:55 =
    # 上海 23:55，贴近所报告本地日的日界；DIGEST_CRON_HOUR 为 UTC 小时，
    # 分钟位单一真源 _DIGEST_CRON_MINUTE，注册必须显式带上）
    if settings.DIGEST_ENABLED:
        from lantai.workers.digest_worker import run_digest_once

        _scheduler.add_job(
            run_digest_once,
            "cron",
            hour=settings.DIGEST_CRON_HOUR,
            minute=_DIGEST_CRON_MINUTE,
            id="digest",
            replace_existing=True,
        )

    # 参数建议（论文驱动优化·辅助模式）
    if settings.PARAM_ADVICE_ENABLED:
        from lantai.parameters.runtime import refresh_runtime_params
        from lantai.workers.param_advice_worker import run_param_advice_once

        _scheduler.add_job(
            run_param_advice_once,
            "interval",
            minutes=settings.PARAM_ADVICE_CRON_MINUTES,
            id="param_advice",
            replace_existing=True,
        )
        # 跨进程参数热更新（DB 为事实源，进程内轮询）
        _scheduler.add_job(
            refresh_runtime_params,
            "interval",
            seconds=settings.PARAM_OVERRIDE_REFRESH_SECONDS,
            id="param_refresh",
            replace_existing=True,
        )

    # 票 43：察窗到期轮询——SHADOW_CHECK_INTERVAL_SECONDS 此前零消费，观察窗
    # 打开后永不到期评估（promote/rollback 裁决不会发生）。无条件注册（形态同
    # candidate_ttl/receipt_miss 先例）：无 SHADOW 总开关可挂，空转廉价——
    # 无 observing 窗即空回。
    from lantai.parameters.runtime import check_shadow_due

    _scheduler.add_job(
        check_shadow_due,
        "interval",
        seconds=settings.SHADOW_CHECK_INTERVAL_SECONDS,
        id="shadow_check",
        replace_existing=True,
    )

    # Reflection 反思/蒸馏（spec: docs/plans/reflection-module-spec.md）
    if settings.REFLECT_ENABLED:
        from lantai.workers.reflect_worker import run_reflect_once

        _scheduler.add_job(
            run_reflect_once,
            "cron",
            hour=settings.REFLECT_CRON_HOUR,
            minute=_REFLECT_CRON_MINUTE,
            id="reflect",
            replace_existing=True,
        )

    # Fog: autodream 7 天周期蒸馏（后台合成 → 待审提案，人工闸门；不自动应用）
    if settings.AUTODREAM_ENABLED:
        from lantai.workers.autodream_worker import run_autodream_scheduled

        _scheduler.add_job(
            run_autodream_scheduled,
            "interval",
            days=settings.AUTODREAM_CRON_DAYS,
            id="autodream",
            replace_existing=True,
        )

    # 沉潜（ADR-0036）：每日夜梦沉淀与折叠压缩（UTC 19:30 = 北京 03:30，
    # 票 34：时刻与开关走 settings——与 digest/reflect 同形，非东八区宿主可自定）
    if settings.CONSOLIDATION_ENABLED:
        from lantai.services.consolidation_service import run_consolidation_cycle

        _scheduler.add_job(
            run_consolidation_cycle,
            "cron",
            hour=settings.CONSOLIDATION_CRON_HOUR,
            minute=settings.CONSOLIDATION_CRON_MINUTE,
            id="consolidation",
            replace_existing=True,
        )

    # F7: coalesce idle flush（每 2 秒检查一次空闲缓冲；冲刷结果持久化，不静默丢弃）
    if settings.COALESCE_ENABLED:
        from lantai.workers.ingest_worker import run_coalesce_idle

        _scheduler.add_job(
            run_coalesce_idle, "interval", seconds=2, id="coalesce_idle", replace_existing=True
        )

    # 勘合（票 .scratch/kanhe-idempotency/01）：幂等回执 TTL 清扫，每小时一次
    from lantai.core.idempotency import purge_expired

    _scheduler.add_job(purge_expired, "interval", hours=1, id="kanhe_purge", replace_existing=True)

    # 观测面保留清扫（票 29）：retrieval_event / llm_call_event TTL，每小时一次，
    # 镜像 kanhe_purge 形态（清扫自身吞错返回 0，不反噬调度链）
    from lantai.observability.retention import prune_all

    _scheduler.add_job(
        prune_all, "interval", hours=1, id="observability_purge", replace_existing=True
    )

    _scheduler.start()
    logger.info("Scheduler started with ingest/evolve/forget jobs")
    _catch_up_daily_jobs()


def stop_scheduler():
    """关闭调度器（幂等）：已停止/未启动都不抛，避免 shutdown 路径连带炸掉。"""
    global _scheduler
    if _scheduler is None:
        return
    try:
        if _scheduler.running:
            _scheduler.shutdown(wait=False)
    except Exception:
        logger.exception("调度器关闭异常（忽略，不阻断退出）")
    finally:
        _scheduler = None
