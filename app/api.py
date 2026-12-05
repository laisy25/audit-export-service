"""HTTP 层：只做解析、鉴权、序列化。业务规则都在 app.service。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from app import db, service
from app.clock import Clock
from app.config import Settings
from app.errors import ApiError
from app.iam import Principal
from app.storage import ObjectStorage, StorageError
from app.watermark import content_disposition

router = APIRouter(prefix="/api/audit", tags=["audit-export"])


# —— 依赖：全部从 app.state 取，测试可以整体替换（时钟、存储、主体解析）——
def settings_of(request: Request) -> Settings:
    return request.app.state.settings


def clock_of(request: Request) -> Clock:
    return request.app.state.clock


def storage_of(request: Request) -> ObjectStorage:
    return request.app.state.storage


def principal_of(request: Request) -> Principal:
    return request.app.state.principal_provider.resolve(request)


SettingsDep = Annotated[Settings, Depends(settings_of)]
ClockDep = Annotated[Clock, Depends(clock_of)]
StorageDep = Annotated[ObjectStorage, Depends(storage_of)]
PrincipalDep = Annotated[Principal, Depends(principal_of)]


class CreateExportIn(BaseModel):
    reason: str = Field(description="导出原因，必填")
    range_from: datetime
    range_to: datetime
    org_id: uuid.UUID | None = None
    site_id: uuid.UUID | None = None


class ApprovalIn(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=500)


def _iso(value: datetime | None, settings: Settings) -> str | None:
    return value.astimezone(settings.tz).isoformat() if value is not None else None


def _serialize(session, settings: Settings, request, *, include_token: bool = True) -> dict[str, Any]:
    job = service.job_of(session, request.id)
    link = service.latest_link(session, request.id)
    export = None
    if job is not None and job.status == "succeeded":
        export = {
            "filename": job.filename,
            "row_count": job.row_count,
            "page_count": job.page_count,
            "page_size": job.page_size,
            "byte_size": job.byte_size,
            "content_sha256": job.content_sha256,
            "storage_key": job.storage_key,
        }
    download = None
    if link is not None:
        download = {
            "expires_at": _iso(link.expires_at, settings),
            "download_limit": link.download_limit,
            "download_count": link.download_count,
            "remaining": max(0, link.download_limit - link.download_count),
            "revoked": link.revoked_at is not None,
            "url": service.download_path(settings, link) if include_token else None,
        }
    return {
        "id": str(request.id),
        "request_no": request.request_no,
        "org_id": str(request.org_id),
        "site_id": str(request.site_id) if request.site_id else None,
        "status": request.status,
        "reason": request.reason,
        "range_from": _iso(request.range_from, settings),
        "range_to": _iso(request.range_to, settings),
        "requester": {"id": str(request.created_by), "name": request.requester_name},
        "decision": {
            "decided_by": str(request.decided_by) if request.decided_by else None,
            "decider_name": request.decider_name,
            "decided_at": _iso(request.decided_at, settings),
            "note": request.decision_note,
        },
        "created_at": _iso(request.created_at, settings),
        "ready_at": _iso(request.ready_at, settings),
        "export": export,
        "download": download,
    }


@router.post("/exports", status_code=201)
def create_export(
    payload: CreateExportIn,
    request: Request,
    settings: SettingsDep,
    clock: ClockDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    with db.session_scope() as session:
        created = service.create_request(
            session,
            settings=settings,
            clock=clock,
            principal=principal,
            data=service.CreateRequestData(
                reason=payload.reason,
                range_from=payload.range_from,
                range_to=payload.range_to,
                org_id=payload.org_id,
                site_id=payload.site_id,
            ),
        )
        return _serialize(session, settings, created)


@router.get("/exports")
def list_exports(
    settings: SettingsDep,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    with db.session_scope() as session:
        rows, total = service.list_requests(session, principal=principal, page=page, size=size)
        return {
            "items": [_serialize(session, settings, row, include_token=False) for row in rows],
            "total": total,
            "page": page,
            "size": size,
        }


@router.get("/exports/{request_id}")
def get_export(
    request_id: uuid.UUID, settings: SettingsDep, principal: PrincipalDep
) -> dict[str, Any]:
    with db.session_scope() as session:
        found = service.visible_or_404(session, principal, request_id)
        return _serialize(session, settings, found)


@router.post("/exports/{request_id}/approval")
def approve_or_reject(
    request_id: uuid.UUID,
    payload: ApprovalIn,
    settings: SettingsDep,
    clock: ClockDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    with db.session_scope() as session:
        decided = service.decide(
            session,
            settings=settings,
            clock=clock,
            principal=principal,
            request_id=request_id,
            decision=payload.decision,
            note=payload.note,
        )
        return _serialize(session, settings, decided)


@router.get("/exports/{request_id}/download")
def download(
    request_id: uuid.UUID,
    request: Request,
    settings: SettingsDep,
    clock: ClockDep,
    storage: StorageDep,
    principal: PrincipalDep,
    token: str = Query(min_length=8),
) -> Response:
    with db.session_scope() as session:
        ticket = service.consume_download(
            session,
            settings=settings,
            clock=clock,
            principal=principal,
            request_id=request_id,
            raw_token=token,
            client_ip=request.client.host if request.client else None,
        )
    # 事务到这里已经提交：计数与"下载成功"的审计落库，文件读取放在事务外，
    # 免得一个大文件把同 org 的审计写入一起堵住。
    try:
        data = storage.read(ticket.job.storage_key)
    except StorageError as exc:
        # 文件读失败就把这次次数还回去，否则一次基础设施抖动会白吃掉一次下载机会
        with db.session_scope() as session:
            service.compensate_download(session, link_id=ticket.link_id, clock=clock)
        raise ApiError(
            503,
            "storage_unavailable",
            "导出文件暂时不可用，请稍后重试",
            {"detail": str(exc)},
        ) from exc
    headers = {
        "Content-Disposition": content_disposition(ticket.job.filename),
        "Content-Type": "text/csv; charset=utf-8",
        "X-Export-Request-No": ticket.request.request_no,
        "X-Export-Download-No": str(ticket.download_no),
        "X-Export-Download-Remaining": str(ticket.remaining),
        "X-Export-Content-Sha256": ticket.job.content_sha256 or "",
        "Cache-Control": "no-store",
    }
    return Response(content=data, media_type="text/csv; charset=utf-8", headers=headers)


@router.get("/logs")
def audit_logs(
    principal: PrincipalDep,
    settings: SettingsDep,
    request_id: uuid.UUID | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    with db.session_scope() as session:
        rows, total = service.read_audit_logs(
            session, principal=principal, request_id=request_id, page=page, size=size
        )
        return {
            "items": [
                {
                    "id": str(row.id),
                    "chain_seq": row.chain_seq,
                    "occurred_at": _iso(row.occurred_at, settings),
                    "action": row.action,
                    "actor_id": str(row.actor_id) if row.actor_id else None,
                    "actor_name": row.actor_name,
                    "target_type": row.target_type,
                    "target_id": row.target_id,
                    "correlation_id": str(row.correlation_id) if row.correlation_id else None,
                    "detail": row.detail,
                    "record_hash": row.record_hash,
                    "prev_hash": row.prev_hash,
                }
                for row in rows
            ],
            "total": total,
        }
