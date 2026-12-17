"""
PostgreSQL connection and schema tests.

Covers how AUTOSYS_DB_URL is resolved (there is no default database), the
connection pool settings, the async/sync driver URLs, rename() without FK
toggling, and that the schema is created from the SQLAlchemy metadata only.
Runs on the PostgreSQL test fixture (tests/pgdb.py).
"""
from __future__ import annotations

import pytest

from autosys.db.connection import (
    DatabaseNotConfigured,
    _get_db_url,
    _pool_kwargs,
    reset_engines,
    sync_session,
)
from autosys.db.repository import JobRepository
from autosys.db.schema import JobRow


@pytest.fixture()
def db(pg_db):
    return pg_db


# ===========================================================================
# 1. No default database
# ===========================================================================

class TestUrlResolution:

    def test_unset_url_fails_naming_the_variable_and_giving_an_example(self, monkeypatch):
        monkeypatch.delenv("AUTOSYS_DB_URL", raising=False)
        with pytest.raises(DatabaseNotConfigured) as exc:
            _get_db_url()
        assert "AUTOSYS_DB_URL" in str(exc.value)
        assert "postgresql://" in str(exc.value)

    def test_blank_url_fails_the_same_way(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "   ")
        with pytest.raises(DatabaseNotConfigured):
            _get_db_url(async_=False)

    def test_a_non_postgresql_url_is_refused(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "mysql://u:p@localhost/db")
        with pytest.raises(DatabaseNotConfigured) as exc:
            _get_db_url()
        assert "PostgreSQL" in str(exc.value)

    def test_no_session_opens_without_a_url(self, monkeypatch):
        monkeypatch.delenv("AUTOSYS_DB_URL", raising=False)
        reset_engines()
        with pytest.raises(DatabaseNotConfigured):
            with sync_session():
                pass

    def test_postgres_scheme_alias_is_accepted(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "postgres://user:pass@localhost/autosys")
        assert _get_db_url(async_=False).startswith("postgresql+psycopg2://")


# ===========================================================================
# 2. Connection pooling
# ===========================================================================

class TestConnectionPooling:

    def test_pool_kwargs_defaults(self, monkeypatch):
        for k in ("AUTOSYS_DB_POOL_SIZE", "AUTOSYS_DB_MAX_OVERFLOW", "AUTOSYS_DB_POOL_RECYCLE"):
            monkeypatch.delenv(k, raising=False)
        assert _pool_kwargs() == {
            "pool_size": 5, "max_overflow": 10, "pool_pre_ping": True, "pool_recycle": 1800,
        }

    def test_pool_kwargs_custom_values(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_POOL_SIZE", "20")
        monkeypatch.setenv("AUTOSYS_DB_MAX_OVERFLOW", "50")
        monkeypatch.setenv("AUTOSYS_DB_POOL_RECYCLE", "3600")
        kwargs = _pool_kwargs()
        assert (kwargs["pool_size"], kwargs["max_overflow"], kwargs["pool_recycle"]) == (20, 50, 3600)


# ===========================================================================
# 3. Driver URLs
# ===========================================================================

class TestUrlConversion:

    def test_postgresql_async_url_uses_asyncpg(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "postgresql://user:pass@localhost/autosys")
        assert _get_db_url(async_=True) == "postgresql+asyncpg://user:pass@localhost/autosys"

    def test_postgresql_async_url_already_has_asyncpg(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "postgresql+asyncpg://user:pass@localhost/autosys")
        assert _get_db_url(async_=True) == "postgresql+asyncpg://user:pass@localhost/autosys"

    def test_sync_url_pins_psycopg2(self, monkeypatch):
        # SQLAlchemy >= 2.1 would otherwise default a bare postgresql:// to
        # psycopg (v3), which this project does not install.
        monkeypatch.setenv("AUTOSYS_DB_URL", "postgresql://user:pass@localhost/autosys")
        assert _get_db_url(async_=False) == "postgresql+psycopg2://user:pass@localhost/autosys"

    def test_sync_url_already_pinned_unchanged(self, monkeypatch):
        monkeypatch.setenv("AUTOSYS_DB_URL", "postgresql+psycopg2://user:pass@localhost/autosys")
        assert _get_db_url(async_=False) == "postgresql+psycopg2://user:pass@localhost/autosys"


# ===========================================================================
# 4. rename()
# ===========================================================================

class TestRename:

    def test_rename_moves_the_job(self, db):
        with sync_session() as session:
            session.add(JobRow(job_name="old_name", job_type="CMD", command="echo hi",
                               machine="localhost", status=0))
            session.commit()
        with sync_session() as session:
            assert JobRepository().rename(session, "old_name", "new_name") is True
            session.commit()
        with sync_session() as session:
            assert session.get(JobRow, "new_name") is not None
            assert session.get(JobRow, "old_name") is None

    def test_rename_needs_no_superuser(self):
        """rename must not toggle FK checks: that needs superuser, and the
        failed SET aborted the transaction (audit ING-03)."""
        import inspect

        import autosys.db.repository as repo_mod
        source = inspect.getsource(repo_mod.JobRepository.rename)
        assert 'execute(text("SET session_replication_role' not in source


# ===========================================================================
# 5. Schema creation
# ===========================================================================

class TestSchemaCreation:

    def test_create_all_uses_sqlalchemy_metadata(self):
        import inspect

        import autosys.db.migrations as mig
        source = inspect.getsource(mig.create_all_sync)
        assert "Base.metadata.create_all" in source
        assert "Base.metadata.drop_all" in source

    def test_all_expected_tables_are_created(self, db):
        from autosys.db.migrations import list_tables_sync
        tables = list_tables_sync()
        for t in ("ujo_job", "ujo_job_runs", "ujo_machine", "ujo_calendar",
                  "ujo_event", "ujo_proc_event", "alarms"):
            assert t in tables, f"Table {t} not found in {tables}"


# ===========================================================================
# 6. Servers stop at startup without a database
# ===========================================================================

class TestServersFailFast:

    def test_app_server_refuses_to_start_without_a_url(self, monkeypatch):
        from fastapi.testclient import TestClient

        from autosys.app_server.main import create_app
        monkeypatch.delenv("AUTOSYS_DB_URL", raising=False)
        monkeypatch.setenv("AUTOSYS_AUTH_ENABLED", "false")
        with pytest.raises(DatabaseNotConfigured, match="AUTOSYS_DB_URL"):
            with TestClient(create_app(start_eps=False)):
                pass

    def test_wcc_refuses_to_start_without_a_url(self, monkeypatch):
        from fastapi.testclient import TestClient

        from autosys.wcc.app import create_wcc_app
        monkeypatch.delenv("AUTOSYS_DB_URL", raising=False)
        with pytest.raises(DatabaseNotConfigured, match="AUTOSYS_DB_URL"):
            with TestClient(create_wcc_app()):
                pass
