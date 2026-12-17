# History insights and alarm import: what changed

Imported run history and alarms now add findings to the assessment report.
Size, effort, gap tags and migration signals still come from the job
definitions and are **not** changed by history.

## 1. Report findings from run history

New module `autosys/analysis/history_insights.py`. Real runs only: imported
runs on a dry-run server, imported plus live on a real-execution server.
Simulated runs are never used.

| Finding | What it is |
|---|---|
| Dormant jobs | No runs in the window, judged against the job's own schedule (or its box's). `likely_dormant` only if the window covers at least 2 schedule gaps; otherwise `inconclusive`. No schedule means `cannot_judge`. Nothing is flagged if under 20% of jobs have any run. Boxes roll up from their children. |
| Effort if confirmed | Raw hours of the likely-dormant jobs, as a separate figure. Base effort is untouched. |
| Always-failing jobs | 2 or more runs, all failed. |
| Longest-running / most frequent | Top 10 of each. |
| Schedule vs reality | Ran far less than scheduled, or ran with no schedule, box or condition. |
| Evidence headline | One line saying what the findings rest on. |

## 2. Alarm import

Alarms are a separate record in AutoSys (`ujo_alarm`), not part of run history.
Full contract: `autosys/parser/alarm_history_ingest.py` and `ALARM-HISTORY-PLAN.md`.

- CLI: `autosys history import-alarms FILE [--intcodes FILE] [--state-map 1=OPEN,3=CLOSED] [--timezone TZ] [--on-conflict skip|replace]`
- API: `POST /api/v1/history/alarms/import` (optional `intcodes` file, `state_map`, `on_conflict`)
- Dashboard: one **Import History** button; run history and alarm history are both optional.
- New columns: `alarms.source` (`imported`, `live`, `simulated`, `manual`, `unknown`),
  `alarms.import_id`, `ujo_run_import.kind` (`runs` / `alarms`). Existing alarm rows become
  `unknown` and never count as evidence.
- Every alarm writer sets `source`. The dry-run scheduler and the scratch simulation write
  `simulated`; the Alarm Console tags those. Only real alarms feed risk and `alarms_observed`.
- **States are never guessed.** Text states work; numeric states need `--intcodes` or
  `--state-map`, otherwise the whole file is rejected and the values are named.
- No client free text or user names are stored (message becomes `Imported <type>`).
- One name per alarm (`autosys/alarm_types.py`): AutoSys `JOBFAILURE` and the simulator's
  `ALARM_IF_FAIL` are the same alarm.
- Re-importing is safe. Alarms for jobs not in the JIL are counted and skipped.
- Risk wording is unchanged: a job with no alarm rows still reads "alarm history not available".
  Changing that needs sign-off (gate G1 in the plan).

## 3. JSON changes

**`GET /assessment/report`** and **`GET /assessment/migration-report`**

- Each job gains: `run_count`, `runs_per_day`, `observed_cadence`, `avg_run_minutes`,
  `dormancy_state`, `dormancy_reason`, `dormancy_confidence`, `always_failing`,
  `alarm_count`, `active_alarms`, and (alarm detail) `alarm_history`
  (`listed` / `none_listed` / `not_imported`; blank when there is no real run history),
  `alarm_types` (count per type), `last_alarm_at`, `oldest_open_alarm_at`,
  `alarms_per_100_runs` (informational, never used in risk).
- New block `history_insights`: `available`, `reason`, `window_*`, `evidence`,
  `dormancy`, `always_failing`, `long_running`, `most_frequent`,
  `schedule_mismatches`, `alarms`.
- `alarms.by_type` adds `autosys_name` (e.g. `JOBFAILURE`) and `jobs`. New
  `alarms.configured_vs_fired`: per alarm type, `configured_jobs` (from the JIL),
  `fired_jobs`, `never_fired_jobs`, `fired_without_config_jobs`, `fired_count`. An alert
  that never fired is untested by this history, not proven safe.
- `coverage` adds `history_window_start/end` and `alarms_window_start/end`.
- `migration-report` also gains the `workload` block it was missing.
- CSV gains: `risk_source`, `run_count`, `observed_cadence`, `dormancy_state`,
  `always_failing`, `alarm_count`, `active_alarms`.

**`GET /history/coverage`** gains `alarms_imported`, `jobs_with_imported_alarms`, `alarms_open_at_export`, `alarms_window_start`, `alarms_window_end`. **`GET /assessment/prescan`** gains `alarm_history_jobs`, `alarms_window_start`, `alarms_window_end`.

## 4. Other

- Example data (synthetic, not a real export) in `run_history_files/`:
  `synthetic_ujo_alarm_export.csv`, `synthetic_ujo_intcodes_alarm.csv`, and
  `generate_synthetic_alarms.py`. Every alarm is derived from a run in
  `synthetic_run_history_247jobs.csv` and the alarm settings in `jil_files`.
- Tests: `tests/test_history_insights.py`, `tests/test_alarm_history_ingest.py`.

## Try it

```bash
autosys jil import-dir jil_files
autosys history import run_history_files/synthetic_run_history_247jobs.csv
autosys history import-alarms run_history_files/synthetic_ujo_alarm_export.csv \
    --intcodes run_history_files/synthetic_ujo_intcodes_alarm.csv
# then GET /api/v1/assessment/report and read history_insights
```

## Known limits

- Calendar-driven jobs cannot be judged for dormancy (calendar dates are not read).
- The 20% coverage threshold and the 2-gap dormancy rule are judgement calls.
- Not yet shown in the WCC dashboard; the findings are API and CSV only.
- The alarm file format is built from Broadcom's published r11 schema. Confirm it
  against a real export from the client's AutoSys before relying on it.
