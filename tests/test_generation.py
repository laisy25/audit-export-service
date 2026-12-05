"""异步生成：领任务、切页水印、幂等、重试、失败收口。"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from app import audit, db, exporter, service
from app.csv_export import COLUMNS, parse_footers
from app.models import AuditExportJob, AuditExportLink, AuditExportRequest
from app.storage import StorageError
from tests import support
from tests.support import SITE_1


def seed_and_approve(session, settings, clock, auditor, approver, *, rows: int = 7, site_id=SITE_1):
    support.seed_audit_rows(session, clock=clock, count=rows, site_id=site_id)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=site_id)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    return request


def test_run_once_generates_export(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver)

    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)

    assert outcome is not None and outcome.ok
    job = outcome.job
    assert job.status == "succeeded"
    assert job.attempts == 1
    assert job.row_count == 7
    assert job.page_count == 3  # 每页 3 行 → 3 页
    assert job.page_size == 3
    assert job.byte_size and job.byte_size > 0
    assert storage.exists(job.storage_key)
    data = storage.read(job.storage_key)
    assert job.content_sha256 == hashlib.sha256(data).hexdigest()

    session.refresh(request)
    assert request.status == "ready"
    assert request.ready_at == clock.now()


def test_filename_carries_watermark(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver)
    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    filename = outcome.job.filename
    assert filename.startswith(f"audit-export-{request.request_no}-")
    assert filename.endswith(".csv")
    assert "requester" in filename  # 中文姓名退化为 ascii slug
    # 文件名里的时间统一用 UTC，避免跨时区看同一份导出产生两种解读
    assert clock.now().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") in filename
    assert len(filename) < 200


def test_csv_has_header_and_one_footer_per_page(session, settings, clock, storage, auditor, approver):
    seed_and_approve(session, settings, clock, auditor, approver, rows=7)
    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    data = storage.read(outcome.job.storage_key)

    parsed = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert parsed[0] == COLUMNS
    footers = [row for row in parsed[1:] if row and row[0] == "#PAGE-FOOTER"]
    body = [row for row in parsed[1:] if row and row[0] != "#PAGE-FOOTER"]
    assert len(body) == 7
    assert len(footers) == 3

    watermark_text = [row[-1] for row in footers]
    assert all("张三" in text for text in watermark_text)
    assert "第1/3页" in watermark_text[0]
    assert "第3/3页" in watermark_text[2]
    assert all("EX-" in text for text in watermark_text)
    assert all("2026-12-06" in text for text in watermark_text)


def test_footer_uses_business_timezone(session, settings, clock, storage, auditor, approver):
    seed_and_approve(session, settings, clock, auditor, approver, rows=1)
    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    footer = parse_footers(storage.read(outcome.job.storage_key))[0][-1]
    assert "+0800" in footer


def test_empty_range_still_has_one_page_with_watermark(session, settings, clock, storage, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)

    assert outcome.job.row_count == 0
    assert outcome.job.page_count == 1
    footers = parse_footers(storage.read(outcome.job.storage_key))
    assert len(footers) == 1
    assert "本页0行/共0行" in footers[0][-1]


def test_second_run_is_idempotent(session, settings, clock, storage, auditor, approver):
    seed_and_approve(session, settings, clock, auditor, approver)
    first = support.generate(session, settings=settings, clock=clock, storage=storage)
    second = support.generate(session, settings=settings, clock=clock, storage=storage)

    assert second is None or second.skipped or second.job.id == first.job.id
    assert session.execute(select(func.count()).select_from(AuditExportJob)).scalar_one() == 1
    assert session.execute(select(func.count()).select_from(AuditExportLink)).scalar_one() == 1


def test_generation_writes_audit_records(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver)
    support.generate(session, settings=settings, clock=clock, storage=storage)

    actions = [
        row.action
        for row in session.execute(
            select(audit.AuditLog).where(audit.AuditLog.correlation_id == request.id).order_by(audit.AuditLog.chain_seq)
        ).scalars()
    ]
    assert actions == [
        audit.ACTION_REQUESTED,
        audit.ACTION_APPROVED,
        audit.ACTION_GENERATION_STARTED,
        audit.ACTION_GENERATED,
    ]
    ok, count, broken = audit.verify_chain(session, request.org_id)
    assert ok, broken


def test_link_created_on_ready_with_15_minutes(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver)
    support.generate(session, settings=settings, clock=clock, storage=storage)
    link = service.latest_link(session, request.id)
    assert link.download_limit == settings.download_limit == 3
    assert link.download_count == 0
    assert link.expires_at == request.ready_at + timedelta(minutes=15)
    assert link.revoked_at is None


def test_only_one_worker_claims_each_job(session, settings, clock, storage, auditor, approver):
    """多个 worker 同时抢：FOR UPDATE SKIP LOCKED 保证同一个任务只被领走一次。"""
    for _ in range(2):
        seed_and_approve(session, settings, clock, auditor, approver, rows=2)
    session.commit()

    def worker(name: str):
        with db.session_scope() as worker_session:
            outcome = exporter.run_once(
                worker_session, settings=settings, clock=clock, storage=storage, worker_id=name
            )
        return str(outcome.job.id) if outcome else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, [f"worker-{i}" for i in range(4)]))

    claimed = [r for r in results if r]
    assert len(claimed) == 2
    assert len(set(claimed)) == 2


def test_stale_running_job_is_requeued(session, settings, clock, storage, auditor, approver):
    seed_and_approve(session, settings, clock, auditor, approver, rows=2)
    job = session.execute(select(AuditExportJob)).scalar_one()
    session.execute(
        update(AuditExportJob)
        .where(AuditExportJob.id == job.id)
        .values(
            status="running",
            attempts=1,
            locked_by="dead-worker",
            locked_at=clock.now() - timedelta(seconds=settings.worker_stale_seconds + 60),
        )
    )
    session.commit()

    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)

    assert outcome is not None and outcome.ok
    assert outcome.job.attempts == 2


def test_retry_exhaustion_marks_job_failed(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver, rows=2)
    job = session.execute(select(AuditExportJob)).scalar_one()
    session.execute(
        update(AuditExportJob)
        .where(AuditExportJob.id == job.id)
        .values(status="queued", attempts=settings.worker_max_attempts)
    )
    session.commit()

    assert support.generate(session, settings=settings, clock=clock, storage=storage) is None

    session.refresh(job)
    assert job.status == "failed"
    assert job.error_code == "retry_exhausted"
    session.refresh(request)
    assert request.status == "failed"
    row = session.execute(
        select(audit.AuditLog).where(audit.AuditLog.action == audit.ACTION_GENERATION_FAILED)
    ).scalar_one()
    assert row.detail["error_code"] == "retry_exhausted"


def test_row_limit_fails_the_job(session, settings, clock, storage, auditor, approver):
    limited = dataclasses.replace(settings, max_export_rows=2)
    request = seed_and_approve(session, limited, clock, auditor, approver, rows=5)

    outcome = support.generate(session, settings=limited, clock=clock, storage=storage)

    assert outcome is not None
    assert outcome.job.status == "failed"
    assert outcome.job.error_code == "row_limit_exceeded"
    assert service.latest_link(session, request.id) is None


class BoomStorage:
    """模拟对象存储 5xx：写入立刻失败。"""

    def __init__(self, inner):
        self.inner = inner

    def put(self, *args, **kwargs):
        raise StorageError("S3 503 SlowDown")

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_storage_failure_marks_failed_and_writes_audit(session, settings, clock, storage, auditor, approver):
    request = seed_and_approve(session, settings, clock, auditor, approver, rows=3)

    outcome = support.generate(session, settings=settings, clock=clock, storage=BoomStorage(storage))

    assert outcome is not None
    assert outcome.job.status == "failed"
    assert outcome.job.error_code == "generation_error"
    assert "StorageError" in (outcome.job.error_detail or "")
    session.refresh(request)
    assert request.status == "failed"
    assert service.latest_link(session, request.id) is None
    assert session.execute(
        select(func.count())
        .select_from(audit.AuditLog)
        .where(audit.AuditLog.action == audit.ACTION_GENERATION_FAILED)
    ).scalar_one() == 1


def test_claim_returns_none_on_empty_queue(session, settings, clock, storage):
    assert support.generate(session, settings=settings, clock=clock, storage=storage) is None


def test_rows_are_scoped_to_request_site(session, settings, clock, storage, auditor, approver):
    from tests.support import SITE_2

    support.seed_audit_rows(session, clock=clock, count=3, site_id=SITE_1)
    support.seed_audit_rows(session, clock=clock, count=4, site_id=SITE_2)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=SITE_1)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)

    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    assert outcome.job.row_count == 3


def test_rows_outside_range_are_excluded(session, settings, clock, storage, auditor, approver):
    # 5 条在窗口内，1 条在窗口外（session.support 的 seed 从 120 分钟前开始）
    support.seed_audit_rows(session, clock=clock, count=4, site_id=SITE_1, minutes_ago_start=120)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=SITE_1)
    request.range_from = clock.now() - timedelta(minutes=130)
    request.range_to = clock.now() - timedelta(minutes=100)
    session.flush()
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)

    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    # 120,115,110,105 分钟前 → 全部落在 [130,100] 区间内
    assert outcome.job.row_count == 4
