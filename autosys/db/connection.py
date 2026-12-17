"""
Database connection and session management (PostgreSQL only).

Provides two surfaces:
  - Async (asyncpg)  — used by the Scheduler ACE daemon and FastAPI endpoints
  - Sync  (psycopg2) — used by CLI commands and tests

Both share the same SQLAlchemy metadata / schema so migrations only need
to run once.

Usage (async)
-------------
    from autosys.db.connection import async_session

    async with async_session() as session:
        result = await session.execute(select(JobRow))
        jobs = result.scalars().all()

Usage (sync / CLI)
------------------
    from autosys.db.connection import sync_session

    with sync_session() as session:
        job = session.get(JobRow, "my_job")

There is no default database: AUTOSYS_DB_URL must be set, to a
``postgresql://user:password@host:5432/dbname`` URL. A silent default is how a
developer ends up writing to the wrong database.

Engine caching
--------------
Engines are cached *by URL* (not as module-level singletons) so that:
  1. Different tests can use different databases without interference.
  2. The AUTOSYS_DB_URL environment variable is read at *session open time*,
     not at module import time — allowing monkeypatch.setenv() to work.

Call reset_engines() in test teardown to discard all cached engines and
close their connection pools.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncGenerator, Generator

from loguru import logger
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from autosys.db.schema import Base


# ---------------------------------------------------------------------------
# Dialect helpers
# ---------------------------------------------------------------------------

class DatabaseNotConfigured(RuntimeError):
    """AUTOSYS_DB_URL is missing or is not a PostgreSQL URL."""


_EXAMPLE_URL = "postgresql://autosys:password@localhost:5432/autosys"


def _pool_kwargs() -> dict:
    """
    Return connection pool kwargs.

    Reads ``AUTOSYS_DB_POOL_SIZE`` (default 5) and
    ``AUTOSYS_DB_MAX_OVERFLOW`` (default 10) from the environment.
    """
    return {
        "pool_size": int(os.environ.get("AUTOSYS_DB_POOL_SIZE", "5")),
        "max_overflow": int(os.environ.get("AUTOSYS_DB_MAX_OVERFLOW", "10")),
        "pool_pre_ping": True,
        "pool_recycle": int(os.environ.get("AUTOSYS_DB_POOL_RECYCLE", "1800")),
    }


# ---------------------------------------------------------------------------
# Resolve DB URL
# ---------------------------------------------------------------------------

def _get_db_url(async_: bool = True) -> str:
    """
    Return the SQLAlchemy database URL, reading AUTOSYS_DB_URL at call time.

    Raises DatabaseNotConfigured, naming the variable and showing an example,
    when it is unset or is not a PostgreSQL URL.
    """
    raw = os.environ.get("AUTOSYS_DB_URL", "").strip()
    if not raw:
        raise DatabaseNotConfigured(
            "AUTOSYS_DB_URL is not set. Set it to a PostgreSQL URL, for example "
            f"AUTOSYS_DB_URL={_EXAMPLE_URL} (or pass --db)."
        )
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    if not raw.startswith("postgresql"):
        raise DatabaseNotConfigured(
            f"AUTOSYS_DB_URL must be a PostgreSQL URL such as {_EXAMPLE_URL}; "
            f"got {raw.split(':', 1)[0]!r}."
        )
    if async_:
        if raw.startswith("postgresql://"):
            return raw.replace("postgresql://", "postgresql+asyncpg://", 1)
        return raw
    if raw.startswith("postgresql://"):
        # SQLAlchemy >= 2.1 changed the *default* DBAPI for a bare
        # "postgresql://" URL from psycopg2 to psycopg (v3) -- pin it
        # explicitly so this doesn't silently start failing ("No module
        # named 'psycopg'") the moment SQLAlchemy resolves to 2.1+, since
        # pyproject.toml only pins psycopg2-binary, not psycopg[binary].
        return raw.replace("postgresql://", "postgresql+psycopg2://", 1)
    return raw


def require_database_url() -> str:
    """Fail now, with the actionable message, if AUTOSYS_DB_URL is unusable.

    Called when a server starts, so a missing or wrong URL stops it there
    instead of surfacing as a failure on the first request.
    """
    return _get_db_url(async_=False)


# ---------------------------------------------------------------------------
# Engine cache — keyed by URL string so each test DB gets its own engine
# ---------------------------------------------------------------------------

_sync_engines:  dict[str, object] = {}   # url → Engine
_async_engines: dict[str, object] = {}   # url → AsyncEngine
_sync_session_factories:  dict[str, object] = {}
_async_session_factories: dict[str, object] = {}


def reset_engines() -> None:
    """
    Dispose all cached engines and clear the cache.

    Call this in test teardown (or the test fixture's autouse cleanup) so
    that each test starts with a fresh connection pool pointing at the
    correct database.
    """
    for eng in list(_sync_engines.values()):
        try:
            eng.dispose()
        except Exception:
            logger.opt(exception=True).debug("engine dispose failed")
    _sync_engines.clear()
    _sync_session_factories.clear()

    # Async engines are disposed later (they need an event loop).
    # For tests that only use sync sessions this is sufficient.
    _async_engines.clear()
    _async_session_factories.clear()


# ---------------------------------------------------------------------------
# Sync engine + session factory  (CLI and tests)
# ---------------------------------------------------------------------------

def get_sync_engine():
    """
    Return a sync Engine for the current AUTOSYS_DB_URL, creating it once
    per URL and caching it for reuse within the same process lifetime.
    """
    url = _get_db_url(async_=False)
    if url not in _sync_engines:
        engine = create_engine(
            url,
            echo=os.environ.get("AUTOSYS_SQL_ECHO", "false").lower() == "true",
            **_pool_kwargs(),
        )
        _sync_engines[url] = engine
        _sync_session_factories[url] = sessionmaker(
            bind=engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
    return _sync_engines[url]


@contextmanager
def sync_session() -> Generator[Session, None, None]:
    """
    Sync context manager that yields a SQLAlchemy Session.

    The engine is resolved from AUTOSYS_DB_URL at the moment this context
    manager is entered (not at module import time), so tests can safely
    change the env var between invocations.
    """
    url = _get_db_url(async_=False)
    get_sync_engine()   # ensure engine + factory are cached for this URL
    factory = _sync_session_factories[url]
    session: Session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Async engine + session factory
# ---------------------------------------------------------------------------

def get_async_engine():
    """
    Return an AsyncEngine for the current AUTOSYS_DB_URL, creating once
    per URL and caching it for the process lifetime.
    """
    url = _get_db_url(async_=True)
    if url not in _async_engines:
        engine = create_async_engine(
            url,
            echo=os.environ.get("AUTOSYS_SQL_ECHO", "false").lower() == "true",
            **_pool_kwargs(),
        )
        _async_engines[url] = engine
        _async_session_factories[url] = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
            autocommit=False,
        )
    return _async_engines[url]


@asynccontextmanager
async def async_session() -> AsyncGenerator[AsyncSession, None]:
    """Async context manager that yields a SQLAlchemy AsyncSession."""
    url = _get_db_url(async_=True)
    get_async_engine()   # ensure cached
    factory = _async_session_factories[url]
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
