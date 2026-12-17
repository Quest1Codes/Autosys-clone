"""
Alarm provenance: every alarm carries where it came from, and only real
alarms count as evidence in the operational-risk score and the coverage block.

Mirrors the guarantee JobRunRow.source gives run rows. Runs on the PostgreSQL
fixture.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from autosys.db.schema import AlarmRow, JobRow, JobRunRow
from autosys.models.enums import JobStatus
from autosys.notifications.alarm_manager import AlarmManager

T0 = datetime(2026, 1, 1, 9, 0, 0)


@pytest.fixture()
def db(pg_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        yield s


@pytest.fixture()
def client(pg_db):
    from autosys.app_server.main import create_app
    with TestClient(create_app(start_eps=False)) as c:
        yield c


def _job(s, name, **kw):
    s.add(JobRow(job_name=name, job_type="CMD", **kw))
    s.commit()


def _clean_runs(s, name, n=30, source="imported"):
    for d in range(n):
        st = T0 + timedelta(days=d)
        s.add(JobRunRow(run_id=str(uuid.uuid4()), job_name=name, status=JobStatus.SUCCESS.value,
                        start_time=st, end_time=st + timedelta(seconds=60), duration_secs=60,
                        run_date=st.strftime("%Y-%m-%d"), source=source, retry_count=0))
    s.commit()


def _alarm(s, job, source, active=True, kind="ALARM_IF_FAIL"):
    s.add(AlarmRow(alarm_id=str(uuid.uuid4()), job_name=job, alarm_type=kind, message="m",
                   raised_at=T0, cleared_at=None if active else T0 + timedelta(minutes=1),
                   source=source))
    s.commit()


def _report(client):
    r = client.get("/api/v1/assessment/report?simulate=false")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_dry_run_failure_does_not_become_evidence_against_an_imported_job(db, client):
    """Finding 2. On main: risk goes NONE -> MEDIUM ("1 active alarm"), risk_source
    observed, because the simulator's alarm is read as the client's."""
    from autosys.scheduler.event_processor import EventProcessor
    _job(db, "j", alarm_if_fail=True)
    _clean_runs(db, "j")
    assert {j["job_name"]: j for j in _report(client)["jobs"]}["j"]["risk"] == "NONE"

    db.query(JobRow).filter_by(job_name="j").update({"status": JobStatus.FAILURE.value})
    db.commit()
    eps = EventProcessor(alarm_manager=AlarmManager(source="simulated"))
    eps.process_one_tick(db)
    db.commit()

    alarm = db.query(AlarmRow).one()
    assert alarm.source == "simulated" and alarm.cleared_at is None
    rep = _report(client)
    job = {j["job_name"]: j for j in rep["jobs"]}["j"]
    assert job["risk"] == "NONE" and "active alarm" not in job["risk_drivers"]
    assert rep["coverage"]["alarms_observed"] is False


def test_alarm_manager_defaults_to_unknown_and_tags_what_it_is_given(db):
    from autosys.scheduler.event_processor import EventProcessor  # noqa: F401
    _job(db, "a", alarm_if_fail=True, status=JobStatus.FAILURE.value)
    assert AlarmManager().evaluate(db)[0].source == "unknown"
    db.rollback()
    db.query(AlarmRow).delete()
    assert AlarmManager(source="simulated").evaluate(db)[0].source == "simulated"


def test_the_dry_run_scheduler_and_the_scratch_simulation_tag_simulated(pg_db, monkeypatch):
    from autosys.app_server import main as app_main
    from autosys.scheduler import simulation_runner
    import inspect
    # the two construction sites, read from their source so a new one cannot slip in untagged
    for mod in (app_main, simulation_runner):
        src = inspect.getsource(mod)
        assert "AlarmManager()" not in src
        assert 'AlarmManager(source="simulated")' in src


def test_admin_route_tags_manual_and_it_is_never_evidence(client, db):
    _job(db, "j")
    _clean_runs(db, "j")
    r = client.post("/api/v1/alarms", params={"job_name": "j", "alarm_type": "ALARM_IF_FAIL", "message": "t"})
    assert r.status_code == 201 and r.json()["source"] == "manual"
    for _ in range(2):
        client.post("/api/v1/alarms", params={"job_name": "j", "alarm_type": "ALARM_IF_FAIL", "message": "t"})
    job = {j["job_name"]: j for j in _report(client)["jobs"]}["j"]
    assert job["risk"] == "NONE"


def test_monitor_and_agent_alarms_are_tagged_live():
    import inspect
    from autosys.engine import agent_monitor, monitor_evaluator
    for mod in (agent_monitor, monitor_evaluator):
        assert 'source="live"' in inspect.getsource(mod)


def test_fetch_run_stats_filters_alarms_by_source(db):
    from autosys.analysis.operational_risk import fetch_run_stats
    _job(db, "j")
    _clean_runs(db, "j", source="imported")
    for src in ("live", "simulated", "manual", "unknown"):
        _alarm(db, "j", src)
    assert fetch_run_stats(db, ["j"], sources=("imported",))["j"].active_alarms == 0
    _alarm(db, "j", "imported")
    assert fetch_run_stats(db, ["j"], sources=("imported",))["j"].active_alarms == 1
    # the scratch simulation reads everything it wrote itself
    assert fetch_run_stats(db, ["j"], sources=None)["j"].active_alarms == 5


def test_an_alarm_never_creates_stats_for_a_job_with_no_runs_of_that_source(db):
    from autosys.analysis.operational_risk import fetch_run_stats
    _job(db, "j")
    _alarm(db, "j", "imported")
    assert fetch_run_stats(db, ["j"], sources=("imported",)) == {}


def test_coverage_counts_only_real_alarms(db, client):
    _job(db, "j")
    _clean_runs(db, "j")
    _alarm(db, "j", "simulated")
    assert _report(client)["coverage"]["alarms_observed"] is False
    _alarm(db, "j", "imported", active=False)
    assert _report(client)["coverage"]["alarms_observed"] is True


def test_a_database_created_before_this_change_gets_the_new_columns(pg_db):
    from autosys.db import connection
    from autosys.db.migrations import create_all_sync
    eng = connection.get_sync_engine()
    with connection.sync_session() as s:
        s.add(JobRow(job_name="j", job_type="CMD"))
        s.commit()
    with eng.begin() as c:
        c.execute(text("DROP TABLE alarms CASCADE"))
        c.execute(text("DROP TABLE ujo_run_import CASCADE"))
        c.execute(text("""CREATE TABLE ujo_run_import (
            import_id SERIAL PRIMARY KEY, path VARCHAR(1024) NOT NULL, sha256 VARCHAR(64),
            size_bytes INTEGER, encoding VARCHAR(32), declared_timezone VARCHAR(64),
            key_kind VARCHAR(1), window_start TIMESTAMP, window_end TIMESTAMP,
            n_rows_read INTEGER NOT NULL DEFAULT 0, n_rows_loaded INTEGER NOT NULL DEFAULT 0,
            n_rows_skipped INTEGER NOT NULL DEFAULT 0, n_rows_duplicate INTEGER NOT NULL DEFAULT 0,
            n_rows_unknown_job INTEGER NOT NULL DEFAULT 0, n_jobs INTEGER NOT NULL DEFAULT 0,
            status VARCHAR(24), issues_json TEXT, imported_at TIMESTAMP NOT NULL DEFAULT now())"""))
        c.execute(text("""CREATE TABLE alarms (
            alarm_id VARCHAR(36) PRIMARY KEY, job_name VARCHAR(255) NOT NULL REFERENCES ujo_job(job_name),
            run_id VARCHAR(36), alarm_type VARCHAR(32) NOT NULL, message TEXT NOT NULL,
            job_status_at_raise VARCHAR(32), raised_at TIMESTAMP NOT NULL, cleared_at TIMESTAMP,
            cleared_by VARCHAR(128), notified BOOLEAN NOT NULL DEFAULT false)"""))
        c.execute(text("INSERT INTO alarms (alarm_id, job_name, alarm_type, message, raised_at) "
                       "VALUES ('old','j','ALARM_IF_FAIL','m', now())"))
        c.execute(text("INSERT INTO ujo_run_import (path) VALUES ('old.csv')"))
    create_all_sync()
    with eng.connect() as c:
        assert c.execute(text("SELECT source, import_id FROM alarms")).one() == ("unknown", None)
        assert c.execute(text("SELECT kind FROM ujo_run_import")).scalar() == "runs"


def test_old_alarm_rows_are_never_evidence(db):
    from autosys.analysis.operational_risk import fetch_run_stats
    _job(db, "j")
    _clean_runs(db, "j")
    _alarm(db, "j", "unknown")
    assert fetch_run_stats(db, ["j"], sources=("imported", "live"))["j"].active_alarms == 0


def test_one_name_per_alarm_across_simulator_and_import():
    from autosys.alarm_types import canonical_alarm_type
    for sim, autosys_name in (("ALARM_IF_FAIL", "JOBFAILURE"), ("MAX_RUN_ALARM", "MAXRUNALARM"),
                              ("MIN_RUN_ALARM", "MINRUNALARM")):
        assert canonical_alarm_type(sim) == canonical_alarm_type(autosys_name) == sim


def test_alarm_response_carries_source(client, db):
    _job(db, "j")
    _alarm(db, "j", "simulated")
    assert client.get("/api/v1/alarms").json()[0]["source"] == "simulated"
