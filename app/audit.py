"""审计记录写入：只追加 + 哈希链。

为什么要有链：审计模块自己的日志如果谁能改，整个模块就没有意义。
每条记录的 record_hash = sha256(prev_hash + 规范化后的记录内容)，
`verify_chain()` 可离线复算；数据库层还有触发器禁止 UPDATE/DELETE。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import db
from app.iam import Principal
from app.models import AuditLog

GENESIS_HASH = "0" * 64

# 动作词表：申请 / 审批 / 下载三类是验收要求，其余是运营需要
ACTION_REQUESTED = "audit_export.requested"
ACTION_APPROVED = "audit_export.approved"
ACTION_REJECTED = "audit_export.rejected"
ACTION_APPROVAL_DENIED = "audit_export.approval_denied"
ACTION_GENERATION_STARTED = "audit_export.generation_started"
ACTION_GENERATED = "audit_export.generated"
ACTION_GENERATION_FAILED = "audit_export.generation_failed"
ACTION_DOWNLOADED = "audit_export.downloaded"
ACTION_DOWNLOAD_DENIED = "audit_export.download_denied"


def canonical(payload: dict[str, Any]) -> str:
    """排序键 + 紧凑分隔符：同一份内容必须永远序列化成同一个字符串。"""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def chain_hash(prev_hash: str | None, payload: dict[str, Any]) -> str:
    material = (prev_hash or GENESIS_HASH) + "|" + canonical(payload)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _payload_of(row: AuditLog) -> dict[str, Any]:
    return {
        "org_id": str(row.org_id),
        "site_id": str(row.site_id) if row.site_id else None,
        "chain_seq": row.chain_seq,
        "occurred_at": row.occurred_at.isoformat(),
        "actor_id": str(row.actor_id) if row.actor_id else None,
        "actor_name": row.actor_name,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "correlation_id": str(row.correlation_id) if row.correlation_id else None,
        "detail": row.detail or {},
    }


def record(
    session: Session,
    *,
    actor: Principal | None,
    action: str,
    target_type: str,
    target_id: str | None = None,
    org_id: uuid.UUID | None = None,
    site_id: uuid.UUID | None = None,
    correlation_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
    occurred_at: datetime,
    actor_id: uuid.UUID | None = None,
    actor_name: str | None = None,
) -> AuditLog:
    """追加一条审计记录。调用方必须在同一事务里提交业务变更，两者同生共死。"""
    resolved_org = org_id if org_id is not None else (actor.primary_org_id if actor else None)
    if resolved_org is None:
        raise ValueError("record() 需要 org_id")

    # 同一 org 的链必须串行追加，否则两个事务会读到同一个 prev_hash，链分叉
    db.advisory_xact_lock(session, f"audit-chain:{resolved_org}")

    prev = session.execute(
        select(AuditLog.record_hash)
        .where(AuditLog.org_id == resolved_org)
        .order_by(AuditLog.chain_seq.desc())
        .limit(1)
    ).scalar_one_or_none()
    prev = prev or GENESIS_HASH
    seq = session.execute(text("SELECT nextval('audit_log_chain_seq')")).scalar_one()

    row = AuditLog(
        org_id=resolved_org,
        site_id=site_id,
        chain_seq=int(seq),
        occurred_at=occurred_at,
        actor_id=actor_id if actor_id is not None else (actor.id if actor else None),
        actor_name=actor_name if actor_name is not None else (actor.name if actor else None),
        action=action,
        target_type=target_type,
        target_id=target_id,
        correlation_id=correlation_id,
        detail=detail or {},
        prev_hash=prev,
    )
    row.record_hash = chain_hash(prev, _payload_of(row))
    session.add(row)
    session.flush()
    return row


def verify_chain(session: Session, org_id: uuid.UUID) -> tuple[bool, int, str | None]:
    """复算整条链。返回 (是否完整, 记录数, 第一个断裂处的 record id)。"""
    rows = (
        session.execute(
            select(AuditLog)
            .where(AuditLog.org_id == org_id)
            .order_by(AuditLog.chain_seq.asc())
        )
        .scalars()
        .all()
    )
    prev = GENESIS_HASH
    for row in rows:
        if row.prev_hash != prev:
            return False, len(rows), str(row.id)
        expected = chain_hash(prev, _payload_of(row))
        # updated_at / id 等字段不参与哈希，只有内容参与，避免"改一下时间戳就断链"以外的噪声
        if expected != row.record_hash:
            return False, len(rows), str(row.id)
        prev = row.record_hash
    return True, len(rows), None
