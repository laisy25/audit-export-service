"""数据库会话与引擎。

测试与演示都跑真实 PostgreSQL 16：这里用到的 `FOR UPDATE SKIP LOCKED`、
部分唯一索引、CHECK、行级原子自增、临时 advisory lock 都是 PG 语义，
换成 SQLite 就等于把要验证的并发性质删掉了。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None


def configure(database_url: str, *, echo: bool = False) -> Engine:
    """按 URL 建引擎。pool_pre_ping 应对客户侧 NAT/防火墙把空闲连接掐掉的情况。"""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = create_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        future=True,
    )
    _factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def engine() -> Engine:
    if _engine is None:
        raise RuntimeError("db.configure() 尚未调用")
    return _engine


def session_factory() -> sessionmaker[Session]:
    if _factory is None:
        raise RuntimeError("db.configure() 尚未调用")
    return _factory


@contextmanager
def session_scope() -> Iterator[Session]:
    """一次请求 / 一个任务一个事务，出错整体回滚。"""
    session = session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def advisory_xact_lock(session: Session, key: str) -> None:
    """事务级 advisory lock：同一 org 的审计链追加必须串行，否则 prev_hash 会分叉。"""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
