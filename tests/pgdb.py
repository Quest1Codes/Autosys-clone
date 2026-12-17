"""
Fresh PostgreSQL databases for tests.

One template database holds the full schema, built once per process; every
``new_db_url()`` call clones it (CREATE DATABASE ... TEMPLATE), so a test starts
with empty, fully migrated tables and nothing leaks between tests. The
``_drop_test_databases`` fixture in conftest.py drops each clone when the test
ends. The role in AUTOSYS_TEST_PG_URL needs CREATEDB.

A missing AUTOSYS_TEST_PG_URL raises, so the test fails: a skip would let a CI
run go green without testing anything.
"""
from __future__ import annotations

import atexit
import os
import uuid

_TEMPLATE = "autosys_test_template"
_template_ready = False
_created: list[str] = []
_session_created: list[str] = []


_conn = None


def _admin():
    """(autocommit connection, parsed URL), the connection kept for the whole run."""
    import psycopg2
    from sqlalchemy.engine import make_url
    global _conn
    url = os.environ.get("AUTOSYS_TEST_PG_URL")
    if not url:
        raise RuntimeError(
            "AUTOSYS_TEST_PG_URL is not set. Start PostgreSQL and export e.g. "
            "AUTOSYS_TEST_PG_URL=postgresql://postgres:test@localhost:55432/postgres "
            "(the role needs CREATEDB). See CONTRIBUTING.md.")
    u = make_url(url)
    if _conn is None or _conn.closed:
        _conn = psycopg2.connect(host=u.host, port=u.port, user=u.username,
                                 password=u.password, dbname=u.database)
        _conn.autocommit = True
    return _conn, u


def _render(u, database: str) -> str:
    return u.set(database=database).render_as_string(hide_password=False)


def _ensure_template() -> None:
    global _template_ready
    if _template_ready:
        return
    from autosys.db import connection
    from autosys.db.migrations import create_all_sync
    conn, u = _admin()
    cur = conn.cursor()
    cur.execute(f'DROP DATABASE IF EXISTS "{_TEMPLATE}" WITH (FORCE)')
    cur.execute(f'CREATE DATABASE "{_TEMPLATE}"')
    old = os.environ.get("AUTOSYS_DB_URL")
    os.environ["AUTOSYS_DB_URL"] = _render(u, _TEMPLATE)
    connection.reset_engines()
    try:
        create_all_sync()
        connection.get_sync_engine().dispose()
    finally:
        connection.reset_engines()
        if old is None:
            os.environ.pop("AUTOSYS_DB_URL", None)
        else:
            os.environ["AUTOSYS_DB_URL"] = old
    _template_ready = True
    atexit.register(_drop_all)


def _drop_all() -> None:
    """At interpreter exit: drop session-scoped databases and the template."""
    try:
        conn, _ = _admin()
        cur = conn.cursor()
        for pool in (_created, _session_created):
            while pool:
                cur.execute(f'DROP DATABASE IF EXISTS "{pool.pop()}" WITH (FORCE)')
        cur.execute(f'DROP DATABASE IF EXISTS "{_TEMPLATE}" WITH (FORCE)')
        conn.close()
    except Exception:  # noqa: BLE001 -- best-effort cleanup at interpreter exit
        return


def new_db_url(*, session_scoped: bool = False) -> str:
    """URL of a new empty, fully migrated database, dropped after the test.

    ``session_scoped=True`` is for a session- or module-scoped fixture: the
    database is kept until the process exits instead of after one test.
    """
    _ensure_template()
    conn, u = _admin()
    name = f"autosys_t_{uuid.uuid4().hex[:12]}"
    # FILE_COPY clones and drops faster than the default WAL_LOG for a small
    # template (about 54 ms against 135 ms per test here); needs PostgreSQL 15+.
    conn.cursor().execute(
        f'CREATE DATABASE "{name}" TEMPLATE "{_TEMPLATE}" STRATEGY FILE_COPY')
    (_session_created if session_scoped else _created).append(name)
    return _render(u, name)


def drop_created() -> None:
    """Drop every database new_db_url() made since the last call."""
    if not _created:
        return
    cur = _admin()[0].cursor()
    while _created:
        cur.execute(f'DROP DATABASE IF EXISTS "{_created.pop()}" WITH (FORCE)')
