"""测试支撑：真实 PostgreSQL、固定时钟、临时私有存储目录。"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.clock import FixedClock
from app.config import Settings
from app.iam import ROLE_ADMIN, ROLE_AUDITOR, ROLE_MEMBER, Principal

REPO_ROOT = Path(__file__).resolve().parents[1]

SIGNING_KEY = "unit-test-signing-key-4f2b9c0d"

# 业务时区固定在 +08:00，方便断言水印里的日期
TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 6, 2, 0, 0, tzinfo=TZ)

ORG_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
ORG_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
SITE_1 = uuid.UUID("aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
SITE_2 = uuid.UUID("aaaaaaa2-aaaa-4aaa-8aaa-aaaaaaaaaaa2")

TABLES = ("audit_log", "audit_export_link", "audit_export_job", "audit_export_request")


def database_url_from_env() -> str | None:
    return os.environ.get("AUDIT_TEST_DATABASE_URL") or os.environ.get("AUDIT_DATABASE_URL")


def ensure_database(url: str) -> None:
    """建测试库（幂等）。连 postgres 库建，避免依赖已经存在。"""
    parsed = make_url(url)
    admin_url = parsed.set(database="postgres")
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": parsed.database}
            ).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{parsed.database}"'))
    finally:
        engine.dispose()


def reset_schema(url: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    finally:
        engine.dispose()


def run_alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AUDIT_DATABASE_URL"] = url
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        # 子进程输出里有中文，Windows 默认按 GBK 解码会炸；显式指定 UTF-8
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def migrate_to_head(url: str) -> None:
    result = run_alembic(url, "upgrade", "head")
    if result.returncode != 0:  # pragma: no cover - 迁移坏了要立刻看到完整输出
        raise AssertionError(f"alembic upgrade head 失败:\n{result.stdout}\n{result.stderr}")


def truncate_all(url: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    finally:
        engine.dispose()


def make_settings(
    database_url: str,
    *,
    storage_root: str | Path = "var/test-private-exports",
    **overrides,
) -> Settings:
    values: dict = {
        "database_url": database_url,
        "storage_root": str(storage_root),
        "timezone": "Asia/Shanghai",
        "link_ttl": timedelta(minutes=15),
        "link_signing_key": SIGNING_KEY,
        "download_limit": 3,
        "max_range_days": 31,
        "page_size": 3,
        "max_export_rows": 1000,
        "max_reason_chars": 500,
        "min_reason_chars": 10,
        "clock_skew": timedelta(seconds=60),
        "worker_poll_seconds": 0.05,
        "worker_stale_seconds": 300,
        "worker_max_attempts": 3,
        "cors_origins": (),
    }
    values.update(overrides)
    return Settings(**values)


def make_clock(at: datetime | None = None) -> FixedClock:
    return FixedClock(at or NOW)


def principal(
    name: str = "张三",
    *,
    role: str = ROLE_AUDITOR,
    org: uuid.UUID = ORG_A,
    sites: tuple[uuid.UUID, ...] | None = None,
    pid: uuid.UUID | None = None,
) -> Principal:
    return Principal(
        id=pid or uuid.uuid4(),
        name=name,
        role=role,
        org_ids=frozenset({org}),
        primary_org_id=org,
        site_ids=frozenset(sites) if sites else None,
    )


def headers_for(person: Principal) -> dict[str, str]:
    values = {
        "X-Actor-Id": str(person.id),
        # HTTP 头必须是 ASCII：中文姓名按百分号编码传，服务端 unquote 还原
        "X-Actor-Name": quote(person.name, safe=""),
        "X-Actor-Role": person.role,
        "X-Actor-Org": str(person.primary_org_id),
    }
    if person.site_ids is not None:
        values["X-Actor-Sites"] = ",".join(str(s) for s in person.site_ids)
    return values


def members() -> tuple[Principal, Principal, Principal]:
    return (
        principal("张三"),
        principal("李四"),
        principal("王五", role=ROLE_MEMBER),
    )


# —— 常用编排：多数用例都需要"建申请 → 审批 → 生成"这三步 ——
# commit 默认 True：这三步在生产里各自是一个独立事务（HTTP 请求 / worker 一轮）。
# 测试里保持同一个长事务会一直持有审计链的 advisory 锁，凡是随后再用 HTTP 打同一 org 的用例都会自锁。
def make_request(
    session,
    *,
    settings,
    clock,
    owner: Principal,
    reason: str = "季度合规抽查，需要核对导出与访问记录",
    days: float = 3,
    site_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    commit: bool = True,
):
    from app import service

    request = service.create_request(
        session,
        settings=settings,
        clock=clock,
        principal=owner,
        data=service.CreateRequestData(
            reason=reason,
            range_from=clock.now() - timedelta(days=days),
            range_to=clock.now() - timedelta(hours=1),
            site_id=site_id,
            org_id=org_id,
        ),
    )
    if commit:
        session.commit()
    return request


def approve(session, *, settings, clock, approver: Principal, request, commit: bool = True):
    from app import service

    decided = service.decide(
        session,
        settings=settings,
        clock=clock,
        principal=approver,
        request_id=request.id,
        decision="approve",
    )
    if commit:
        session.commit()
    return decided


def generate(session, *, settings, clock, storage, worker_id: str = "test-worker", commit: bool = True):
    from app import exporter

    outcome = exporter.run_once(
        session, settings=settings, clock=clock, storage=storage, worker_id=worker_id
    )
    if commit:
        session.commit()
    return outcome


def seed_audit_rows(
    session,
    *,
    clock,
    org_id: uuid.UUID = ORG_A,
    site_id: uuid.UUID | None = SITE_1,
    count: int = 5,
    minutes_ago_start: int = 120,
    step_minutes: int = 5,
    action: str = "document.read",
    actor_name: str = "王五",
    commit: bool = True,
):
    """直接写审计记录，作为导出内容的素材（写完提交，避免长事务占着链锁）。"""
    from app import audit

    rows = []
    for index in range(count):
        occurred = clock.now() - timedelta(minutes=minutes_ago_start - index * step_minutes)
        rows.append(
            audit.record(
                session,
                actor=None,
                actor_name=actor_name,
                actor_id=uuid.uuid4(),
                action=action,
                target_type="document",
                target_id=f"doc-{index + 1:03d}",
                org_id=org_id,
                site_id=site_id,
                occurred_at=occurred,
                detail={"index": index + 1, "result": "ok"},
            )
        )
    if commit:
        session.commit()
    else:
        session.flush()
    return rows


__all__ = [
    "ORG_A",
    "ORG_B",
    "SITE_1",
    "SITE_2",
    "NOW",
    "TZ",
    "SIGNING_KEY",
    "REPO_ROOT",
    "ROLE_ADMIN",
    "ROLE_AUDITOR",
    "ROLE_MEMBER",
    "database_url_from_env",
    "ensure_database",
    "reset_schema",
    "run_alembic",
    "migrate_to_head",
    "truncate_all",
    "make_settings",
    "make_clock",
    "principal",
    "headers_for",
    "members",
    "make_request",
    "approve",
    "generate",
    "seed_audit_rows",
]
