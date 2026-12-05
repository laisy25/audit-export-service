"""HTTP 端到端：用 TestClient 打真实 PG，验证状态码、错误信封、下载次数与有效期。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app import service
from tests import support
from tests.support import ORG_A, SITE_1


@pytest.fixture
def alice():
    return support.principal("张三")


@pytest.fixture
def bob():
    return support.principal("李四")


def payload(clock, **overrides):
    body = {
        "reason": "季度合规抽查，需要核对导出与访问记录",
        "range_from": (clock.now() - timedelta(days=3)).isoformat(),
        "range_to": (clock.now() - timedelta(hours=1)).isoformat(),
        "site_id": str(SITE_1),
    }
    body.update(overrides)
    return body


def create(client, person, clock, **overrides):
    return client.post("/api/audit/exports", json=payload(clock, **overrides), headers=support.headers_for(person))


def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["db"] == "ok"


def test_create_export_returns_201(client, alice, clock):
    response = create(client, alice, clock)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pending_approval"
    assert body["requester"]["name"] == "张三"
    assert body["request_no"].startswith("EX-")
    assert body["download"] is None
    assert body["export"] is None


def test_missing_identity_is_401(client, clock):
    response = client.post("/api/audit/exports", json=payload(clock))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_member_is_403(client, clock):
    member = support.principal("王五", role=support.ROLE_MEMBER)
    response = create(client, member, clock)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "role_denied"


def test_range_over_31_days_is_422(client, alice, clock):
    """验收 2 的 HTTP 面：超范围申请返回 422 + range_too_long。"""
    response = create(
        client,
        alice,
        clock,
        range_from=(clock.now() - timedelta(days=32)).isoformat(),
        range_to=(clock.now() - timedelta(hours=1)).isoformat(),
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "range_too_long"
    assert error["details"]["limit_seconds"] == 31 * 86400


def test_self_approval_is_403_and_audited(client, alice, clock):
    """验收 1 的 HTTP 面：自审 403，且拒绝事件由错误处理器补写进审计。"""
    created = create(client, alice, clock).json()
    response = client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "approve"},
        headers=support.headers_for(alice),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "self_approval_denied"

    logs = client.get(
        "/api/audit/logs", params={"request_id": created["id"]}, headers=support.headers_for(alice)
    ).json()
    actions = [item["action"] for item in logs["items"]]
    assert actions == ["audit_export.requested", "audit_export.approval_denied"]


def test_other_auditor_can_approve_via_http(client, alice, bob, clock):
    created = create(client, alice, clock).json()
    response = client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "approve", "note": "同意，注意送达范围"},
        headers=support.headers_for(bob),
    )
    assert response.status_code == 200
    assert response.json()["status"] == "approved"
    assert response.json()["decision"]["decider_name"] == "李四"


def test_unknown_export_is_404(client, alice):
    response = client.get(f"/api/audit/exports/{uuid.uuid4()}", headers=support.headers_for(alice))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_full_download_flow(client, session, settings, clock, storage, alice, bob):
    support.seed_audit_rows(session, clock=clock, count=5, site_id=SITE_1)
    created = create(client, alice, clock).json()
    approved = client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "approve"},
        headers=support.headers_for(bob),
    )
    assert approved.status_code == 200

    support.generate(session, settings=settings, clock=clock, storage=storage)

    detail = client.get(f"/api/audit/exports/{created['id']}", headers=support.headers_for(alice)).json()
    assert detail["status"] == "ready"
    assert detail["export"]["row_count"] == 5
    url = detail["download"]["url"]
    assert url.startswith(f"/api/audit/exports/{created['id']}/download?token=")

    headers = support.headers_for(alice)
    for expected_remaining in (2, 1, 0):
        response = client.get(url, headers=headers)
        assert response.status_code == 200
        assert response.headers["x-export-download-remaining"] == str(expected_remaining)
        assert "attachment" in response.headers["content-disposition"]
        assert response.headers["cache-control"] == "no-store"
        assert b"#PAGE-FOOTER" in response.content
        assert response.headers["x-export-content-sha256"] == detail["export"]["content_sha256"]

    fourth = client.get(url, headers=headers)
    assert fourth.status_code == 410
    assert fourth.json()["error"]["code"] == "download_link_exhausted"


def test_download_expires_after_15_minutes_via_http(client, session, settings, clock, storage, alice, bob):
    created = create(client, alice, clock).json()
    client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "approve"},
        headers=support.headers_for(bob),
    )
    support.generate(session, settings=settings, clock=clock, storage=storage)
    detail = client.get(f"/api/audit/exports/{created['id']}", headers=support.headers_for(alice)).json()
    clock.advance(minutes=15)

    response = client.get(detail["download"]["url"], headers=support.headers_for(alice))
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "download_link_expired"


def test_download_requires_identity(client, session, settings, clock, storage, alice, bob):
    created = create(client, alice, clock).json()
    client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "approve"},
        headers=support.headers_for(bob),
    )
    support.generate(session, settings=settings, clock=clock, storage=storage)
    detail = client.get(f"/api/audit/exports/{created['id']}", headers=support.headers_for(alice)).json()

    response = client.get(detail["download"]["url"])
    assert response.status_code == 401


def test_list_returns_own_requests(client, alice, clock):
    create(client, alice, clock)
    create(client, alice, clock)
    response = client.get("/api/audit/exports", headers=support.headers_for(alice))
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert len(body["items"]) == 2
    assert body["items"][0]["download"] is None or body["items"][0]["download"]["url"] is None


def test_list_hides_other_org(client, alice, clock):
    create(client, alice, clock)
    outsider = support.principal("外部审计", org=support.ORG_B)
    response = client.get("/api/audit/exports", headers=support.headers_for(outsider))
    assert response.json()["total"] == 0


def test_validation_error_for_missing_field(client, alice):
    response = client.post(
        "/api/audit/exports", json={"reason": "缺少时间范围"}, headers=support.headers_for(alice)
    )
    assert response.status_code == 422


def test_reject_via_http(client, alice, bob, clock):
    created = create(client, alice, clock).json()
    response = client.post(
        f"/api/audit/exports/{created['id']}/approval",
        json={"decision": "reject", "note": "范围需要缩小到单站点"},
        headers=support.headers_for(bob),
    )
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["export"] is None
