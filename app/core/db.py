"""Database engine, session factory and declarative base.

SQLite locally and in tests, PostgreSQL in production; the same code for both.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import DateTime, Engine, MetaData, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.core.config import get_settings
from app.core.timeutil import utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class UTCDateTime(TypeDecorator):
    """Stores UTC, always returns timezone-aware UTC datetimes (SQLite drops tzinfo)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Every table has id, created_at, updated_at (plan 5.3)."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False)


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def _make_engine(url: str) -> Engine:
    kwargs: dict = {"future": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        # pysqlite's default transaction handling breaks SAVEPOINT (a released savepoint
        # is effectively committed). Take over: the driver never begins on its own and
        # SQLAlchemy emits BEGIN itself. This makes begin_nested() and rollback reliable.
        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_conn, _record):
            dbapi_conn.isolation_level = None
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn):
            # Default: deferred (readers never block). A transaction that reads and then
            # writes under concurrency asks for the write lock up front: begin_immediate().
            options = conn.get_execution_options()
            if options.get("isolation_level") == "AUTOCOMMIT":
                return
            immediate = options.get("sqlite_immediate", False)
            conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")
    return engine


def get_engine() -> Engine:
    global _engine, _SessionLocal
    if _engine is None:
        settings = get_settings()
        settings.var_path.mkdir(parents=True, exist_ok=True)
        _engine = _make_engine(settings.database_url)
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def reset_engine() -> None:
    """Drop the cached engine (tests switch DATABASE_URL)."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def new_session() -> Session:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal()


def begin_immediate(session: Session) -> None:
    """Serialise a read-then-write transaction (next receipt number, claiming a job).

    Call it FIRST in the transaction, before any query. On SQLite the transaction takes
    the write lock at BEGIN, so concurrent writers wait (up to 30 s) instead of failing
    with "database is locked" when they try to upgrade a stale read snapshot. On
    PostgreSQL it does nothing: use SELECT ... FOR UPDATE or a unique constraint there.
    Works with both, and is the pattern to use: unique constraint + begin_immediate.
    """
    if session.get_bind().dialect.name == "sqlite":
        session.connection(execution_options={"sqlite_immediate": True})


@contextmanager
def session_scope(immediate: bool = False) -> Iterator[Session]:
    """Transactional scope for scripts and jobs: commit on success, rollback on error.
    immediate=True: see begin_immediate()."""
    session = new_session()
    try:
        if immediate:
            begin_immediate(session)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency. The endpoint commits explicitly; anything else is rolled back."""
    session = new_session()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def create_all() -> None:
    """Create tables straight from the models (tests and quick scripts).
    Deployments use Alembic: `alembic upgrade head`."""
    from app.core import models  # noqa: F401  (register tables)

    Base.metadata.create_all(get_engine())


def drop_all() -> None:
    """Drop every table (tests, `seed_demo.py --reset`). Never used by the application."""
    from app.core import models  # noqa: F401

    engine = get_engine()
    if engine.dialect.name != "sqlite":
        Base.metadata.drop_all(engine)
        return
    # payments <-> receipts reference each other, so SQLite needs FK checks off while dropping.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            Base.metadata.drop_all(conn)
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
