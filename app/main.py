"""应用装配。

uvicorn 用工厂模式启动：
    uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8093
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app import __version__, db
from app.api import router as audit_router
from app.clock import Clock, SystemClock
from app.config import Settings
from app.errors import install_error_handlers
from app.iam import HeaderPrincipalProvider, PrincipalProvider
from app.storage import LocalPrivateStorage, ObjectStorage


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    storage: ObjectStorage | None = None,
    principal_provider: PrincipalProvider | None = None,
) -> FastAPI:
    resolved = settings or Settings.from_env()
    db.configure(resolved.database_url)

    app = FastAPI(
        title="会员空间平台 · 审计导出",
        version=__version__,
        description="导出申请 / 审批 / 异步生成 / 限次限时下载",
    )
    app.state.settings = resolved
    app.state.clock = clock or SystemClock()
    app.state.storage = storage or LocalPrivateStorage(resolved.storage_root)
    app.state.principal_provider = principal_provider or HeaderPrincipalProvider()

    if resolved.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved.cors_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )

    install_error_handlers(app)
    app.include_router(audit_router)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        with db.session_scope() as session:
            session.execute(text("SELECT 1"))
        storage_ok = app.state.storage is not None
        return {
            "status": "ok" if storage_ok else "degraded",
            "db": "ok",
            "storage": "ok" if storage_ok else "unavailable",
            "version": __version__,
        }

    return app
