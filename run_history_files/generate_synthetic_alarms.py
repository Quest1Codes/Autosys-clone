"""
Build a SYNTHETIC ujo_alarm export that is derived, row by row, from
synthetic_run_history_247jobs.csv and the alarm settings in ../jil_files, so
the alarms correlate with the runs instead of being random.

NOT a real AutoSys export. Column names, order and types follow Broadcom's
published ujo_alarm schema (r11); alarm codes are from Broadcom's Alarms
reference (12.0). The `state` codes and the `len` column are NOT documented
anywhere we could find, so the values here are placeholders -- see
synthetic_ujo_intcodes_alarm.csv. Replace with a real sample before relying on it.

Rules (each alarm points at exactly one run in the history file):

* JOBFAILURE (503): every failed run (status FA) of a job whose JIL has
  alarm_if_fail on (AutoSys default is on). Raised at the run's end_time.
* MAX_RETRYS (505): a failed run whose `attempt` equals the job's n_retrys
  (n_retrys > 0), i.e. the last retry has failed. Raised at its end_time.
* MAXRUNALARM (510): any run longer than the job's max_run_alarm minutes.
  Raised at start_time + max_run_alarm.
* A job whose JIL turns alarm_if_fail off gets no 503 for its failures.

State: alarms raised in the last 3 days of the window are OPEN; older ones were
handled (ACKNOWLEDGED or CLOSED) by an operator some minutes to hours later.
All choices are deterministic (seeded).

    python run_history_files/generate_synthetic_alarms.py
"""
import csv
import random
import re
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
SRC = HERE / "synthetic_run_history_247jobs.csv"
JIL_DIR = HERE.parent / "jil_files"
OUT = HERE / "synthetic_ujo_alarm_export.csv"
CODES = HERE / "synthetic_ujo_intcodes_alarm.csv"

COLUMNS = ["eoid", "alarm", "alarm_time", "job_name", "joid", "evt_num",
           "state", "the_user", "state_time", "event_comment", "len", "response"]

ALARM_CODES = {503: "JOBFAILURE", 505: "MAX_RETRYS", 510: "MAXRUNALARM"}
# PLACEHOLDERS: Broadcom does not document alarm state numbers on the pages we found.
STATE_OPEN, STATE_ACKNOWLEDGED, STATE_CLOSED = 1, 2, 3
OPERATORS = ["opsadmin1", "opsadmin2", "batchsupport"]
RESPONSES = ["rerun ok", "data feed late, restarted", "known issue, ticket raised", "cleared"]
OPEN_WINDOW_SECS = 3 * 86400


def epoch(ts: str) -> int:
    return int(datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def jil_settings() -> dict[str, dict]:
    """alarm_if_fail / n_retrys / max_run_alarm per job, read from the JIL files."""
    out: dict[str, dict] = {}
    for path in sorted(JIL_DIR.glob("*.jil")):
        cur = None
        for line in path.read_text(errors="replace").splitlines():
            m = re.match(r"\s*insert_job:\s*(\S+)", line)
            if m:
                cur = out[m.group(1)] = {"alarm_if_fail": 1, "n_retrys": 0, "max_run_alarm": None}
                continue
            m = re.match(r"\s*(alarm_if_fail|n_retrys|max_run_alarm):\s*(\d+)", line)
            if m and cur is not None:
                cur[m.group(1)] = int(m.group(2))
    return out


def main() -> None:
    rnd = random.Random(7)
    rows = list(csv.DictReader(SRC.open()))
    cfg = jil_settings()
    joid = {n: 1000 + i for i, n in enumerate(sorted({r["job_name"] for r in rows}))}
    last = max(epoch(r["end_time"]) for r in rows)

    raised = []     # (time, code, run, comment)
    for r in rows:
        c = cfg.get(r["job_name"], {"alarm_if_fail": 1, "n_retrys": 0, "max_run_alarm": None})
        start, end = epoch(r["start_time"]), epoch(r["end_time"])
        if r["status"] == "FA":
            if c["alarm_if_fail"]:
                raised.append((end, 503, r, f"exit code {r['exit_code']} on {r['machine']}"))
            if c["n_retrys"] > 0 and int(r["attempt"]) == c["n_retrys"]:
                raised.append((end, 505, r, f"retries exhausted ({c['n_retrys']}) on {r['machine']}"))
        mx = c["max_run_alarm"]
        if mx and end - start > mx * 60:
            raised.append((start + mx * 60, 510, r, f"ran longer than {mx} min"))

    raised.sort(key=lambda x: (x[0], x[1], x[2]["job_name"]))
    out, evt = [], 500000
    for t, code, r, comment in raised:
        evt += rnd.randint(1, 40)
        name = r["job_name"]
        if t > last - OPEN_WINDOW_SECS:
            state, user, st, resp = STATE_OPEN, "", "", ""
        else:
            state = rnd.choice([STATE_ACKNOWLEDGED, STATE_CLOSED, STATE_CLOSED])
            user, st, resp = rnd.choice(OPERATORS), t + rnd.randint(300, 6 * 3600), rnd.choice(RESPONSES)
        out.append([f"AL{evt:010d}", code, t, name, joid[name], evt,
                    state, user, st, comment, 0, resp])

    with OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        w.writerows(out)
    with CODES.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "fld", "text"])
        for c, n in sorted(ALARM_CODES.items()):
            w.writerow([c, "alarm", n])                         # fld value is a guess
        for c, n in ((STATE_OPEN, "OPEN"), (STATE_ACKNOWLEDGED, "ACKNOWLEDGED"), (STATE_CLOSED, "CLOSED")):
            w.writerow([c, "alarm_state", n])                   # placeholder codes AND fld
    by = {}
    for x in out:
        by[x[1]] = by.get(x[1], 0) + 1
    print(f"{len(out)} alarms -> {OUT.name}  {dict(sorted(by.items()))}")


if __name__ == "__main__":
    main()
