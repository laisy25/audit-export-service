"""申请：范围、原因、角色、数据范围、审计记录。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import audit, service
from app.errors import ApiError
from app.models import AuditLog
from tests import support
from tests.support import NOW, ORG_A, ORG_B, SITE_1, SITE_2


def test_request_is_created_as_pending(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    assert request.status == "pending_approval"
    assert request.created_by == auditor.id
    assert request.requester_name == "张三"
    assert request.org_id == ORG_A
    assert request.decided_by is None
    assert request.request_no.startswith("EX-")


def test_request_no_format_and_uniqueness(session, settings, clock, auditor):
    first = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    second = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    assert first.request_no != second.request_no
    prefix, date_part, random_part = first.request_no.split("-")
    assert prefix == "EX"
    assert date_part == clock.now().astimezone(settings.tz).strftime("%Y%m%d")
    assert len(random_part) == 8


def test_request_writes_audit_record(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    row = session.execute(
        select(AuditLog).where(AuditLog.correlation_id == request.id, AuditLog.action == audit.ACTION_REQUESTED)
    ).scalar_one()
    assert row.actor_id == auditor.id
    assert row.actor_name == "张三"
    assert row.detail["request_no"] == request.request_no
    assert row.detail["reason"] == request.reason
    assert row.detail["span_seconds"] > 0
    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok and broken is None and count == 1


def test_31_days_is_accepted(session, settings, clock, auditor):
    end = clock.now() - timedelta(hours=1)
    start = end - timedelta(days=31)
    request = service.create_request(
        session,
        settings=settings,
        clock=clock,
        principal=auditor,
        data=service.CreateRequestData(reason="整整 31 天的合规复核", range_from=start, range_to=end),
    )
    assert request.range_to - request.range_from == timedelta(days=31)


def test_31_days_plus_one_second_is_rejected(session, settings, clock, auditor):
    """验收 2：时间范围超过 31 天的申请被拒绝。"""
    end = clock.now() - timedelta(hours=1)
    start = end - timedelta(days=31, seconds=1)
    with pytest.raises(ApiError) as excinfo:
        service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=auditor,
            data=service.CreateRequestData(reason="超出一秒钟的合规导出申请", range_from=start, range_to=end),
        )
    error = excinfo.value
    assert error.status == 422
    assert error.code == "range_too_long"
    assert error.details["limit_seconds"] == 31 * 86400


def test_range_order_is_validated(session, settings, clock, auditor):
    with pytest.raises(ApiError) as excinfo:
        service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=auditor,
            data=service.CreateRequestData(
                reason="起止时间顺序写反的申请",
                range_from=clock.now() - timedelta(hours=1),
                range_to=clock.now() - timedelta(hours=2),
            ),
        )
    assert excinfo.value.code == "range_invalid"


def test_future_range_is_rejected(session, settings, clock, auditor):
    with pytest.raises(ApiError) as excinfo:
        service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=auditor,
            data=service.CreateRequestData(
                reason="导出未来时间段的记录",
                range_from=clock.now(),
                range_to=clock.now() + timedelta(days=1),
            ),
        )
    assert excinfo.value.code == "range_in_future"


def test_small_clock_skew_is_tolerated(session, settings, clock, auditor):
    request = service.create_request(
        session,
        settings=settings,
        clock=clock,
        principal=auditor,
        data=service.CreateRequestData(
            reason="前端时钟快了三十秒的申请",
            range_from=clock.now() - timedelta(days=1),
            range_to=clock.now() + timedelta(seconds=30),
        ),
    )
    assert request.request_no


def test_naive_datetimes_are_interpreted_in_business_timezone(session, settings, clock, auditor):
    naive_end = datetime(2026, 12, 6, 1, 0, 0)  # 无时区
    request = service.create_request(
        session,
        settings=settings,
        clock=clock,
        principal=auditor,
        data=service.CreateRequestData(
            reason="前端漏传时区，按业务时区解释",
            range_from=naive_end - timedelta(days=1),
            range_to=naive_end,
        ),
    )
    assert request.range_to.utcoffset() == timedelta(hours=8)


def test_short_reason_is_rejected(session, settings, clock, auditor):
    with pytest.raises(ApiError) as excinfo:
        service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=auditor,
            data=service.CreateRequestData(
                reason="  看看  ",
                range_from=clock.now() - timedelta(days=1),
                range_to=clock.now(),
            ),
        )
    assert excinfo.value.code == "reason_too_short"


def test_long_reason_is_rejected(session, settings, clock, auditor):
    with pytest.raises(ApiError) as excinfo:
        service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=auditor,
            data=service.CreateRequestData(
                reason="原" * 501,
                range_from=clock.now() - timedelta(days=1),
                range_to=clock.now(),
            ),
        )
    assert excinfo.value.code == "reason_too_long"


def test_reason_is_trimmed(session, settings, clock, auditor):
    request = support.make_request(
        session, settings=settings, clock=clock, owner=auditor, reason="  季度合规抽查，需要核对导出记录  "
    )
    assert request.reason == "季度合规抽查，需要核对导出记录"


def test_member_cannot_request_export(session, settings, clock):
    member = support.principal("王五", role=support.ROLE_MEMBER)
    with pytest.raises(ApiError) as excinfo:
        support.make_request(session, settings=settings, clock=clock, owner=member)
    assert excinfo.value.status == 403
    assert excinfo.value.code == "role_denied"


def test_org_out_of_scope_is_rejected(session, settings, clock, auditor):
    with pytest.raises(ApiError) as excinfo:
        support.make_request(session, settings=settings, clock=clock, owner=auditor, org_id=ORG_B)
    assert excinfo.value.status == 403
    assert excinfo.value.code == "scope_denied"


def test_site_out_of_scope_is_rejected(session, settings, clock):
    scoped = support.principal("赵六", sites=(SITE_1,))
    with pytest.raises(ApiError) as excinfo:
        support.make_request(session, settings=settings, clock=clock, owner=scoped, site_id=SITE_2)
    assert excinfo.value.code == "scope_denied"


def test_site_scoped_auditor_must_pick_a_site(session, settings, clock):
    scoped = support.principal("赵六", sites=(SITE_1,))
    with pytest.raises(ApiError) as excinfo:
        support.make_request(session, settings=settings, clock=clock, owner=scoped)
    assert excinfo.value.code == "scope_denied"


def test_chain_stays_valid_after_several_requests(session, settings, clock, auditor):
    for _ in range(4):
        support.make_request(session, settings=settings, clock=clock, owner=auditor)
    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok, broken
    assert count == 4
