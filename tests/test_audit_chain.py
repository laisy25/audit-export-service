"""审计链：连号、防篡改、多线程追加不分叉。"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import select, text

from app import audit, db, service
from tests import support
from tests.support import NOW, ORG_A, ORG_B


def test_chain_starts_at_genesis(session):
    row = audit.record(
        session, actor=None, action="document.read", target_type="document", org_id=ORG_A, occurred_at=NOW
    )
    session.flush()
    assert row.prev_hash == audit.GENESIS_HASH
    assert len(row.record_hash) == 64


def test_chain_links_consecutive_records(session):
    first = audit.record(
        session, actor=None, action="a", target_type="t", org_id=ORG_A, occurred_at=NOW
    )
    second = audit.record(
        session, actor=None, action="b", target_type="t", org_id=ORG_A, occurred_at=NOW
    )
    session.flush()
    assert second.prev_hash == first.record_hash
    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok and count == 2 and broken is None


def test_chains_are_per_org(session):
    audit.record(session, actor=None, action="a", target_type="t", org_id=ORG_A, occurred_at=NOW)
    other = audit.record(session, actor=None, action="a", target_type="t", org_id=ORG_B, occurred_at=NOW)
    session.flush()
    assert other.prev_hash == audit.GENESIS_HASH
    assert audit.verify_chain(session, ORG_B)[0] is True


def test_detects_tampered_hash(session):
    audit.record(session, actor=None, action="a", target_type="t", org_id=ORG_A, occurred_at=NOW)
    session.flush()
    # 直接插入一条哈希对不上的记录（模拟绕过应用层的事件注入）
    forged_id = uuid.uuid4()
    session.execute(
        text(
            "INSERT INTO audit_log (id, org_id, chain_seq, occurred_at, action, target_type, "
            "detail, prev_hash, record_hash) VALUES (CAST(:id AS uuid), CAST(:org AS uuid), "
            "nextval('audit_log_chain_seq'), :at, 'audit_export.downloaded', 't', '{}'::jsonb, :prev, :hash)"
        ).bindparams(
            id=str(forged_id),
            org=str(ORG_A),
            at=NOW,
            prev="0" * 64,
            hash="f" * 64,
        )
    )
    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok is False
    assert count == 2
    assert broken == str(forged_id)


def test_concurrent_appends_do_not_fork_the_chain(session):
    """两个连接同时追加：advisory lock 保证 prev_hash 不会分叉。"""
    session.commit()

    def writer(name: str):
        with db.session_scope() as worker_session:
            for index in range(5):
                audit.record(
                    worker_session,
                    actor=None,
                    actor_name=name,
                    action="document.read",
                    target_type="document",
                    target_id=f"{name}-{index}",
                    org_id=ORG_A,
                    occurred_at=NOW,
                )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(writer, ["alice", "bob"]))

    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok, broken
    assert count == 10


def test_denial_event_flushed_after_rollback_keeps_chain_valid(session, settings, clock, auditor):
    request = support.make_request(session, settings=settings, clock=clock, owner=auditor)
    session.commit()

    from app.errors import ApiError

    try:
        support.approve(session, settings=settings, clock=clock, approver=auditor, request=request)
    except ApiError as error:
        event = error.audit_denial
        session.rollback()
        service.flush_denial(event)

    ok, count, broken = audit.verify_chain(session, ORG_A)
    assert ok, broken
    assert count == 2
    actions = [
        row.action
        for row in session.execute(select(audit.AuditLog).order_by(audit.AuditLog.chain_seq)).scalars()
    ]
    assert actions == [audit.ACTION_REQUESTED, audit.ACTION_APPROVAL_DENIED]
