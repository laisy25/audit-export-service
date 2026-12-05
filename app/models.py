"""数据模型。

统一约定：id(UUID) / org_id / site_id / created_at / created_by / updated_at / deleted_at(软删)。
金额本单不涉及；导出记录里只有计数与字节数。

规范层面的硬约束放在数据库上（CHECK / 部分唯一索引 / 触发器），
应用层再校验一遍只是为了让错误信息友好——判据永远以数据库为准。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 状态机：pending_approval → approved → generating → ready
#                     ↘ rejected          ↘ failed
REQUEST_STATUSES = (
    "pending_approval",
    "approved",
    "rejected",
    "generating",
    "ready",
    "failed",
)
JOB_STATUSES = ("queued", "running", "succeeded", "failed")


def _sql_in(values: tuple[str, ...]) -> str:
    """把状态元组渲染成 SQL 字面量列表，供 CHECK 使用（值全部是本模块内的常量）。"""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)


class AuditExportRequest(Base, TimestampMixin):
    """一次导出申请。审批人、原因、时间范围都在这里冻结。"""

    __tablename__ = "audit_export_request"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    request_no: Mapped[str] = mapped_column(String(40), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    requester_name: Mapped[str] = mapped_column(String(120), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    range_from: Mapped[datetime] = mapped_column(nullable=False)
    range_to: Mapped[datetime] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_approval")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    decider_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        UniqueConstraint("request_no", name="uq_audit_export_request_no"),
        CheckConstraint(f"status IN {_sql_in(REQUEST_STATUSES)}", name="ck_export_status"),
        CheckConstraint("range_to > range_from", name="ck_export_range_order"),
        # 规范硬上限 31 天：应用层可配更严（AUDIT_MAX_RANGE_DAYS），但不能突破这里
        CheckConstraint("range_to <= range_from + interval '31 days'", name="ck_export_range_span"),
        # 审批人不能是申请人——这条验收在数据库层面也不可绕过
        CheckConstraint(
            "decided_by IS NULL OR decided_by <> created_by", name="ck_export_no_self_approval"
        ),
        CheckConstraint("char_length(btrim(reason)) >= 10", name="ck_export_reason_len"),
        CheckConstraint("char_length(reason) <= 500", name="ck_export_reason_max"),
        Index("ix_export_org_created", "org_id", "created_at"),
        Index("ix_export_status_created", "status", "created_at"),
    )


class AuditExportJob(Base, TimestampMixin):
    """生成任务。一个申请最多一个任务（唯一索引），重复审批不会造出两条。"""

    __tablename__ = "audit_export_job"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_export_request.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        UniqueConstraint("request_id", name="uq_export_job_request"),
        CheckConstraint(f"status IN {_sql_in(JOB_STATUSES)}", name="ck_job_status"),
        CheckConstraint("attempts >= 0", name="ck_job_attempts"),
        CheckConstraint("row_count IS NULL OR row_count >= 0", name="ck_job_rows"),
        Index("ix_job_status_locked", "status", "locked_at"),
    )


class AuditExportLink(Base, TimestampMixin):
    """下载链接。

    链接本身不落库：令牌是 `v1.<link_id>.<nonce>.<hmac>`，签名密钥只从环境变量读。
    这样"再打开一次详情页就能看到同一条链接"，既没有把明文凭据写进数据库，
    也不会出现"重新获取链接 = 重新计时"的绕过路径——有效期的绝对时刻在库里。
    """

    __tablename__ = "audit_export_link"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_export_request.id", ondelete="RESTRICT"), nullable=False
    )
    nonce: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    download_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_download_at: Mapped[datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        UniqueConstraint("request_id", name="uq_export_link_request"),
        CheckConstraint("download_limit > 0", name="ck_link_limit"),
        # 并发下也不可能出现第 4 次成功的记录
        CheckConstraint("download_count >= 0 AND download_count <= download_limit", name="ck_link_count"),
        CheckConstraint("expires_at > created_at", name="ck_link_expiry"),
    )


class AuditLog(Base, TimestampMixin):
    """审计记录：只追加。

    每条记录带 prev_hash + record_hash 组成哈希链，配合禁止 UPDATE/DELETE 的触发器，
    事后删改会留下可验证的断点。
    """

    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    chain_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_audit_log_org_time", "org_id", "occurred_at"),
        Index("ix_audit_log_target", "target_type", "target_id"),
        Index("ix_audit_log_action", "action"),
        CheckConstraint("char_length(action) > 0", name="ck_audit_action"),
    )
