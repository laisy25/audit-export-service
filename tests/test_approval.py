"""审批：自审 403、角色、状态机、审计。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app import audit, service
from app.errors import ApiError
from app.models import AuditExportJob, AuditExportRequest, AuditLog
from tests import support
from tests.support import ORG_A, ORG_B, SITE_1, SITE_2


def test_approver_cannot_approve_own_request(session, settings, clock, auditor):
    """验收 1：申请人自己审批返回 403。"""
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)

    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=auditor, request=request)

    error = excinfo.value
    assert error.status == 403
    assert error.code == "self_approval_denied"

    session.refresh(request)
    assert request.status == "pending_approval"
    assert request.decided_by is None
    assert session.execute(select(func.count()).select_from(AuditExportJob)).scalar_one() == 0


def test_self_approval_denial_is_audited(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    session.commit()
    request_id = request.id

    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=auditor, request=request)

    event = excinfo.value.audit_denial
    assert event is not None and event.action == audit.ACTION_APPROVAL_DENIED

    # 模拟 HTTP 层：业务事务先回滚，再补写拒绝事件
    session.rollback()
    service.flush_denial(event)

    row = session.execute(
        select(AuditLog).where(
            AuditLog.action == audit.ACTION_APPROVAL_DENIED,
            AuditLog.correlation_id == request_id,
        )
    ).scalar_one()
    assert row.detail["reason"] == "self_approval"
    assert row.detail["attempted_decision"] == "approve"
    assert row.actor_id == auditor.id
    ok, _, broken = audit.verify_chain(session, ORG_A)
    assert ok, broken


def test_self_approval_blocked_even_for_admin_role(session, settings, clock):
    """管理员同样不能批自己的单——角色高不等于可以自审。"""
    admin = support.principal("钱七", role=support.ROLE_ADMIN)
    request = support.make_request(session, settings=settings, clock=clock, owner=admin)
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=admin, request=request)
    assert excinfo.value.code == "self_approval_denied"


def test_other_auditor_can_approve(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    decided = support.approve(session, settings=settings, clock=clock, approver=approver, request=request)

    assert decided.status == "approved"
    assert decided.decided_by == approver.id
    assert decided.decider_name == "李四"
    assert decided.decided_at == clock.now()

    job = session.execute(select(AuditExportJob).where(AuditExportJob.request_id == request.id)).scalar_one()
    assert job.status == "queued"
    assert job.attempts == 0

    row = session.execute(
        select(AuditLog).where(
            AuditLog.action == audit.ACTION_APPROVED, AuditLog.correlation_id == request.id
        )
    ).scalar_one()
    assert row.actor_id == approver.id
    assert row.detail["job_id"] == str(job.id)


def test_admin_can_approve(session, settings, clock, auditor):
    admin = support.principal("钱七", role=support.ROLE_ADMIN)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    decided = support.approve(session, settings=settings, clock=clock, approver=admin, request=request)
    assert decided.status == "approved"


def test_reject_keeps_no_job(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    decided = service.decide(
        session,
        settings=settings,
        clock=clock,
        principal=approver,
        request_id=request.id,
        decision="reject",
        note="范围太宽，请缩到单个站点",
    )
    assert decided.status == "rejected"
    assert decided.decision_note == "范围太宽，请缩到单个站点"
    assert session.execute(select(func.count()).select_from(AuditExportJob)).scalar_one() == 0
    row = session.execute(
        select(AuditLog).where(
            AuditLog.action == audit.ACTION_REJECTED, AuditLog.correlation_id == request.id
        )
    ).scalar_one()
    assert row.detail["note"] == "范围太宽，请缩到单个站点"


def test_double_decision_conflicts(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    assert excinfo.value.status == 409
    assert excinfo.value.code == "state_conflict"


def test_rejected_request_cannot_be_approved_later(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    service.decide(
        session,
        settings=settings,
        clock=clock,
        principal=approver,
        request_id=request.id,
        decision="reject",
    )
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    assert excinfo.value.code == "state_conflict"


def test_member_cannot_approve(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    member = support.principal("王五", role=support.ROLE_MEMBER)
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=member, request=request)
    assert excinfo.value.status == 403
    assert excinfo.value.code == "role_denied"


def test_approver_from_other_org_gets_404(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    outsider = support.principal("外部审计", org=ORG_B)
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=outsider, request=request)
    assert excinfo.value.status == 404
    assert excinfo.value.code == "not_found"


def test_unknown_request_gets_404(session, settings, clock, approver):
    with pytest.raises(ApiError) as excinfo:
        service.decide(
            session,
            settings=settings,
            clock=clock,
            principal=approver,
            request_id=uuid.uuid4(),
            decision="approve",
        )
    assert excinfo.value.status == 404


def test_invalid_decision_is_rejected(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    with pytest.raises(ApiError) as excinfo:
        service.decide(
            session,
            settings=settings,
            clock=clock,
            principal=approver,
            request_id=request.id,
            decision="maybe",
        )
    assert excinfo.value.code == "decision_invalid"


def test_site_scoped_approver_cannot_see_other_site(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=SITE_2)
    site_one_auditor = support.principal("赵六", sites=(SITE_1,))
    with pytest.raises(ApiError) as excinfo:
        support.approve(session, settings=settings, clock=clock, approver=site_one_auditor, request=request)
    assert excinfo.value.status == 404


def test_site_scoped_approver_can_approve_same_site(session, settings, clock):
    owner = support.principal("赵六", sites=(SITE_1,))
    approver = support.principal("孙八", sites=(SITE_1,))
    request = support.make_request(
        session, settings=settings, clock=clock, owner=owner, site_id=SITE_1
    )
    decided = support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    assert decided.status == "approved"


def test_approval_chain_is_valid(session, settings, clock, auditor, approver):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=request)
    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok, broken
    assert count == 2
