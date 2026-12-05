"""数据范围：跨 org 不可见、按站点过滤。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app import audit, service
from app.errors import ApiError
from app.models import AuditExportRequest
from tests import support
from tests.support import ORG_A, ORG_B, SITE_1, SITE_2


def test_can_see_respects_org(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    outsider = support.principal("外部审计", org=ORG_B)
    assert service.can_see(auditor, request) is True
    assert service.can_see(outsider, request) is False


def test_can_see_respects_site(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor, site_id=SITE_2)
    site_one = support.principal("赵六", sites=(SITE_1,))
    assert service.can_see(site_one, request) is False


def test_site_scoped_auditor_cannot_see_orgwide_request(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    site_one = support.principal("赵六", sites=(SITE_1,))
    assert service.can_see(site_one, request) is False


def test_visible_or_404_hides_other_org(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    outsider = support.principal("外部审计", org=ORG_B)
    with pytest.raises(ApiError) as excinfo:
        service.visible_or_404(session, outsider, request.id)
    assert excinfo.value.status == 404


def test_soft_deleted_request_is_invisible(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    request.deleted_at = clock.now()
    session.flush()
    with pytest.raises(ApiError):
        service.visible_or_404(session, auditor, request.id)


def test_list_is_scoped_and_paginated(session, settings, clock, auditor):
    for _ in range(5):
        support.make_request(session, settings=settings, clock=clock, owner=auditor)
    rows, total = service.list_requests(session, principal=auditor, page=1, size=2)
    assert total == 5
    assert len(rows) == 2
    page3, _ = service.list_requests(session, principal=auditor, page=3, size=2)
    assert len(page3) == 1


def test_list_excludes_other_orgs(session, settings, clock, auditor):
    support.make_request(session, settings=settings, clock=clock, owner=auditor)
    outsider = support.principal("外部审计", org=ORG_B)
    rows, total = service.list_requests(session, principal=outsider)
    assert total == 0 and rows == []


def test_list_filters_by_site_for_scoped_principal(session, settings, clock):
    owner = support.principal("赵六", sites=(SITE_1, SITE_2))
    support.make_request(session, settings=settings, clock=clock, owner=owner, site_id=SITE_1)
    support.make_request(session, settings=settings, clock=clock, owner=owner, site_id=SITE_2)

    only_site_one = support.principal("赵六", sites=(SITE_1,))
    _, total = service.list_requests(session, principal=only_site_one)
    assert total == 1


def test_member_cannot_list(session, settings, clock):
    member = support.principal("王五", role=support.ROLE_MEMBER)
    with pytest.raises(ApiError) as excinfo:
        service.list_requests(session, principal=member)
    assert excinfo.value.code == "role_denied"


def test_audit_logs_are_scoped(session, settings, clock, auditor):
    support.make_request(session, settings=settings, clock=clock, owner=auditor)
    audit.record(
        session,
        actor=None,
        actor_name="system",
        action="document.read",
        target_type="document",
        org_id=ORG_B,
        occurred_at=clock.now(),
    )
    rows, total = service.read_audit_logs(session, principal=auditor)
    assert total == 1
    assert all(row.org_id == ORG_A for row in rows)


def test_audit_logs_filter_by_request(session, settings, clock, auditor, approver):
    first = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    second = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    support.approve(session, settings=settings, clock=clock, approver=approver, request=second)

    rows, total = service.read_audit_logs(session, principal=auditor, request_id=second.id)
    assert total == 2
    assert {row.action for row in rows} == {audit.ACTION_REQUESTED, audit.ACTION_APPROVED}


def test_request_rows_do_not_leak_across_orgs(session, settings, clock, auditor):
    support.seed_audit_rows(session, clock=clock, count=3, org_id=ORG_B, site_id=None)
    support.seed_audit_rows(session, clock=clock, count=2, org_id=ORG_A, site_id=None)
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    assert request.org_id == ORG_A

    from app import exporter

    assert exporter.count_rows(session, request) == 2
