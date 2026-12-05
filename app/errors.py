"""统一的错误信封。

所有业务错误都带稳定 code（前端按 code 分支，不解析中文文案），
HTTP 状态只分四类：400 参数/422 语义、403 越权、404 不存在、409 状态冲突、410 链接失效。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class ApiError(Exception):
    """业务异常。code 是给调用方看的稳定标识。

    `audit_denial` 由业务层挂上来（见 app.service.DenialEvent）：
    拒绝事件必须在业务事务回滚之后再写，否则会和异常一起被回滚。
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.audit_denial: Any = None

    def to_body(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


# —— 常用构造器：集中在一处，避免同一含义散落多个 code ——
def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what}不存在")


def forbidden(code: str, message: str, **details: Any) -> ApiError:
    return ApiError(403, code, message, details)


def conflict(code: str, message: str, **details: Any) -> ApiError:
    return ApiError(409, code, message, details)


def invalid(code: str, message: str, **details: Any) -> ApiError:
    return ApiError(422, code, message, details)


def gone(code: str, message: str, **details: Any) -> ApiError:
    return ApiError(410, code, message, details)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        event = getattr(exc, "audit_denial", None)
        if event is not None:
            # 注意顺序：业务的 session_scope 已经回滚（异常穿过 with 时），这里再写不会自锁
            try:
                from app import service

                service.flush_denial(event)
            except Exception:  # pragma: no cover - 审计补写失败不能把 403 变成 500
                logger.warning("拒绝事件补写失败", exc_info=True)
        return JSONResponse(status_code=exc.status, content=exc.to_body())

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": "服务内部错误", "details": {}}},
        )
