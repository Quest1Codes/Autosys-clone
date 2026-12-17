"""
History-backed report insights: analysis/history_insights.py and how
/assessment/report and /assessment/migration-report expose them.

The rule under test is that absence of runs is judged against each job's own
schedule and the window actually imported -- retention differs per client.
"""
from __future__ import annotations

from tests.pgdb import new_db_url
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from autosys.analysis.history_insights import (
    own_schedule, compute_history_insights, effective_interval,
)
from autosys.db.schema import JobRow, JobRunRow
from autosys.models.enums import JobStatus

T0 = datetime(2026, 1, 1, 9, 0, 0)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSYS_DB_URL", new_db_url())
    monkeypatch.setenv("AUTOSYS_AUTH_ENABLED", "false")
    from autosys.db import connection
    from autosys.db.migrations import create_all_sync
    connection.reset_engines()
    create_all_sync(drop_first=False)
    from autosys.analysis import simulated_risk, manifest_build
    simulated_risk.reset_cache()
    manifest_build.reset_cache()
    yield
    connection.reset_engines()


@pytest.fixture()
def client():
    from autosys.app_server.main import create_app
    with TestClient(create_app(start_eps=False)) as c:
        yield c


def _job(s, name, **kw):
    kw.setdefault("job_type", "CMD")
    s.add(JobRow(job_name=name, **kw))


def _runs(s, name, days, *, status=JobStatus.SUCCESS.value, secs=60, source="imported", per_day=1):
    for d in days:
        for k in range(per_day):
            start = T0 + timedelta(days=d, minutes=k * 10)
            s.add(JobRunRow(
                run_id=str(uuid.uuid4()), job_name=name, status=status,
                start_time=start, end_time=start + timedelta(seconds=secs),
                duration_secs=secs, run_date=start.strftime("%Y-%m-%d"),
                source=source, retry_count=0,
            ))


def _insights(session, dry_run=True):
    from autosys.analysis.complexity import build_report
    from autosys.db.repository import jobs as job_repo
    rows = job_repo.list_all(session)
    return compute_history_insights(session, rows, build_report(rows), dry_run=dry_run)


# --- schedule interpretation ------------------------------------------------

def _row(**kw):
    kw.setdefault("job_name", "j")
    kw.setdefault("job_type", "CMD")
    return JobRow(**kw)


def test_schedule_daily_weekday_weekly_and_unschedulable():
    daily = own_schedule(_row(date_conditions=True, start_times="02:00"))
    assert daily.max_gap_days == 1 and daily.runs_per_day == 1
    # Mon-Fri: the weekend makes the longest gap 3 days
    wk = own_schedule(_row(date_conditions=True, start_times="02:00", days_of_week="mo,tu,we,th,fr"))
    assert wk.max_gap_days == 3 and wk.days_per_week == 5
    weekly = own_schedule(_row(date_conditions=True, start_times="02:00", days_of_week="su"))
    assert weekly.max_gap_days == 7
    assert own_schedule(_row(date_conditions=True, start_times="02:00", run_calendar="month_end")).max_gap_days is None
    assert own_schedule(_row(condition="s(a)")).max_gap_days is None
    assert own_schedule(_row(date_conditions=True, start_times="01:00,13:00")).runs_per_day == 2


def test_children_inherit_the_box_schedule_but_condition_jobs_without_one_cannot_be_judged():
    box = _row(job_name="b", job_type="BOX", date_conditions=True, start_times="01:00", days_of_week="su")
    kid = _row(job_name="k", box_name="b")
    orphan = _row(job_name="o", condition="s(a)")
    by = {"b": box, "k": kid, "o": orphan}
    assert effective_interval(kid, by, {})[0] == 7
    iv, why = effective_interval(orphan, by, {})
    assert iv is None and "condition" in why


# --- dormancy against the window -------------------------------------------

def test_daily_job_with_no_runs_is_dormant_when_the_window_is_long_enough(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "busy", date_conditions=True, start_times="02:00")
        _job(s, "ghost", date_conditions=True, start_times="03:00")
        _runs(s, "busy", range(30))
        s.commit()
        ins = _insights(s)
    assert ins.available and ins.window_days == 30
    assert ins.job_facts["busy"].dormancy_state == "active"
    assert ins.job_facts["ghost"].dormancy_state == "likely_dormant"
    assert ins.dormancy["likely_dormant_count"] == 1
    assert ins.dormancy["effort_if_confirmed_h"] > 0


def test_monthly_style_job_is_inconclusive_on_a_short_window_not_flagged(isolated_db):
    """Same estate, same missing runs: a 10-day export cannot judge a weekly job."""
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "busy", date_conditions=True, start_times="02:00")
        _job(s, "weekly", date_conditions=True, start_times="02:00", days_of_week="su")
        _runs(s, "busy", range(10))
        s.commit()
        short = _insights(s)
        s.query(JobRunRow).delete()
        _runs(s, "busy", range(60))
        s.commit()
        long = _insights(s)
    assert short.job_facts["weekly"].dormancy_state == "inconclusive"
    assert long.job_facts["weekly"].dormancy_state == "likely_dormant"
    assert short.dormancy["effort_if_confirmed_h"] == 0


def test_export_covering_a_sliver_of_the_estate_flags_nothing(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "seen", date_conditions=True, start_times="02:00")
        for i in range(20):
            _job(s, f"unseen{i}", date_conditions=True, start_times="02:00")
        _runs(s, "seen", range(30))
        s.commit()
        ins = _insights(s)
    assert ins.dormancy["likely_dormant_count"] == 0
    assert ins.job_facts["unseen0"].dormancy_state == "inconclusive"


def test_unscheduled_job_with_no_runs_cannot_be_judged(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "busy", date_conditions=True, start_times="02:00")
        _job(s, "down", condition="s(busy)")
        _runs(s, "busy", range(30))
        s.commit()
        ins = _insights(s)
    assert ins.job_facts["down"].dormancy_state == "cannot_judge"


def test_box_is_dormant_only_when_everything_inside_is(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "live", date_conditions=True, start_times="02:00")
        _job(s, "dead_box", job_type="BOX", date_conditions=True, start_times="04:00")
        _job(s, "dead_kid", box_name="dead_box")
        _job(s, "mixed_box", job_type="BOX", date_conditions=True, start_times="05:00")
        _job(s, "m_ran", box_name="mixed_box")
        _job(s, "m_idle", box_name="mixed_box")
        _runs(s, "live", range(30))
        _runs(s, "m_ran", range(30))
        s.commit()
        ins = _insights(s)
    assert ins.job_facts["dead_box"].dormancy_state == "likely_dormant"
    assert ins.job_facts["mixed_box"].dormancy_state == "active"
    assert ins.job_facts["m_idle"].dormancy_state == "likely_dormant"


def test_name_flag_raises_confidence_and_flagged_but_active_is_reported(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "busy", date_conditions=True, start_times="02:00")
        _job(s, "old_test_load", date_conditions=True, start_times="03:00")
        _job(s, "dummy_but_used", date_conditions=True, start_times="03:00")
        _runs(s, "busy", range(6))
        _runs(s, "dummy_but_used", range(6))
        s.commit()
        ins = _insights(s)
    assert ins.job_facts["old_test_load"].dormancy_confidence == "high"
    assert ins.dormancy["confirmed_by_name_count"] == 1
    assert [d["job_name"] for d in ins.dormancy["name_flagged_but_active"]] == ["dummy_but_used"]


# --- failures, duration, frequency, schedule mismatch ----------------------

def test_always_failing_long_running_frequent_and_underrun(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "broken", date_conditions=True, start_times="02:00")
        _job(s, "slow", date_conditions=True, start_times="02:00")
        _job(s, "chatty", date_conditions=True, start_times="02:00")
        _job(s, "skipper", date_conditions=True, start_times="02:00")
        _job(s, "manual")                      # no schedule, box or condition
        _runs(s, "broken", range(10), status=JobStatus.FAILURE.value)
        _runs(s, "slow", range(10), secs=7200)
        _runs(s, "chatty", range(10), per_day=5)
        _runs(s, "skipper", [0, 9])            # window 10 days, expects ~10
        _runs(s, "manual", [3])
        s.commit()
        ins = _insights(s)
    assert [d["job_name"] for d in ins.always_failing] == ["broken"]
    assert ins.long_running[0]["job_name"] == "slow" and ins.long_running[0]["avg_minutes"] == 120
    assert ins.most_frequent[0]["job_name"] == "chatty"
    kinds = {m["job_name"]: m["kind"] for m in ins.schedule_mismatches}
    assert kinds == {"skipper": "ran_less_than_scheduled", "manual": "ran_without_trigger"}


def test_simulated_and_live_runs_are_not_evidence_on_a_dry_run_server(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "j", date_conditions=True, start_times="02:00")
        _runs(s, "j", range(30), source="simulated")
        _runs(s, "j", range(30), source="live")
        s.commit()
        ins = _insights(s)
    assert not ins.available and "import" in ins.reason
    assert "No real run history" in ins.evidence["headline"]


# --- the report API ---------------------------------------------------------

def _seed_api(isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "busy", date_conditions=True, start_times="02:00")
        _job(s, "ghost", date_conditions=True, start_times="03:00")
        _runs(s, "busy", range(30))
        s.commit()


def test_report_carries_insights_workload_and_per_job_facts(client, isolated_db):
    _seed_api(isolated_db)
    d = client.get("/api/v1/assessment/report").json()
    hi = d["history_insights"]
    assert hi["available"] and hi["window_days"] == 30
    assert hi["dormancy"]["likely_dormant_count"] == 1
    assert "History covers 30 day(s)" in hi["evidence"]["headline"]
    jobs = {j["job_name"]: j for j in d["jobs"]}
    assert jobs["ghost"]["dormancy_state"] == "likely_dormant"
    assert jobs["busy"]["run_count"] == 30 and jobs["busy"]["observed_cadence"] == "daily"
    # base numbers are not moved by dormancy
    assert d["summary"]["total_h"] > 0
    assert hi["dormancy"]["effort_if_confirmed_h"] == jobs["ghost"]["effort_h"]


def test_report_without_history_says_what_to_import(client, isolated_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        _job(s, "j")
        s.commit()
    hi = client.get("/api/v1/assessment/report").json()["history_insights"]
    assert hi["available"] is False and "import" in hi["reason"]


def test_migration_report_has_workload_insights_and_csv_provenance(client, isolated_db):
    _seed_api(isolated_db)
    d = client.get("/api/v1/assessment/migration-report").json()
    assert d["workload"]["source"] == "imported"
    assert d["history_insights"]["available"]
    import csv, io
    header, *rows = list(csv.reader(io.StringIO(d["csv"])))
    cols = header
    for c in ("risk_source", "run_count", "dormancy_state", "always_failing"):
        assert c in cols
    by_job = {r[0]: r for r in rows}
    assert by_job["ghost"][cols.index("dormancy_state")] == "likely_dormant"
    assert by_job["busy"][cols.index("risk_source")] == "observed"
