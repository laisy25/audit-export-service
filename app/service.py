"""核心用例：申请 → 审批 → 生成 → 下载。

业务规则集中在这一层，HTTP 层只做解析与序列化，worker 只做调度，
测试可以不起 HTTP 直接打这里。

四条硬规则（对应验收）都落在这里，并且数据库层各有一条 CHECK 兜底：
1. 申请人不能审批自己的申请（403）；
2. 时间范围 ≤ 31 天（超了 422）；
3. 下载链接 15 分钟后失效、最多 3 次（第 4 次 410）；
4. 申请 / 审批 / 下载都写审计记录。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import audit, db
from app.clock import Clock
from app.config import Settings
from app.errors import ApiError, conflict, forbidden, gone, invalid, not_found
from app.iam import Principal
from app.models import AuditExportJob, AuditExportLink, AuditExportRequest, AuditLog
from app.watermark import Watermark

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CreateRequestData:
    reason: str
    range_from: datetime
    range_to: datetime
    org_id: uuid.UUID | None = None
    site_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class DownloadTicket:
    request: AuditExportRequest
    job: AuditExportJob
    link_id: uuid.UUID
    download_no: int
    remaining: int
    expires_at: datetime


def _aware(value: datetime, tz) -> datetime:
    """naive 一律按业务时区解释：客户侧前端漏传时区时不要静默当成 UTC。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=tz)
    return value


def make_request_no(now: datetime, tz) -> str:
    return f"EX-{now.astimezone(tz).strftime('%Y%m%d')}-{secrets.token_hex(4)}"


@dataclass(frozen=True, slots=True)
class DenialEvent:
    """被拒绝的尝试。业务事务会因为抛错回滚，所以拒绝记录由调用方在回滚之后补写。"""

    action: str
    org_id: uuid.UUID
    site_id: uuid.UUID | None
    request_id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_name: str | None
    occurred_at: datetime
    detail: dict


def denial_event(
    *,
    principal: Principal | None,
    request: AuditExportRequest,
    action: str,
    reason: str,
    clock: Clock,
    extra: dict | None = None,
) -> DenialEvent:
    return DenialEvent(
        action=action,
        org_id=request.org_id,
        site_id=request.site_id,
        request_id=request.id,
        actor_id=principal.id if principal else None,
        actor_name=principal.name if principal else None,
        occurred_at=clock.now(),
        detail={"reason": reason, "request_no": request.request_no, **(extra or {})},
    )


def flush_denial(event: DenialEvent) -> None:
    """在业务事务已经回滚之后补写拒绝事件（调用方保证此时不持有链锁）。

    如果和业务异常写在同一个事务里，回滚会把这条记录一起丢掉；
    而如果在外层事务还持有 advisory 锁时另开连接写，会把自己锁死——
    所以这个动作只在事务收尾之后执行。
    """
    with db.session_scope() as session:
        audit.record(
            session,
            actor=None,
            actor_id=event.actor_id,
            actor_name=event.actor_name,
            action=event.action,
            target_type="audit_export_request",
            target_id=str(event.request_id),
            org_id=event.org_id,
            site_id=event.site_id,
            correlation_id=event.request_id,
            occurred_at=event.occurred_at,
            detail=event.detail,
        )


def _with_denial(error: ApiError, event: DenialEvent) -> ApiError:
    """把拒绝事件挂到异常上，交给 HTTP 层在事务收尾后补写。"""
    error.audit_denial = event  # type: ignore[attr-defined]
    return error


def watermark_of(request: AuditExportRequest, tz) -> Watermark:
    return Watermark(
        request_no=request.request_no,
        requester_id=str(request.created_by),
        requester_name=request.requester_name,
        requested_at=request.created_at,
        tz=tz,
    )


# —— 可见性 ——
def can_see(principal: Principal, request: AuditExportRequest) -> bool:
    return principal.in_org_scope(request.org_id) and principal.site_allowed(request.site_id)


def visible_or_404(session: Session, principal: Principal, request_id: uuid.UUID) -> AuditExportRequest:
    request = session.get(AuditExportRequest, request_id)
    if request is None or request.deleted_at is not None or not can_see(principal, request):
        # 越权与不存在统一返回 404：不让人用 id 探测别的 org 有没有这条申请
        raise not_found("导出申请")
    return request


def validate_range(settings: Settings, clock: Clock, range_from: datetime, range_to: datetime):
    tz = settings.tz
    start = _aware(range_from, tz)
    end = _aware(range_to, tz)
    now = clock.now()
    if end <= start:
        raise invalid("range_invalid", "结束时间必须晚于开始时间", range_from=start.isoformat(), range_to=end.isoformat())
    span = end - start
    limit = timedelta(days=settings.max_range_days)
    if span > limit:
        # 验收 2：超过 31 天直接拒绝，不做"自动截断"——截断会让人以为导全了
        raise invalid(
            "range_too_long",
            f"时间范围不能超过 {settings.max_range_days} 天",
            span_seconds=int(span.total_seconds()),
            limit_seconds=int(limit.total_seconds()),
        )
    if end > now + settings.clock_skew:
        raise invalid("range_in_future", "结束时间不能晚于当前时间", now=now.isoformat(), range_to=end.isoformat())
    return start, end


def validate_reason(settings: Settings, reason: str) -> str:
    text = (reason or "").strip()
    if len(text) < settings.min_reason_chars:
        raise invalid(
            "reason_too_short",
            f"导出原因至少 {settings.min_reason_chars} 个字",
            min_chars=settings.min_reason_chars,
            actual=len(text),
        )
    if len(text) > settings.max_reason_chars:
        raise invalid(
            "reason_too_long",
            f"导出原因不能超过 {settings.max_reason_chars} 个字",
            max_chars=settings.max_reason_chars,
            actual=len(text),
        )
    return text


def create_request(
    session: Session,
    *,
    settings: Settings,
    clock: Clock,
    principal: Principal,
    data: CreateRequestData,
) -> AuditExportRequest:
    principal.require_auditor()
    reason = validate_reason(settings, data.reason)
    start, end = validate_range(settings, clock, data.range_from, data.range_to)

    org_id = data.org_id or principal.primary_org_id
    principal.assert_org(org_id)
    principal.assert_site(data.site_id)

    now = clock.now()
    request = AuditExportRequest(
        id=uuid.uuid4(),
        org_id=org_id,
        site_id=data.site_id,
        request_no=make_request_no(now, settings.tz),
        created_by=principal.id,
        requester_name=principal.name,
        reason=reason,
        range_from=start,
        range_to=end,
        status="pending_approval",
        created_at=now,
        updated_at=now,
    )
    # 导出号带 4 字节随机，撞号概率可忽略；撞了就换一个再插，最终由唯一索引兜底
    for attempt in range(5):
        taken = session.execute(
            select(func.count()).select_from(AuditExportRequest).where(
                AuditExportRequest.request_no == request.request_no
            )
        ).scalar_one()
        if not taken:
            break
        if attempt == 4:
            raise conflict("request_no_exhausted", "导出号生成失败，请重试")
        request.request_no = make_request_no(now, settings.tz)
    session.add(request)
    session.flush()

    audit.record(
        session,
        actor=principal,
        action=audit.ACTION_REQUESTED,
        target_type="audit_export_request",
        target_id=str(request.id),
        org_id=org_id,
        site_id=data.site_id,
        correlation_id=request.id,
        occurred_at=now,
        detail={
            "request_no": request.request_no,
            "range_from": start.isoformat(),
            "range_to": end.isoformat(),
            "span_seconds": int((end - start).total_seconds()),
            "reason": reason,
        },
    )
    session.flush()
    return request


def decide(
    session: Session,
    *,
    settings: Settings,
    clock: Clock,
    principal: Principal,
    request_id: uuid.UUID,
    decision: str,
    note: str | None = None,
) -> AuditExportRequest:
    if decision not in ("approve", "reject"):
        raise invalid("decision_invalid", "decision 只能是 approve 或 reject")

    # 行锁：两个审批人同时点，只有一个能改状态
    request = (
        session.execute(
            select(AuditExportRequest)
            .where(AuditExportRequest.id == request_id)
            .with_for_update()
        )
        .scalar_one_or_none()
    )
    if request is None or request.deleted_at is not None or not can_see(principal, request):
        raise not_found("导出申请")

    principal.require_auditor()
    now = clock.now()

    # 验收 1：申请人自己审批 → 403。先判身份再看状态，避免"已通过"把这个错掩盖成 409
    if request.created_by == principal.id:
        error = forbidden(
            "self_approval_denied",
            "申请人不能审批自己的导出申请",
            request_no=request.request_no,
        )
        error.audit_denial = _audit_approval_denied(
            principal=principal, request=request, reason="self_approval", clock=clock, decision=decision
        )
        raise error

    if request.status != "pending_approval":
        raise conflict(
            "state_conflict",
            f"该申请当前状态为 {request.status}，不能再次审批",
            status=request.status,
        )

    request.decided_by = principal.id
    request.decider_name = principal.name
    request.decided_at = now
    request.decision_note = (note or "").strip() or None
    request.updated_at = now

    if decision == "reject":
        request.status = "rejected"
        audit.record(
            session,
            actor=principal,
            action=audit.ACTION_REJECTED,
            target_type="audit_export_request",
            target_id=str(request.id),
            org_id=request.org_id,
            site_id=request.site_id,
            correlation_id=request.id,
            occurred_at=now,
            detail={"request_no": request.request_no, "note": request.decision_note},
        )
        session.flush()
        return request

    request.status = "approved"
    job = AuditExportJob(
        id=uuid.uuid4(),
        org_id=request.org_id,
        request_id=request.id,
        status="queued",
        attempts=0,
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    audit.record(
        session,
        actor=principal,
        action=audit.ACTION_APPROVED,
        target_type="audit_export_request",
        target_id=str(request.id),
        org_id=request.org_id,
        site_id=request.site_id,
        correlation_id=request.id,
        occurred_at=now,
        detail={"request_no": request.request_no, "job_id": str(job.id), "note": request.decision_note},
    )
    session.flush()
    return request


def _audit_approval_denied(
    *, principal: Principal, request: AuditExportRequest, reason: str, clock: Clock, decision: str
) -> "DenialEvent":
    return denial_event(
        principal=principal,
        request=request,
        action=audit.ACTION_APPROVAL_DENIED,
        reason=reason,
        clock=clock,
        extra={"attempted_decision": decision},
    )


def list_requests(
    session: Session, *, principal: Principal, page: int = 1, size: int = 20
) -> tuple[list[AuditExportRequest], int]:
    principal.require_auditor()
    page = max(1, page)
    size = min(max(1, size), 100)
    stmt = select(AuditExportRequest).where(
        AuditExportRequest.org_id.in_(principal.org_ids),
        AuditExportRequest.deleted_at.is_(None),
    )
    if principal.site_ids is not None:
        stmt = stmt.where(AuditExportRequest.site_id.in_(principal.site_ids))
    total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        session.execute(
            stmt.order_by(AuditExportRequest.created_at.desc(), AuditExportRequest.id)
            .offset((page - 1) * size)
            .limit(size)
        )
        .scalars()
        .all()
    )
    return rows, int(total)


def latest_link(session: Session, request_id: uuid.UUID) -> AuditExportLink | None:
    return session.execute(
        select(AuditExportLink).where(AuditExportLink.request_id == request_id)
    ).scalar_one_or_none()


def job_of(session: Session, request_id: uuid.UUID) -> AuditExportJob | None:
    return session.execute(
        select(AuditExportJob).where(AuditExportJob.request_id == request_id)
    ).scalar_one_or_none()


def issue_link(
    session: Session, *, settings: Settings, clock: Clock, request: AuditExportRequest
) -> AuditExportLink:
    """生成下载链接。

    一单一链：有效期的绝对时刻与次数上限在库里，"再打开一次详情页"拿到的是同一条链接，
    不会重新计时；想重新计时只能重新走一遍申请审批。
    """
    now = clock.now()
    link = AuditExportLink(
        id=uuid.uuid4(),
        org_id=request.org_id,
        request_id=request.id,
        nonce=secrets.token_hex(16),
        expires_at=now + settings.link_ttl,
        download_limit=settings.download_limit,
        download_count=0,
        created_at=now,
        updated_at=now,
    )
    session.add(link)
    session.flush()
    return link


def _signature(settings: Settings, link_id: uuid.UUID, nonce: str) -> str:
    material = f"v1|{link_id}|{nonce}".encode("utf-8")
    return hmac.new(settings.link_signing_key.encode("utf-8"), material, hashlib.sha256).hexdigest()[:40]


def build_token(settings: Settings, link: AuditExportLink) -> str:
    return f"v1.{link.id}.{link.nonce}.{_signature(settings, link.id, link.nonce)}"


def parse_token(settings: Settings, raw: str) -> tuple[uuid.UUID, str] | None:
    """签名不通过的令牌一律当作不存在，不做"格式对但已过期"之类的细节区分。"""
    parts = (raw or "").strip().split(".")
    if len(parts) != 4 or parts[0] != "v1":
        return None
    try:
        link_id = uuid.UUID(parts[1])
    except ValueError:
        return None
    nonce, signature = parts[2], parts[3]
    if not hmac.compare_digest(signature, _signature(settings, link_id, nonce)):
        return None
    return link_id, nonce


def download_path(settings: Settings, link: AuditExportLink) -> str:
    token = build_token(settings, link)
    return f"/api/audit/exports/{link.request_id}/download?token={quote(token, safe='')}"


def _audit_download_denied(
    *, principal: Principal, request: AuditExportRequest, reason: str, clock: Clock, extra: dict | None = None
) -> "DenialEvent":
    return denial_event(
        principal=principal,
        request=request,
        action=audit.ACTION_DOWNLOAD_DENIED,
        reason=reason,
        clock=clock,
        extra=extra,
    )


def consume_download(
    session: Session,
    *,
    settings: Settings,
    clock: Clock,
    principal: Principal,
    request_id: uuid.UUID,
    raw_token: str,
    client_ip: str | None = None,
) -> DownloadTicket:
    now = clock.now()
    parsed = parse_token(settings, raw_token)
    if parsed is None:
        raise not_found("下载链接")
    link_id, nonce = parsed
    link = session.get(AuditExportLink, link_id)
    if link is None or link.nonce != nonce or link.request_id != request_id:
        # 令牌错 / 令牌与申请不匹配 / nonce 已被轮换：统一 404
        raise not_found("下载链接")

    request = session.get(AuditExportRequest, link.request_id)
    if request is None or request.deleted_at is not None:
        raise not_found("导出申请")

    if not principal.in_org_scope(request.org_id):
        raise _with_denial(
            forbidden("download_forbidden", "该导出不属于你的数据范围"),
            _audit_download_denied(
                principal=principal, request=request, reason="org_out_of_scope", clock=clock
            ),
        )

    if link.revoked_at is not None:
        raise _with_denial(
            gone("download_link_revoked", "下载链接已被回收"),
            _audit_download_denied(principal=principal, request=request, reason="revoked", clock=clock),
        )

    if request.status != "ready":
        raise conflict(
            "export_not_ready",
            f"导出尚未就绪（当前状态 {request.status}）",
            status=request.status,
        )

    # 一次性原子判断：次数、有效期、回收三个条件写在同一条 UPDATE 的 WHERE 里。
    # 先查后改会在并发下放过第 4 次请求，数据库 CHECK 也会在最后一道把它拦下。
    result = session.execute(
        update(AuditExportLink)
        .where(
            AuditExportLink.id == link.id,
            AuditExportLink.download_count < AuditExportLink.download_limit,
            AuditExportLink.expires_at > now,
            AuditExportLink.revoked_at.is_(None),
        )
        .values(
            download_count=AuditExportLink.download_count + 1,
            last_download_at=now,
            updated_at=now,
        )
        .returning(AuditExportLink.download_count)
    )
    new_count = result.scalar_one_or_none()
    if new_count is None:
        # 没抢到：判断到底是过期还是次数用完，给出可区分的 code（都返回 410）
        fresh = session.execute(
            select(AuditExportLink.expires_at, AuditExportLink.download_count, AuditExportLink.download_limit)
            .where(AuditExportLink.id == link.id)
            .with_for_update()
        ).one()
        if fresh.expires_at <= now:
            raise _with_denial(
                gone(
                    "download_link_expired",
                    "下载链接已过期（有效期 15 分钟）",
                    expires_at=fresh.expires_at.isoformat(),
                    now=now.isoformat(),
                ),
                _audit_download_denied(
                    principal=principal,
                    request=request,
                    reason="expired",
                    clock=clock,
                    extra={"expires_at": fresh.expires_at.isoformat()},
                ),
            )
        raise _with_denial(
            gone(
                "download_link_exhausted",
                f"下载链接已用完（最多 {fresh.download_limit} 次）",
                download_count=fresh.download_count,
                download_limit=fresh.download_limit,
            ),
            _audit_download_denied(
                principal=principal,
                request=request,
                reason="exhausted",
                clock=clock,
                extra={"download_count": fresh.download_count, "download_limit": fresh.download_limit},
            ),
        )

    job = session.execute(
        select(AuditExportJob).where(AuditExportJob.request_id == request.id)
    ).scalar_one()

    audit.record(
        session,
        actor=principal,
        action=audit.ACTION_DOWNLOADED,
        target_type="audit_export_request",
        target_id=str(request.id),
        org_id=request.org_id,
        site_id=request.site_id,
        correlation_id=request.id,
        occurred_at=now,
        detail={
            "request_no": request.request_no,
            "download_no": int(new_count),
            "download_limit": int(link.download_limit),
            "remaining": int(link.download_limit) - int(new_count),
            "filename": job.filename,
            "byte_size": job.byte_size,
            "content_sha256": job.content_sha256,
            "client_ip": client_ip,
        },
    )
    return DownloadTicket(
        request=request,
        job=job,
        link_id=link.id,
        download_no=int(new_count),
        remaining=int(link.download_limit) - int(new_count),
        expires_at=link.expires_at,
    )


def compensate_download(session: Session, *, link_id: uuid.UUID, clock: Clock) -> None:
    """文件读失败时把这一次还回去：次数只能留给真正拿到文件的请求。"""
    session.execute(
        update(AuditExportLink)
        .where(AuditExportLink.id == link_id, AuditExportLink.download_count > 0)
        .values(download_count=AuditExportLink.download_count - 1, updated_at=clock.now())
    )


def read_audit_logs(
    session: Session, *, principal: Principal, request_id: uuid.UUID | None = None, page: int = 1, size: int = 100
) -> tuple[list[AuditLog], int]:
    principal.require_auditor()
    stmt = select(AuditLog).where(AuditLog.org_id.in_(principal.org_ids))
    if request_id is not None:
        stmt = stmt.where(AuditLog.correlation_id == request_id)
    if principal.site_ids is not None:
        stmt = stmt.where(AuditLog.site_id.in_(principal.site_ids))
    total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        session.execute(
            stmt.order_by(AuditLog.chain_seq.asc()).offset((max(1, page) - 1) * size).limit(size)
        )
        .scalars()
        .all()
    )
    return rows, int(total)
