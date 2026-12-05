"""迁移可回滚：独立库上 upgrade → downgrade → upgrade。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from tests import support

TABLES = {
    "audit_export_request",
    "audit_export_job",
    "audit_export_link",
    "audit_log",
}


@pytest.fixture(scope="module")
def migration_url(database_url: str) -> str:
    base = make_url(database_url)
    scratch = base.set(database=f"{base.database}_migration")
    support.ensure_database(str(scratch.render_as_string(hide_password=False)))
    url = str(scratch.render_as_string(hide_password=False))
    support.reset_schema(url)
    return url


def table_names(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_creates_all_tables(migration_url):
    result = support.run_alembic(migration_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert TABLES <= table_names(migration_url)


def test_trigger_exists_after_upgrade(migration_url):
    assert support.run_alembic(migration_url, "upgrade", "head").returncode == 0
    engine = create_engine(migration_url)
    try:
        with engine.connect() as conn:
            triggers = conn.execute(
                text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
            ).scalars().all()
    finally:
        engine.dispose()
    assert "audit_log_no_update" in triggers
    assert "audit_log_no_delete" in triggers


def test_downgrade_removes_tables(migration_url):
    support.run_alembic(migration_url, "upgrade", "head")
    result = support.run_alembic(migration_url, "downgrade", "base")
    assert result.returncode == 0, result.stderr
    assert not (TABLES & table_names(migration_url))


def test_upgrade_downgrade_upgrade_roundtrip(migration_url):
    assert support.run_alembic(migration_url, "upgrade", "head").returncode == 0
    assert support.run_alembic(migration_url, "downgrade", "base").returncode == 0
    result = support.run_alembic(migration_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert TABLES <= table_names(migration_url)

    engine = create_engine(migration_url)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()
    assert version == "2684_0001"
