"""
Real imported run history and simulated runs must not mix (QA item 14).

Once an estate has imported run history, a dry-run server refuses to start
jobs (API) and the event processor stops recording simulated run rows
(backstop for time triggers, box cascades and CLI-queued events).
"""
from __future__ import annotations

from tests.pgdb import new_db_url
import pytest
from fastapi.testclient import TestClient

CSV = b"job_name,status,start_time,end_time\na,SU,2026-01-01T09:00:00Z,2026-01-01T09:05:00Z\n"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSYS_DB_URL", new_db_url())
    monkeypatch.setenv("AUTOSYS_AUTH_ENABLED", "false")
    from autosys.db import connection
    from autosys.db.migrations import create_all_sync
    connection.reset_engines()
    create_all_sync()
    from autosys.db.connection import sync_session
    from autosys.db.schema import JobRow
    with sync_session() as s:
        s.add(JobRow(job_name="a", job_type="CMD", command="echo a", machine="localhost", status=8))
        s.commit()
    yield
    connection.reset_engines()


def _client(dry_run: bool = True) -> TestClient:
    from autosys.app_server.main import create_app
    return TestClient(create_app(start_eps=False, dry_run=dry_run))


def _import_history(client: TestClient) -> None:
    r = client.post("/api/v1/history/import", files={"file": ("r.csv", CSV, "text/csv")})
    assert r.status_code == 200 and r.json()["status"] == "OK", r.text


def _send(client: TestClient, event: str):
    return client.post("/api/v1/jobs/a/sendevent", json={"event_type": event})


@pytest.mark.parametrize("event", ["STARTJOB", "FORCE_STARTJOB"])
def test_starting_a_job_is_allowed_before_any_history_is_imported(db, event):
    with _client() as c:
        assert _send(c, event).status_code == 202


@pytest.mark.parametrize("event", ["STARTJOB", "FORCE_STARTJOB"])
def test_starting_a_job_is_refused_once_real_history_is_imported(db, event):
    with _client() as c:
        _import_history(c)
        r = _send(c, event)
    assert r.status_code == 409
    assert "Real run history has been imported" in r.json()["detail"]


@pytest.mark.parametrize("event", ["KILLJOB", "JOB_ON_HOLD", "JOB_OFF_HOLD", "JOB_ON_ICE", "JOB_OFF_ICE"])
def test_events_that_do_not_start_a_run_are_still_allowed(db, event):
    with _client() as c:
        _import_history(c)
        assert _send(c, event).status_code == 202


def test_real_execution_mode_is_not_blocked(db):
    with _client(dry_run=False) as c:
        _import_history(c)
        assert _send(c, "STARTJOB").status_code == 202


def _run_sources():
    from autosys.db.connection import sync_session
    from autosys.db.schema import JobRunRow
    from sqlalchemy import select
    with sync_session() as s:
        return sorted(s.execute(select(JobRunRow.source)).scalars().all())


def _record_simulated_run():
    from autosys.db.connection import sync_session
    from autosys.db.schema import JobRow
    from autosys.scheduler.event_processor import EventProcessor
    from autosys.scheduler.failure_injector import FailureInjector
    from autosys.timeutil import utcnow
    eps = EventProcessor(failure_injector=FailureInjector(seed=1))
    with sync_session() as s:
        eps._record_run(s, s.get(JobRow, "a"), utcnow(), failed=False)
        s.commit()


def test_event_processor_records_a_simulated_run_when_nothing_is_imported(db):
    _record_simulated_run()
    assert _run_sources() == ["simulated"]


def test_event_processor_records_no_simulated_run_once_history_is_imported(db):
    with _client() as c:
        _import_history(c)
    before = _run_sources()
    assert before == ["imported"]
    _record_simulated_run()
    assert _run_sources() == before
