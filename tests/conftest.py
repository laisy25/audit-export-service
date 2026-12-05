"""pytest 夹具：会话级建库 + 迁移，用例级清表。

这里刻意不用 SQLite：本单要验证的"同一条 UPDATE 里判次数与有效期"、
"FOR UPDATE SKIP LOCKED 只有一个 worker 领到"、"CHECK 兜住自审"，
换到 SQLite 就等于把被测性质删掉了。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import create_app
from app.storage import LocalPrivateStorage
from tests import support


@pytest.fixture(scope="session")
def database_url() -> str:
    url = support.database_url_from_env()
    if not url:
        pytest.skip("未设置 AUDIT_TEST_DATABASE_URL / AUDIT_DATABASE_URL，跳过真实库用例")
    support.ensure_database(url)
    support.reset_schema(url)
    support.migrate_to_head(url)
    db.configure(url)
    return url


@pytest.fixture(scope="session")
def schema_ready(database_url: str) -> str:
    return database_url


@pytest.fixture
def fresh_db(schema_ready: str) -> str:
    support.truncate_all(schema_ready)
    return schema_ready


@pytest.fixture
def settings(database_url: str, tmp_path):
    return support.make_settings(database_url, storage_root=tmp_path / "private-exports")


@pytest.fixture
def clock():
    return support.make_clock()


@pytest.fixture
def storage(settings) -> LocalPrivateStorage:
    return LocalPrivateStorage(settings.storage_root)


@pytest.fixture
def app(settings, clock, storage):
    return create_app(settings, clock=clock, storage=storage)


@pytest.fixture
def client(app, fresh_db):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def session(fresh_db):
    s = db.session_factory()()
    try:
        yield s
    finally:
        if s.in_transaction():
            s.rollback()
        s.close()


@pytest.fixture
def auditor():
    return support.principal("张三")


@pytest.fixture
def approver():
    return support.principal("李四")
