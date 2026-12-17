"""
Alarm-history import: parser/alarm_history_ingest.py.

Mirrors tests/test_run_history_ingest.py. Runs on the PostgreSQL fixture.
"""
from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from autosys.alarm_types import canonical_alarm_type
from autosys.db.schema import AlarmRow, JobRow, JobRunRow, RunImportRow
from autosys.models.enums import JobStatus
from autosys.parser import alarm_history_ingest as mod
from autosys.parser.alarm_history_ingest import (
    ALARM_CODES, ingest_alarm_history_stream, parse_intcodes, parse_state_map,
)

T0 = datetime(2026, 1, 1, 9, 0, 0)
EPOCH = int(T0.replace(tzinfo=timezone.utc).timestamp())

# Real ujo_alarm column names; the state is numeric, so tests that use it pass
# a state map (the parser never guesses what a number means).
HEADER = "eoid,alarm,alarm_time,job_name,joid,evt_num,state,the_user,state_time,event_comment,len,response\n"
STATES = {1: "OPEN", 2: "ACKNOWLEDGED", 3: "CLOSED"}
GENERIC = "alarm_id,alarm_type,raised_at,cleared_at,status,job_name\n"


@pytest.fixture()
def db(pg_db):
    from autosys.db.connection import sync_session
    with sync_session() as s:
        yield s


def _jobs(s, *names):
    for n in names:
        s.add(JobRow(job_name=n, job_type="CMD"))
    s.commit()


def _ingest(s, text: str, **kw):
    kw.setdefault("state_map", STATES)
    return ingest_alarm_history_stream(s, io.BytesIO(text.encode()), "t.csv", **kw)


def test_codes_come_from_broadcoms_alarm_reference():
    assert ALARM_CODES[503] == "JOBFAILURE" and ALARM_CODES[510] == "MAXRUNALARM"
    assert len(ALARM_CODES) >= 45


def test_one_alarm_has_one_name():
    # the simulator's name and AutoSys's name for the same alarm agree
    assert canonical_alarm_type("JOBFAILURE") == canonical_alarm_type("ALARM_IF_FAIL") == "ALARM_IF_FAIL"
    assert canonical_alarm_type(510) == canonical_alarm_type("MAX_RUN_ALARM") == "MAX_RUN_ALARM"
    assert canonical_alarm_type("502") == "MIN_RUN_ALARM"
    assert canonical_alarm_type("537") == "MUST_START_ALARM"        # other names kept
    assert canonical_alarm_type("9999") == "ALARM_9999"
    assert canonical_alarm_type("") is None


def test_every_alarm_type_the_code_writes_is_canonical():
    # nothing the simulator writes is renamed by the mapping
    from autosys.models.enums import AlarmType
    for t in AlarmType:
        assert canonical_alarm_type(t.value) == t.value


def test_loads_alarms_open_and_handled_with_no_client_text_stored(db):
    _jobs(db, "a", "b")
    rep = _ingest(db, HEADER
        + f"AL1,503,{EPOCH},a,1,10,1,,,exit code 1 for J. Smith,0,\n"
        + f"AL2,510,{EPOCH + 60},b,2,11,3,jsmith,{EPOCH + 600},too long,0,fixed\n")
    rows = {r.alarm_type: r for r in db.query(AlarmRow).all()}
    a, b = rows["ALARM_IF_FAIL"], rows["MAX_RUN_ALARM"]
    assert rep.status == "WARN" and rep.n_rows_loaded == 2 and rep.n_open == 1
    assert rep.issue_codes["client_text_dropped"] == 1
    assert a.cleared_at is None and a.source == "imported" and a.raised_at == T0
    assert b.cleared_at == T0 + timedelta(seconds=600)
    # D5: no free text, no personal names
    assert a.message == "Imported ALARM_IF_FAIL" and b.cleared_by == "imported"
    assert all(len(r.alarm_id) == 36 and r.alarm_id.startswith("imp:") for r in rows.values())
    assert a.import_id == b.import_id == rep.import_id


def test_each_import_leaves_an_audit_row_of_kind_alarms(db):
    _jobs(db, "a")
    rep = _ingest(db, HEADER + f"AL1,503,{EPOCH},a,1,1,3,,{EPOCH+5},,0,\n")
    audit = db.get(RunImportRow, rep.import_id)
    assert audit.kind == "alarms" and audit.n_rows_loaded == 1 and audit.status == rep.status
    rejected = _ingest(db, "job_name,alarm\na,503\n")
    assert db.get(RunImportRow, rejected.import_id).status == "REJECTED"


def test_reimport_is_a_no_op_and_overlapping_files_do_not_double(db):
    _jobs(db, "a")
    t1 = HEADER + f"AL1,503,{EPOCH},a,1,1,3,,{EPOCH+5},,0,\n"
    t2 = t1 + f"AL2,503,{EPOCH+60},a,1,2,3,,{EPOCH+65},,0,\n"
    assert _ingest(db, t1).n_rows_loaded == 1
    again = _ingest(db, t1)
    assert again.n_rows_loaded == 0 and again.n_rows_duplicate == 1
    overlap = _ingest(db, t2)
    assert overlap.n_rows_loaded == 1 and overlap.n_rows_duplicate == 1
    assert db.query(AlarmRow).count() == 2


def test_two_real_alarms_with_the_same_job_type_and_second_both_load(db):
    _jobs(db, "a")
    rep = _ingest(db, HEADER
        + f"E1,503,{EPOCH},a,1,1,3,,{EPOCH+5},,0,\nE2,503,{EPOCH},a,1,2,3,,{EPOCH+5},,0,\n")
    assert rep.n_rows_loaded == 2


def test_without_a_client_id_the_key_is_job_type_and_time(db):
    _jobs(db, "a")
    text = "alarm_type,raised_at,cleared_at,job_name\n503,%d,%d,a\n" % (EPOCH, EPOCH + 5)
    assert _ingest(db, text).n_rows_loaded == 1
    assert _ingest(db, text).n_rows_duplicate == 1


def test_unknown_jobs_are_counted_sampled_and_not_loaded(db):
    _jobs(db, "a")
    rep = _ingest(db, HEADER
        + f"AL1,503,{EPOCH},a,1,1,3,,{EPOCH+5},,0,\nAL9,503,{EPOCH},ghost,1,1,3,,{EPOCH+5},,0,\n")
    assert rep.n_rows_unknown_job == 1 and rep.unknown_job_samples == ["ghost"]
    assert db.query(AlarmRow).count() == 1


# --- state: never guessed ---------------------------------------------------

def test_intcodes_resolve_states_and_alarm_names(db):
    _jobs(db, "a")
    codes = "code,fld,text\n7,alarm_state,OPEN\n8,alarm_state,CLOSED\n999,alarm,CUSTOM_ALARM\n"
    assert parse_intcodes(codes) == ({999: "CUSTOM_ALARM"}, {7: "OPEN", 8: "CLOSED"})
    rep = _ingest(db, HEADER + f"AL1,999,{EPOCH},a,1,1,7,,,,0,\nAL2,503,{EPOCH},a,1,2,8,,{EPOCH+9},,0,\n",
                  intcodes_text=codes, state_map=None)
    got = {r.alarm_type: r for r in db.query(AlarmRow).all()}
    assert rep.n_rows_loaded == 2
    assert got["CUSTOM_ALARM"].cleared_at is None and got["ALARM_IF_FAIL"].cleared_at is not None


def test_state_map_flag_parses_and_rejects_bad_pairs():
    assert parse_state_map("1=open, 3=CLOSED") == {1: "OPEN", 3: "CLOSED"}
    with pytest.raises(ValueError):
        parse_state_map("1-OPEN")


def test_an_unresolved_numeric_state_rejects_the_whole_file_and_loads_nothing(db):
    _jobs(db, "a")
    rep = _ingest(db, HEADER + f"AL1,503,{EPOCH},a,1,1,3,,{EPOCH+5},,0,\nAL2,503,{EPOCH+9},a,1,2,42,,,,0,\n",
                  state_map=None)
    assert rep.status == "REJECTED" and "'42'" in rep.reject_reason and "'3'" in rep.reject_reason
    assert "never guessed" in rep.reject_reason
    assert db.query(AlarmRow).count() == 0


def test_a_text_state_the_parser_does_not_know_rejects_the_file(db):
    _jobs(db, "a")
    rep = _ingest(db, GENERIC + f"A1,503,{EPOCH},,BANANA,a\n")
    assert rep.status == "REJECTED" and "BANANA" in rep.reject_reason
    assert db.query(AlarmRow).count() == 0


def test_text_states_need_no_mapping(db):
    _jobs(db, "a")
    rep = _ingest(db, GENERIC + f"A1,503,{EPOCH},,OPEN,a\nA2,510,{EPOCH},{EPOCH+5},CLEARED,a\n", state_map=None)
    assert rep.n_open == 1 and set(rep.issue_codes) == {"alarms_without_run_history"}


def test_a_file_with_no_state_and_no_handled_time_is_rejected(db):
    _jobs(db, "a")
    rep = _ingest(db, f"job_name,alarm_type,raised_at\na,503,{EPOCH}\n")
    assert rep.status == "REJECTED" and "neither a state column" in rep.reject_reason


def test_a_handled_time_column_alone_is_enough_to_tell_open_from_handled(db):
    _jobs(db, "a")
    rep = _ingest(db, f"job_name,alarm_type,raised_at,cleared_at\na,503,{EPOCH},\na,510,{EPOCH},{EPOCH+5}\n")
    assert rep.n_rows_loaded == 2 and rep.n_open == 1


def test_a_handled_alarm_with_no_time_is_flagged(db):
    _jobs(db, "a")
    rep = _ingest(db, GENERIC + f"A1,503,{EPOCH},,CLOSED,a\n")
    assert rep.issue_codes["handled_time_missing"] == 1 and rep.n_open == 0


# --- timestamps -------------------------------------------------------------

def test_four_timezone_paths_and_epoch(db):
    _jobs(db, "a")
    base = "alarm_type,raised_at,cleared_at,job_name\n"
    iso = _ingest(db, base + "503,2026-01-01T09:00:00Z,2026-01-01T09:05:00Z,a\n")          # offset in the value
    assert iso.n_rows_loaded == 1
    naive_utc = _ingest(db, base + "510,2026-01-01 09:00:00,2026-01-01 09:05:00,a\n", declared_timezone="UTC")
    assert naive_utc.n_rows_loaded == 1
    ny = _ingest(db, base + "511,2026-01-01T04:00:00,2026-01-01T04:05:00,a\n", declared_timezone="America/New_York")
    assert ny.n_rows_loaded == 1
    epoch = _ingest(db, base + f"512,{EPOCH},{EPOCH+300},a\n")                               # no zone needed
    assert epoch.n_rows_loaded == 1
    assert {r.raised_at for r in db.query(AlarmRow).all()} == {T0}      # all four are 09:00 UTC


def test_a_naive_timestamp_with_no_declared_zone_rejects_the_file(db):
    _jobs(db, "a")
    rep = _ingest(db, "alarm_type,raised_at,cleared_at,job_name\n503,2026-01-01 09:00:00,2026-01-01 09:05:00,a\n")
    assert rep.status == "REJECTED" and "timezone" in rep.reject_reason
    assert db.query(AlarmRow).count() == 0


def test_an_unknown_timezone_rejects_the_file(db):
    _jobs(db, "a")
    rep = _ingest(db, GENERIC + f"A1,503,{EPOCH},,OPEN,a\n", declared_timezone="Mars/Olympus")
    assert rep.status == "REJECTED" and "Mars/Olympus" in rep.reject_reason


# --- file syntax and column aliases -----------------------------------------

def test_real_and_generic_column_names_are_both_accepted(db):
    _jobs(db, "a")
    real = _ingest(db, HEADER + f"AL1,503,{EPOCH},a,1,1,1,,,,0,\n")
    generic = _ingest(db, GENERIC + f"A2,510,{EPOCH+1},,OPEN,a\n")
    assert real.n_rows_loaded == generic.n_rows_loaded == 1


def test_tsv_pipe_and_json_lines(db):
    _jobs(db, "a")
    tsv = "job_name\talarm_type\traised_at\tstatus\na\t503\t%d\tOPEN\n" % EPOCH
    pipe = "job_name|alarm_type|raised_at|status\na|510|%d|OPEN\n" % EPOCH
    js = '{"job_name": "a", "alarm_type": "MINRUNALARM", "raised_at": %d, "status": "OPEN"}\n' % EPOCH
    assert [_ingest(db, t, state_map=None).format for t in (tsv, pipe, js)] == ["tsv", "pipe", "jsonl"]
    assert db.query(AlarmRow).count() == 3


def test_missing_required_columns_reject_the_file_and_name_them(db):
    rep = _ingest(db, "job_name,alarm_type\na,503\n")
    assert rep.status == "REJECTED" and "raised_at/alarm_time" in rep.reject_reason


# --- row outcomes ------------------------------------------------------------

def test_cleared_before_raised_and_future_rows_are_skipped_with_a_code(db):
    _jobs(db, "a")
    future = int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp())
    rep = _ingest(db, GENERIC
        + f"A1,503,{EPOCH},{EPOCH-60},CLOSED,a\n"
        + f"A2,503,{future},,OPEN,a\n"
        + f"A3,503,{EPOCH},,OPEN,a\n")
    assert rep.issue_codes["cleared_before_raised"] == 1 and rep.issue_codes["future_timestamp"] == 1
    assert rep.n_rows_skipped == 2 and rep.n_rows_loaded == 1 and rep.status == "WARN"


def test_alarms_for_jobs_with_no_imported_runs_warn_but_load(db):
    _jobs(db, "with_runs", "no_runs")
    db.add(JobRunRow(run_id=str(uuid.uuid4()), job_name="with_runs", status=JobStatus.SUCCESS.value,
                     start_time=T0, source="imported", retry_count=0, run_date="2026-01-01"))
    db.commit()
    rep = _ingest(db, GENERIC + f"A1,503,{EPOCH},,OPEN,with_runs\nA2,503,{EPOCH},,OPEN,no_runs\n")
    assert rep.n_rows_loaded == 2 and rep.issue_codes["alarms_without_run_history"] == 1


def test_replace_lets_a_corrected_export_update_a_loaded_alarm(db):
    _jobs(db, "a")
    _ingest(db, GENERIC + f"A1,503,{EPOCH},,OPEN,a\n")
    _ingest(db, GENERIC + f"A1,503,{EPOCH},{EPOCH+60},CLOSED,a\n", on_conflict="replace")
    row = db.query(AlarmRow).one()
    db.refresh(row)
    assert row.cleared_at == T0 + timedelta(seconds=60)


def test_a_bulk_insert_stays_under_the_value_budget_and_still_loads_everything(db):
    assert mod._BATCH_ROWS * len(AlarmRow.__table__.columns) <= 50_000
    _jobs(db, "a")
    n = mod._BATCH_ROWS * 2 + 7                   # forces three statements
    text = GENERIC + "".join(f"A{i},503,{EPOCH + i},,OPEN,a\n" for i in range(n))
    assert _ingest(db, text, state_map=None).n_rows_loaded == n


# --- the sample files --------------------------------------------------------

SAMPLES = Path(__file__).parent.parent / "run_history_files"


def test_sample_alarm_export_is_derived_from_the_sample_run_history():
    """Every alarm in the example file points at a run in the example run
    history, by the rules in generate_synthetic_alarms.py."""
    def ep(t: str) -> int:
        return int(datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())

    runs = list(csv.DictReader((SAMPLES / "synthetic_run_history_247jobs.csv").open()))
    alarms = list(csv.DictReader((SAMPLES / "synthetic_ujo_alarm_export.csv").open()))
    jobs = {r["job_name"] for r in runs}
    failed_ends = {(r["job_name"], ep(r["end_time"])) for r in runs if r["status"] == "FA"}
    by_job: dict[str, list] = {}
    for r in runs:
        by_job.setdefault(r["job_name"], []).append(r)

    assert alarms and {a["job_name"] for a in alarms} <= jobs
    for a in alarms:
        t = int(a["alarm_time"])
        if a["alarm"] in ("503", "505"):
            assert (a["job_name"], t) in failed_ends, a
        else:                                   # 510: raised while a run was still going
            assert any(ep(r["start_time"]) < t <= ep(r["end_time"]) for r in by_job[a["job_name"]]), a
    alarmed = {(a["job_name"], int(a["alarm_time"])) for a in alarms if a["alarm"] == "503"}
    unalarmed_jobs = {j for j, t in failed_ends if (j, t) not in alarmed}
    jil = "\n".join(p.read_text(errors="replace") for p in (SAMPLES.parent / "jil_files").glob("*.jil"))
    for j in unalarmed_jobs:
        stanza = jil.split(f"insert_job: {j} ", 1)[1].split("insert_job:", 1)[0]
        assert "alarm_if_fail: 0" in stanza, j


def test_cli_and_sample_import_report_the_same_counts(pg_db):
    """The sample file, loaded through the CLI, gives the counts the API gives."""
    from autosys.cli.history_cmd import history_group
    from autosys.db.connection import sync_session
    from autosys.parser.jil_ingest import ingest_paths
    jil_dir = SAMPLES.parent / "jil_files"
    ingest_paths(sync_session, sorted(jil_dir.glob("*.jil")))
    runner = CliRunner()
    out = runner.invoke(history_group, ["import-alarms", str(SAMPLES / "synthetic_ujo_alarm_export.csv"),
                                        "--intcodes", str(SAMPLES / "synthetic_ujo_intcodes_alarm.csv")])
    assert out.exit_code == 0, out.output
    with sync_session() as s:
        n_cli = s.query(AlarmRow).filter(AlarmRow.source == "imported").count()
    assert n_cli > 0 and f"{n_cli:,} loaded" in out.output

    again = runner.invoke(history_group, ["import-alarms", str(SAMPLES / "synthetic_ujo_alarm_export.csv"),
                                          "--intcodes", str(SAMPLES / "synthetic_ujo_intcodes_alarm.csv")])
    assert "0 loaded" in again.output and f"{n_cli:,} duplicate" in again.output
