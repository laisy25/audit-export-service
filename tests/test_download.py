"""下载：3 次上限、15 分钟有效期、并发、拒绝对手、审计。"""

from __future__ import annotations

import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import audit, db, service
from app.errors import ApiError
from app.models import AuditLog
from tests import support
from tests.support import SITE_1


def ready_export(session, settings, clock, storage, auditor, approver, *, rows: int = 4):
    support.seed_audit_rows(session, clock=clock, count=rows, site_id=SITE_1)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=SITE_1)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    outcome = support.generate(session, settings=settings, clock=clock, storage=storage)
    link = outcome.link
    token = service.download_path(settings, link).split("token=")[1]
    return request, outcome, token


def download(session, settings, clock, principal, request, token):
    return service.consume_download(
        session,
        settings=settings,
        clock=clock,
        principal=principal,
        request_id=request.id,
        raw_token=token,
        client_ip="10.0.0.8",
    )


def test_three_downloads_succeed(session, settings, clock, storage, auditor, approver):
    request, outcome, token = ready_export(session, settings, clock, storage, auditor, approver)
    for expected in (1, 2, 3):
        ticket = download(session, settings, clock, auditor, request, token)
        assert ticket.download_no == expected
        assert ticket.remaining == 3 - expected
        assert storage.read(ticket.job.storage_key) == storage.read(outcome.job.storage_key)


def test_fourth_download_is_rejected(session, settings, clock, storage, auditor, approver):
    """验收 3 上半：下载链接第 4 次访问失效。"""
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    for _ in range(3):
        download(session, settings, clock, auditor, request, token)

    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, auditor, request, token)

    error = excinfo.value
    assert error.status == 410
    assert error.code == "download_link_exhausted"
    assert error.details["download_count"] == 3
    assert error.details["download_limit"] == 3


def test_fourteenth_minute_still_works(session, settings, clock, storage, auditor, approver):
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    clock.advance(minutes=14, seconds=59)
    ticket = download(session, settings, clock, auditor, request, token)
    assert ticket.download_no == 1


def test_expired_after_fifteen_minutes(session, settings, clock, storage, auditor, approver):
    """验收 3 下半：15 分钟后失效。"""
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    clock.advance(minutes=15)

    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, auditor, request, token)

    error = excinfo.value
    assert error.status == 410
    assert error.code == "download_link_expired"
    assert error.details["expires_at"]


def test_concurrent_downloads_never_exceed_three(session, settings, clock, storage, auditor, approver):
    """10 个并发请求只能有 3 个成功：判次数与有效期必须在同一条 UPDATE 里。"""
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    session.commit()

    outcomes: list[str] = []

    def attempt(_: int) -> str:
        with db.session_scope() as worker_session:
            try:
                service.consume_download(
                    worker_session,
                    settings=settings,
                    clock=clock,
                    principal=auditor,
                    request_id=request.id,
                    raw_token=token,
                )
                return "ok"
            except ApiError as error:
                return error.code

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(attempt, range(10)))

    assert outcomes.count("ok") == 3
    assert outcomes.count("download_link_exhausted") == 7
    link = service.latest_link(session, request.id)
    session.refresh(link)
    assert link.download_count == 3


def test_tampered_token_is_not_found(session, settings, clock, storage, auditor, approver):
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, auditor, request, tampered)
    assert excinfo.value.status == 404


def test_token_of_other_request_is_not_found(session, settings, clock, storage, auditor, approver):
    first_request, _, first_token = ready_export(session, settings, clock, storage, auditor, approver, rows=1)
    second_request, _, _ = ready_export(session, settings, clock, storage, auditor, approver, rows=1)
    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, auditor, second_request, first_token)
    assert excinfo.value.status == 404


def test_other_org_is_denied_and_denial_is_auditable(session, settings, clock, storage, auditor, approver):
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    session.commit()
    outsider = support.principal("外部审计", org=support.ORG_B)

    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, outsider, request, token)

    error = excinfo.value
    assert error.status == 403
    assert error.code == "download_forbidden"
    assert error.audit_denial is not None
    assert error.audit_denial.detail["reason"] == "org_out_of_scope"

    session.rollback()
    service.flush_denial(error.audit_denial)
    row = session.execute(
        select(AuditLog).where(audit.AuditLog.action == audit.ACTION_DOWNLOAD_DENIED)
    ).scalar_one()
    assert row.actor_id == outsider.id


def test_not_ready_export_conflicts(session, settings, clock, storage, auditor, approver):
    """链接已建但生成未完成（异常状态）：返回 409 而不是放行一个半个文件。"""
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    link = service.issue_link(session, settings=settings, clock=clock, request=request)
    token = service.download_path(settings, link).split("token=")[1]

    with pytest.raises(ApiError) as excinfo:
        download(session, settings, clock, auditor, request, token)
    assert excinfo.value.status == 409
    assert excinfo.value.code == "export_not_ready"


def test_each_download_is_audited(session, settings, clock, storage, auditor, approver):
    request, outcome, token = ready_export(session, settings, clock, storage, auditor, approver, rows=2)
    for _ in range(3):
        download(session, settings, clock, auditor, request, token)

    rows = (
        session.execute(
            select(AuditLog)
            .where(AuditLog.action == audit.ACTION_DOWNLOADED, AuditLog.correlation_id == request.id)
            .order_by(AuditLog.chain_seq)
        )
        .scalars()
        .all()
    )
    assert [row.detail["download_no"] for row in rows] == [1, 2, 3]
    assert [row.detail["remaining"] for row in rows] == [2, 1, 0]
    assert rows[0].detail["filename"] == outcome.job.filename
    assert rows[0].detail["content_sha256"] == outcome.job.content_sha256
    assert rows[0].detail["client_ip"] == "10.0.0.8"
    assert rows[0].actor_id == auditor.id
    ok, _, broken = audit.verify_chain(session, request.org_id)
    assert ok, broken


def test_denied_attempt_does_not_consume_quota(session, settings, clock, storage, auditor, approver):
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    outsider = support.principal("外部审计", org=support.ORG_B)
    with pytest.raises(ApiError):
        download(session, settings, clock, outsider, request, token)
    link = service.latest_link(session, request.id)
    session.refresh(link)
    assert link.download_count == 0


def test_compensation_gives_the_slot_back(session, settings, clock, storage, auditor, approver):
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    ticket = download(session, settings, clock, auditor, request, token)
    assert ticket.download_no == 1

    service.compensate_download(session, link_id=ticket.link_id, clock=clock)
    session.flush()
    link = service.latest_link(session, request.id)
    session.refresh(link)
    assert link.download_count == 0

    again = download(session, settings, clock, auditor, request, token)
    assert again.download_no == 1


def test_download_url_is_stable_between_reads(session, settings, clock, storage, auditor, approver):
    """详情页反复打开拿到同一个链接：不会因为"再看一眼"就重新计时或重置次数。"""
    request, _, token = ready_export(session, settings, clock, storage, auditor, approver)
    download(session, settings, clock, auditor, request, token)

    link = service.latest_link(session, request.id)
    first = service.download_path(settings, link)
    second = service.download_path(settings, service.latest_link(session, request.id))
    assert first == second
    assert str(link.expires_at) == str(service.latest_link(session, request.id).expires_at)


def test_content_sha256_matches_stored_file(session, settings, clock, storage, auditor, approver):
    _, outcome, _ = ready_export(session, settings, clock, storage, auditor, approver)
    data = storage.read(outcome.job.storage_key)
    assert hashlib.sha256(data).hexdigest() == outcome.job.content_sha256
