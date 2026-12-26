"""Database plumbing: UTC timestamps that survive any backend, JSON columns, advisory locks.

The api only ever runs on Postgres 16 (`config.database_url` builds no other URL). Unit tests build their own engine
under `tests/`; nothing here knows about it. `UTCDateTime` makes every time column aware UTC on the way out whatever the
backend stores (a backend that drops the zone is read back as UTC), so instants are compared as instants, never as text.
"""

from __future__ import annotations

import datetime as dt
import zlib
from typing import Any, Final

from sqlalchemy import JSON, BigInteger, DateTime, Dialect, Integer, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

JsonDoc: Final = JSON().with_variant(JSONB(), "postgresql")
BigInt: Final = BigInteger().with_variant(Integer(), "sqlite")


class UTCDateTime(TypeDecorator[dt.datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: dt.datetime | None, dialect: Dialect) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("a naive datetime must never be stored")
        v = value.astimezone(dt.UTC)
        return v.replace(tzinfo=None) if dialect.name == "sqlite" else v

    def process_result_value(self, value: dt.datetime | None, dialect: Dialect) -> dt.datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


class Base(DeclarativeBase):
    pass


def make_engine(url: URL | str) -> Engine:
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, future=True)


def make_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False, future=True)


def lock(session: Session, name: str) -> None:
    """A transaction-scoped lock named `name` on Postgres, so two writers of one chain or one slot take turns. Other
    backends serialise writers themselves and need nothing."""
    if _advisory(session):
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _key(name)})


def try_lock(session: Session, name: str) -> bool:
    """`lock`, without waiting: False when another transaction holds it."""
    if not _advisory(session):
        return True
    return bool(session.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _key(name)}).scalar_one())


def _advisory(session: Session) -> bool:
    bind: Any = session.get_bind()
    return bool(bind.dialect.name == "postgresql")


def _key(name: str) -> int:
    return zlib.crc32(name.encode("utf-8")) - 2**31  # a stable signed 32-bit key
