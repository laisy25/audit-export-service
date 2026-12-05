"""数据库层硬约束：应用层校验可以被绕过（直接 SQL / 别的服务），数据库不能。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app import audit
from app.models import AuditExportJob, AuditExportLink, AuditExportRequest, AuditLog
from tests.support import NOW, ORG_A

REASON = "季度合规抽查，需要核对导出与访问记录"


def request_values(**overrides):
    values = {
        "id": uuid.uuid4(),
        "org_id": ORG_A,
        "request_no": f"EX-TEST-{uuid.uuid4().hex[:6]}",
        "created_by": uuid.uuid4(),
        "requester_name": "张三",
        "reason": REASON,
        "range_from": NOW - timedelta(days=2),
        "range_to": NOW - timedelta(hours=1),
        "status": "pending_approval",
    }
    values.update(overrides)
    return values


def link_values(request_id, **overrides):
    values = {
        "id": uuid.uuid4(),
        "org_id": ORG_A,
        "request_id": request_id,
        "nonce": uuid.uuid4().hex,
        "expires_at": NOW + timedelta(minutes=15),
        "download_limit": 3,
        "download_count": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return values


def expect_violation(session, model, **values):
    """在 savepoint 里插入（或 flush），断言被约束拒绝，外层事务仍可用。"""
    with pytest.raises(IntegrityError) as excinfo:
        with session.begin_nested():
            session.add(model(**values))
            session.flush()
    return str(excinfo.value)


def test_request_accepts_minimum_valid_row(session):
    session.add(AuditExportRequest(**request_values()))
    session.flush()
    assert session.execute(select(func.count()).select_from(AuditExportRequest)).scalar_one() == 1


def test_self_approval_rejected_by_database(session):
    """验收 1 的第二道闸：即使绕过服务层直接写 decided_by，数据库也不允许。"""
    owner = uuid.uuid4()
    message = expect_violation(
        session,
        AuditExportRequest,
        **request_values(created_by=owner, decided_by=owner, status="approved"),
    )
    assert "ck_export_no_self_approval" in message


def test_range_span_limit_is_31_days(session):
    start = NOW - timedelta(days=40)
    session.add(
        AuditExportRequest(**request_values(range_from=start, range_to=start + timedelta(days=31)))
    )
    session.flush()

    message = expect_violation(
        session,
        AuditExportRequest,
        **request_values(range_from=start, range_to=start + timedelta(days=31, seconds=1)),
    )
    assert "ck_export_range_span" in message


def test_range_order_rejected(session):
    message = expect_violation(
        session,
        AuditExportRequest,
        **request_values(range_from=NOW - timedelta(hours=1), range_to=NOW - timedelta(hours=2)),
    )
    assert "ck_export_range_order" in message


def test_short_reason_rejected(session):
    message = expect_violation(session, AuditExportRequest, **request_values(reason="看看"))
    assert "ck_export_reason_len" in message


def test_unknown_status_rejected(session):
    message = expect_violation(session, AuditExportRequest, **request_values(status="approved_by_me"))
    assert "ck_export_status" in message


def test_request_no_is_unique(session):
    session.add(AuditExportRequest(**request_values(request_no="EX-DUP-0001")))
    session.flush()
    expect_violation(session, AuditExportRequest, **request_values(request_no="EX-DUP-0001"))


def test_job_is_unique_per_request(session):
    request = AuditExportRequest(**request_values())
    session.add(request)
    session.flush()
    session.add(AuditExportJob(id=uuid.uuid4(), org_id=ORG_A, request_id=request.id))
    session.flush()

    with pytest.raises(IntegrityError) as excinfo:
        with session.begin_nested():
            session.add(AuditExportJob(id=uuid.uuid4(), org_id=ORG_A, request_id=request.id))
            session.flush()
    assert "uq_export_job_request" in str(excinfo.value)


def test_link_is_unique_per_request(session):
    request = AuditExportRequest(**request_values())
    session.add(request)
    session.flush()
    session.add(AuditExportLink(**link_values(request.id)))
    session.flush()

    with pytest.raises(IntegrityError) as excinfo:
        with session.begin_nested():
            session.add(AuditExportLink(**link_values(request.id)))
            session.flush()
    assert "uq_export_link_request" in str(excinfo.value)


def test_link_count_cannot_exceed_limit(session):
    request = AuditExportRequest(**request_values())
    session.add(request)
    session.flush()
    message = expect_violation(session, AuditExportLink, **link_values(request.id, download_count=4))
    assert "ck_link_count" in message


def test_link_expiry_must_be_after_creation(session):
    request = AuditExportRequest(**request_values())
    session.add(request)
    session.flush()
    message = expect_violation(
        session, AuditExportLink, **link_values(request.id, expires_at=NOW - timedelta(seconds=1))
    )
    assert "ck_link_expiry" in message


def test_audit_log_update_is_blocked_by_trigger(session):
    row = audit.record(
        session,
        actor=None,
        actor_name="system",
        action="document.read",
        target_type="document",
        target_id="doc-1",
        org_id=ORG_A,
        occurred_at=NOW,
        detail={"ok": True},
    )
    session.flush()
    with pytest.raises(DBAPIError) as excinfo:
        with session.begin_nested():
            session.execute(update(AuditLog).where(AuditLog.id == row.id).values(action="tampered"))
    assert "append-only" in str(excinfo.value)


def test_audit_log_delete_is_blocked_by_trigger(session):
    row = audit.record(
        session,
        actor=None,
        actor_name="system",
        action="document.read",
        target_type="document",
        target_id="doc-1",
        org_id=ORG_A,
        occurred_at=NOW,
    )
    session.flush()
    with pytest.raises(DBAPIError) as excinfo:
        with session.begin_nested():
            session.execute(delete(AuditLog).where(AuditLog.id == row.id))
    assert "append-only" in str(excinfo.value)


def test_chain_sequence_is_monotonic(session):
    first = audit.record(session, actor=None, action="a", target_type="t", org_id=ORG_A, occurred_at=NOW)
    second = audit.record(session, actor=None, action="b", target_type="t", org_id=ORG_A, occurred_at=NOW)
    session.flush()
    assert second.chain_seq > first.chain_seq


def test_server_defaults_fill_timestamps_and_status(session):
    session.execute(
        text(
            "INSERT INTO audit_export_request "
            "(id, org_id, request_no, created_by, requester_name, reason, range_from, range_to) "
            "VALUES (gen_random_uuid(), CAST(:org AS uuid), 'EX-DEFAULT-1', "
            "gen_random_uuid(), '张三', :reason, :a, :b)"
        ).bindparams(org=str(ORG_A), reason=REASON, a=NOW - timedelta(days=1), b=NOW)
    )
    row = session.execute(
        select(AuditExportRequest).where(AuditExportRequest.request_no == "EX-DEFAULT-1")
    ).scalar_one()
    assert row.created_at is not None
    assert row.updated_at is not None
    assert row.status == "pending_approval"
    assert row.deleted_at is None
