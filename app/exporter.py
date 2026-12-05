"""异步生成：领任务 → 生成 CSV → 落私有存储 → 建下载链接。

并发与故障口径：
- 领任务用 `FOR UPDATE SKIP LOCKED`，多 worker 不会拿到同一个任务；
- worker 崩在 running 上，超过 `AUDIT_WORKER_STALE_SECONDS` 会被重新排队；
- 重试超过 `AUDIT_WORKER_MAX_ATTEMPTS` 直接判失败，不无限重试；
- 已经 succeeded 的任务再跑一次不会产生第二个对象或第二条链接（幂等）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterator

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import audit, service
from app.clock import Clock
from app.config import Settings
from app.csv_export import build_export
from app.models import AuditExportJob, AuditExportLink, AuditExportRequest, AuditLog
from app.storage import ObjectStorage, storage_key
from app.watermark import filename_for

logger = logging.getLogger(__name__)

SYSTEM_ACTOR_NAME = "system:audit-export-worker"


@dataclass(slots=True)
class GenerationOutcome:
    job: AuditExportJob
    request: AuditExportRequest
    link: AuditExportLink | None
    skipped: bool = False

    @property
    def ok(self) -> bool:
        return self.job.status == "succeeded"


def requeue_stale(session: Session, *, now: datetime, stale_after: timedelta) -> int:
    """把"running 但明显已经没人管"的任务放回队列。"""
    result = session.execute(
        update(AuditExportJob)
        .where(
            AuditExportJob.status == "running",
            AuditExportJob.locked_at.is_not(None),
            AuditExportJob.locked_at < now - stale_after,
        )
        .values(status="queued", locked_by=None, locked_at=None, updated_at=now)
    )
    return int(result.rowcount or 0)


def _finalize_failed(
    session: Session,
    *,
    job: AuditExportJob,
    now: datetime,
    code: str,
    detail: str,
) -> None:
    request = session.get(AuditExportRequest, job.request_id)
    job.status = "failed"
    job.error_code = code
    job.error_detail = (detail or "")[:2000]
    job.finished_at = now
    job.locked_by = None
    job.locked_at = None
    job.updated_at = now
    if request is not None and request.status != "ready":
        request.status = "failed"
        request.updated_at = now
        audit.record(
            session,
            actor=None,
            actor_name=SYSTEM_ACTOR_NAME,
            action=audit.ACTION_GENERATION_FAILED,
            target_type="audit_export_request",
            target_id=str(request.id),
            org_id=request.org_id,
            site_id=request.site_id,
            correlation_id=request.id,
            occurred_at=now,
            detail={
                "request_no": request.request_no,
                "error_code": code,
                "error_detail": (detail or "")[:500],
                "attempts": job.attempts,
            },
        )


def claim_job(
    session: Session,
    *,
    worker_id: str,
    now: datetime,
    stale_after: timedelta,
    max_attempts: int,
) -> AuditExportJob | None:
    requeue_stale(session, now=now, stale_after=stale_after)

    # 重试次数已经用尽的排队任务：不再派发，直接判失败并留审计
    exhausted = (
        session.execute(
            select(AuditExportJob)
            .where(AuditExportJob.status == "queued", AuditExportJob.attempts >= max_attempts)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    for job in exhausted:
        _finalize_failed(
            session,
            job=job,
            now=now,
            code="retry_exhausted",
            detail=f"已重试 {job.attempts} 次仍未成功",
        )

    job = (
        session.execute(
            select(AuditExportJob)
            .where(AuditExportJob.status == "queued", AuditExportJob.attempts < max_attempts)
            .order_by(AuditExportJob.created_at, AuditExportJob.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        .scalar_one_or_none()
    )
    if job is None:
        return None

    job.status = "running"
    job.attempts += 1
    job.locked_by = worker_id
    job.locked_at = now
    job.started_at = job.started_at or now
    job.updated_at = now

    request = session.get(AuditExportRequest, job.request_id)
    if request is not None and request.status == "approved":
        request.status = "generating"
        request.updated_at = now
        audit.record(
            session,
            actor=None,
            actor_name=SYSTEM_ACTOR_NAME,
            action=audit.ACTION_GENERATION_STARTED,
            target_type="audit_export_request",
            target_id=str(request.id),
            org_id=request.org_id,
            site_id=request.site_id,
            correlation_id=request.id,
            occurred_at=now,
            detail={"request_no": request.request_no, "worker": worker_id, "attempts": job.attempts},
        )
    session.flush()
    return job


def _row_filter(request: AuditExportRequest):
    conds = [
        AuditLog.org_id == request.org_id,
        AuditLog.occurred_at >= request.range_from,
        AuditLog.occurred_at <= request.range_to,
    ]
    if request.site_id is not None:
        conds.append(AuditLog.site_id == request.site_id)
    return conds


def count_rows(session: Session, request: AuditExportRequest) -> int:
    return int(
        session.execute(select(func.count()).select_from(AuditLog).where(*_row_filter(request))).scalar_one()
    )


def iter_rows(session: Session, request: AuditExportRequest, *, chunk_size: int = 1000) -> Iterator[AuditLog]:
    """按 chain_seq 顺序流式取，内存只压一页的量。"""
    stmt = select(AuditLog).where(*_row_filter(request)).order_by(AuditLog.chain_seq.asc())
    for row in session.execute(stmt.execution_options(yield_per=chunk_size)).scalars():
        yield row


def run_job(
    session: Session,
    *,
    settings: Settings,
    clock: Clock,
    storage: ObjectStorage,
    job: AuditExportJob,
) -> GenerationOutcome:
    request = session.get(AuditExportRequest, job.request_id)
    if request is None:
        raise RuntimeError(f"任务 {job.id} 找不到申请 {job.request_id}")

    if job.status == "succeeded" and job.storage_key:
        # 幂等：重复执行不重建对象，也不新建链接
        return GenerationOutcome(job=job, request=request, link=service.latest_link(session, request.id), skipped=True)

    now = clock.now()
    watermark = service.watermark_of(request, settings.tz)
    filename = filename_for(watermark)
    key = storage_key(request.org_id, request.id, filename)

    total = count_rows(session, request)
    if total > settings.max_export_rows:
        _finalize_failed(
            session,
            job=job,
            now=now,
            code="row_limit_exceeded",
            detail=f"范围内 {total} 行，超过单次导出上限 {settings.max_export_rows}",
        )
        session.flush()
        return GenerationOutcome(job=job, request=request, link=None)

    payload = build_export(
        iter_rows(session, request),
        watermark=watermark,
        page_size=settings.page_size,
        total_rows=total,
    )
    stored = storage.put(key, payload.data, content_type="text/csv; charset=utf-8")

    job.storage_key = stored.key
    job.filename = filename
    job.row_count = payload.row_count
    job.page_count = payload.page_count
    job.page_size = payload.page_size
    job.byte_size = stored.byte_size
    job.content_sha256 = stored.sha256
    job.status = "succeeded"
    job.finished_at = now
    job.locked_by = None
    job.locked_at = None
    job.error_code = None
    job.error_detail = None
    job.updated_at = now

    request.status = "ready"
    request.ready_at = now
    request.updated_at = now

    link = service.latest_link(session, request.id)
    if link is None:
        link = service.issue_link(session, settings=settings, clock=clock, request=request)

    audit.record(
        session,
        actor=None,
        actor_name=SYSTEM_ACTOR_NAME,
        action=audit.ACTION_GENERATED,
        target_type="audit_export_request",
        target_id=str(request.id),
        org_id=request.org_id,
        site_id=request.site_id,
        correlation_id=request.id,
        occurred_at=now,
        detail={
            "request_no": request.request_no,
            "filename": filename,
            "storage_key": stored.key,
            "row_count": payload.row_count,
            "page_count": payload.page_count,
            "page_size": payload.page_size,
            "byte_size": stored.byte_size,
            "content_sha256": stored.sha256,
            "link_expires_at": link.expires_at.isoformat(),
            "download_limit": link.download_limit,
        },
    )
    session.flush()
    return GenerationOutcome(job=job, request=request, link=link)


def run_once(
    session: Session,
    *,
    settings: Settings,
    clock: Clock,
    storage: ObjectStorage,
    worker_id: str,
) -> GenerationOutcome | None:
    now = clock.now()
    job = claim_job(
        session,
        worker_id=worker_id,
        now=now,
        stale_after=timedelta(seconds=settings.worker_stale_seconds),
        max_attempts=settings.worker_max_attempts,
    )
    if job is None:
        return None
    try:
        outcome = run_job(session, settings=settings, clock=clock, storage=storage, job=job)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要落成 failed，不能把任务卡在 running
        logger.exception("导出任务 %s 生成失败", job.id)
        _finalize_failed(
            session,
            job=job,
            now=clock.now(),
            code="generation_error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        session.flush()
        request = session.get(AuditExportRequest, job.request_id)
        return GenerationOutcome(job=job, request=request, link=None)  # type: ignore[arg-type]
    return outcome
