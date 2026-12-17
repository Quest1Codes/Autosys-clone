"""
Alarm-history API: POST /api/v1/history/alarms/import, coverage, prescan, and
what an import does to the report. Mirrors tests/test_history_api.py. Runs on
the PostgreSQL fixture.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from autosys.db.schema import AlarmRow, JobRow, JobRunRow
from autosys.models.enums import JobStatus

T0 = datetime(2026, 1, 1, 9, 0, 0)
EPOCH = int(T0.replace(tzinfo=timezone.utc).timestamp())
URL = "/api/v1/history/alarms/import"
HEADER = "alarm_id,alarm_type,raised_at,cleared_at,status,job_name\n"


def _csv(*rows: str) -> bytes:
    return (HEADER + "".join(rows)).encode()


OPEN_ALARM = _csv(f"A1,503,{EPOCH},,OPEN,a\n")


@pytest.fixture()
def client(pg_db):
    from autosys.app_server.main import create_app
    with TestClient(create_app(start_eps=False)) as c:
        yield c


@pytest.fixture()
def auth_client(pg_db, oidc_env):
    from autosys.app_server.main import create_app
    with TestClient(create_app(start_eps=False)) as c:
        yield c


def _seed(*names, runs: int = 0):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        for n in names:
            s.add(JobRow(job_name=n, job_type="CMD"))
        s.commit()
        for n in names:
            for d in range(runs):
                st = T0 + timedelta(days=d)
                s.add(JobRunRow(run_id=str(uuid.uuid4()), job_name=n, status=JobStatus.SUCCESS.value,
                                start_time=st, end_time=st + timedelta(seconds=60), duration_secs=60,
                                run_date=st.strftime("%Y-%m-%d"), source="imported", retry_count=0))
        s.commit()


def _post(client, body=OPEN_ALARM, **kw):
    return client.post(URL, files={"file": ("a.csv", body, "text/csv")}, **kw)


def test_import_persists_and_returns_the_report(client):
    _seed("a")
    r = _post(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["n_rows_loaded"] == 1 and body["n_open"] == 1 and body["import_id"]
    assert _post(client).json()["n_rows_duplicate"] == 1


def test_an_unresolved_state_is_a_200_with_status_rejected(client):
    _seed("a")
    r = _post(client, f"alarm_id,alarm_type,raised_at,state,job_name\nA1,503,{EPOCH},7,a\n".encode())
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"
    assert "'7'" in r.json()["reject_reason"]


def test_state_map_and_intcodes_resolve_numeric_states(client):
    _seed("a")
    body = f"alarm_id,alarm_type,raised_at,state,job_name\nA1,503,{EPOCH},7,a\n".encode()
    r = client.post(URL, files={"file": ("a.csv", body, "text/csv")}, params={"state_map": "7=OPEN"})
    assert r.json()["n_open"] == 1
    r = client.post(URL, files={"file": ("b.csv", body.replace(b"A1", b"A2"), "text/csv"),
                                "intcodes": ("c.csv", b"code,fld,text\n7,alarm_state,OPEN\n", "text/csv")})
    assert r.json()["n_rows_loaded"] == 1


def test_a_malformed_state_map_is_a_422(client):
    _seed("a")
    assert _post(client, params={"state_map": "nonsense"}).status_code == 422


def test_oversized_upload_is_a_413_before_the_body_is_read(client):
    r = client.post(URL, files={"file": ("a.csv", OPEN_ALARM, "text/csv")},
                    headers={"content-length": str(500 * 1024 * 1024)})
    assert r.status_code == 413


class TestRoleEnforcement:
    def _cookie(self, role):
        from autosys.app_server.auth import encode_session_token
        return {"wcc_session": encode_session_token("u", role)}

    def test_viewer_403(self, auth_client):
        assert _post(auth_client, cookies=self._cookie("viewer")).status_code == 403

    def test_operator_200(self, auth_client):
        _seed("a")
        r = _post(auth_client, cookies=self._cookie("operator"))
        assert r.status_code == 200 and r.json()["n_rows_loaded"] == 1

    def test_no_token_is_rejected(self, auth_client):
        assert _post(auth_client).status_code in (401, 403)


def test_two_open_alarms_after_imported_runs_make_the_job_high(client):
    _seed("a", "quiet", runs=12)
    r = _post(client, _csv(f"A1,503,{EPOCH},,OPEN,a\n", f"A2,510,{EPOCH+60},,OPEN,a\n"))
    assert r.json()["n_open"] == 2
    rep = client.get("/api/v1/assessment/report?simulate=false").json()
    jobs = {j["job_name"]: j for j in rep["jobs"]}
    assert jobs["a"]["risk"] == "HIGH" and "2 active alarms" in jobs["a"]["risk_drivers"]
    assert jobs["quiet"]["risk"] == "NONE"
    assert rep["coverage"]["alarms_observed"] is True


def test_coverage_reports_the_alarm_window_next_to_the_run_window(client):
    _seed("a", "b", runs=12)
    _post(client, _csv(f"A1,503,{EPOCH+86400},,OPEN,a\n", f"A2,503,{EPOCH+3*86400},{EPOCH+3*86400+60},CLOSED,b\n"))
    cov = client.get("/api/v1/history/coverage").json()
    assert cov["alarms_imported"] == 2 and cov["jobs_with_imported_alarms"] == 2
    assert cov["alarms_open_at_export"] == 1
    assert cov["alarms_window_start"].startswith("2026-01-02") and cov["alarms_window_end"].startswith("2026-01-04")
    # the run window is measured separately and is wider than the alarm window
    assert cov["jobs_with_imported_evidence"] == 2


def test_prescan_exposes_alarm_history_for_the_report(client):
    _seed("a", "b")
    assert client.get("/api/v1/assessment/prescan").json()["alarm_history_jobs"] == 0
    _post(client, _csv(f"A1,503,{EPOCH},,OPEN,a\n", f"A2,503,{EPOCH+60},,OPEN,b\n"))
    pre = client.get("/api/v1/assessment/prescan").json()
    assert pre["alarm_history_jobs"] == 2
    assert pre["alarms_window_start"].startswith("2026-01-01")


def test_prescan_reports_the_run_window_next_to_the_alarm_window(client):
    _seed("a", runs=3)
    pre = client.get("/api/v1/assessment/prescan").json()
    assert pre["history_jobs"] == 1
    assert pre["history_window_start"].startswith("2026-01-01")
    assert pre["history_window_end"].startswith("2026-01-03")


def test_simulated_alarms_never_reach_prescan_or_coverage(client, pg_db):
    from autosys.db.connection import sync_session
    _seed("a")
    with sync_session() as s:
        s.add(AlarmRow(alarm_id="s1", job_name="a", alarm_type="ALARM_IF_FAIL", message="m",
                       raised_at=T0, source="simulated"))
        s.commit()
    assert client.get("/api/v1/history/coverage").json()["alarms_imported"] == 0
    assert client.get("/api/v1/assessment/prescan").json()["alarm_history_jobs"] == 0


def test_importing_alarms_is_allowed_while_simulated_alarms_exist(client, pg_db):
    # D7: the source filter is the guarantee, not a refusal
    from autosys.db.connection import sync_session
    _seed("a")
    with sync_session() as s:
        s.add(AlarmRow(alarm_id="s1", job_name="a", alarm_type="ALARM_IF_FAIL", message="m",
                       raised_at=T0, source="simulated"))
        s.commit()
    assert _post(client).status_code == 200


def test_clear_estate_removes_imported_alarms(client):
    _seed("a")
    _post(client)
    assert client.delete("/api/v1/estate", params={"confirm_job_count": 1}).status_code == 200
    from autosys.db.connection import sync_session
    with sync_session() as s:
        assert s.query(AlarmRow).count() == 0


def test_report_alarm_block_counts_only_imported_alarms(client):
    # The history-insights alarms block (INS-2) reads the same real-alarm source.
    _seed("a", runs=12)
    r = client.get("/api/v1/assessment/report?simulate=false").json()["history_insights"]["alarms"]
    assert r["available"] is False and "import-alarms" in r["reason"]
    _post(client, _csv(f"A1,503,{EPOCH},,OPEN,a\n", f"A2,510,{EPOCH+60},{EPOCH+120},CLOSED,a\n"))
    al = client.get("/api/v1/assessment/report?simulate=false").json()["history_insights"]["alarms"]
    assert al["available"] and al["total"] == 2 and al["open"] == 1
    assert {t["alarm_type"] for t in al["by_type"]} == {"ALARM_IF_FAIL", "MAX_RUN_ALARM"}


# --- configured vs fired, per-job breakdown, and the "no alarm" markers ---------

def _seed_alert_estate():
    """a: alarm_if_fail + max_run_alarm configured; b: alarm_if_fail only;
    c: nothing configured. Imported runs for all three."""
    from autosys.db.connection import sync_session
    with sync_session() as s:
        s.add(JobRow(job_name="a", job_type="CMD", alarm_if_fail=True, max_run_alarm=30))
        s.add(JobRow(job_name="b", job_type="CMD", alarm_if_fail=True))
        s.add(JobRow(job_name="c", job_type="CMD"))
        s.commit()
        for n in ("a", "b", "c"):
            for d in range(12):
                st = T0 + timedelta(days=d)
                s.add(JobRunRow(run_id=str(uuid.uuid4()), job_name=n, status=JobStatus.SUCCESS.value,
                                start_time=st, end_time=st + timedelta(seconds=60), duration_secs=60,
                                run_date=st.strftime("%Y-%m-%d"), source="imported", retry_count=0))
        s.commit()


def _report(client):
    return client.get("/api/v1/assessment/report?simulate=false").json()


def test_configured_vs_fired_says_which_alerts_never_fired(client):
    _seed_alert_estate()
    # a: failure alarm fired twice (JOBFAILURE = 503); b: nothing; max-run on a fired once
    _post(client, _csv(f"A1,503,{EPOCH},{EPOCH+60},CLOSED,a\n", f"A2,503,{EPOCH+3600},,OPEN,a\n",
                       f"A3,510,{EPOCH+7200},{EPOCH+7300},CLOSED,a\n"))
    cf = {x["alarm_type"]: x for x in _report(client)["history_insights"]["alarms"]["configured_vs_fired"]}
    fail = cf["ALARM_IF_FAIL"]
    assert (fail["configured_jobs"], fail["fired_jobs"], fail["never_fired_jobs"], fail["fired_count"]) == (2, 1, 1, 2)
    assert fail["autosys_name"] == "JOBFAILURE" and fail["jil_attribute"] == "alarm_if_fail"
    mx = cf["MAX_RUN_ALARM"]
    assert (mx["configured_jobs"], mx["fired_jobs"], mx["never_fired_jobs"]) == (1, 1, 0)
    assert "MIN_RUN_ALARM" not in cf            # neither configured nor fired


def test_an_alarm_that_fired_without_being_configured_is_counted_separately(client):
    _seed_alert_estate()
    _post(client, _csv(f"A1,503,{EPOCH},,OPEN,c\n"))        # c has no alarm_if_fail
    fail = {x["alarm_type"]: x for x in _report(client)["history_insights"]["alarms"]
            ["configured_vs_fired"]}["ALARM_IF_FAIL"]
    assert fail["fired_without_config_jobs"] == 1 and fail["fired_jobs"] == 0


def test_by_type_carries_the_autosys_name_and_distinct_jobs(client):
    _seed_alert_estate()
    _post(client, _csv(f"A1,503,{EPOCH},,OPEN,a\n", f"A2,503,{EPOCH+60},,OPEN,b\n",
                       f"A3,503,{EPOCH+120},,OPEN,b\n"))
    top = _report(client)["history_insights"]["alarms"]["by_type"][0]
    assert top == {"alarm_type": "ALARM_IF_FAIL", "autosys_name": "JOBFAILURE", "count": 3, "jobs": 2}


def test_each_job_says_what_alarm_history_holds_for_it(client):
    _seed_alert_estate()
    assert {j["job_name"]: j["alarm_history"] for j in _report(client)["jobs"]} == {
        "a": "not_imported", "b": "not_imported", "c": "not_imported"}
    _post(client, _csv(f"A1,503,{EPOCH},{EPOCH+60},CLOSED,a\n", f"A2,510,{EPOCH+60},,OPEN,a\n"))
    jobs = {j["job_name"]: j for j in _report(client)["jobs"]}
    assert jobs["b"]["alarm_history"] == "none_listed" and jobs["b"]["alarm_types"] == {}
    a = jobs["a"]
    assert a["alarm_history"] == "listed"
    assert a["alarm_types"] == {"ALARM_IF_FAIL": 1, "MAX_RUN_ALARM": 1}
    assert a["last_alarm_at"].startswith("2026-01-01T09:01")
    assert a["oldest_open_alarm_at"].startswith("2026-01-01T09:01")
    assert a["alarms_per_100_runs"] == round(100 * 2 / 12, 1)
    assert jobs["b"]["alarms_per_100_runs"] is None      # only given where alarms are listed


def test_coverage_carries_both_windows(client):
    _seed_alert_estate()
    _post(client, _csv(f"A1,503,{EPOCH+86400},{EPOCH+86460},CLOSED,a\n"))
    rep = _report(client)
    cov = rep["coverage"]
    assert cov["history_window_start"].startswith("2026-01-01") and cov["history_window_end"].startswith("2026-01-12")
    assert cov["alarms_window_start"].startswith("2026-01-02") and cov["alarms_window_end"].startswith("2026-01-02")
