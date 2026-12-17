# Synthetic run-history test files

**Test fixtures for exercising `autosys history import` / WCC's "Import Run
History" upload. Not client deliverables, not evidence about any real
estate.** Generated from this repo's own `jil_files/` demo estate, not from
a real client export — see `dev/task9-cost-calculator/05-cost-estimation-questions.md`
S21 for what a real export's provenance and format actually look like.

| File | What |
|---|---|
| `generate_synthetic_history.py` | The generator. Reads the real job list from `AUTOSYS_DB_URL`, writes a CSV in the run-history import contract (`autosys/parser/run_history_ingest.py`'s module docstring). |
| `synthetic_run_history_247jobs.csv` | Output for the 247 non-BOX jobs in this repo's local demo estate (`jil_files/`). 60-day window, failure rates loosely keyed off each job's real `n_retrys`, with two jobs forced into clearly-HIGH / unanimous-failure outcomes so the full risk range (HIGH/MEDIUM/LOW/NONE) is demonstrated rather than left to chance at this estate's small `n_retrys>=3` sample size (2 jobs). |

| `generate_synthetic_alarms.py` | Writes the two alarm files below from the run history and the alarm settings in `jil_files/`. |
| `synthetic_ujo_alarm_export.csv` | Test data in the `ujo_alarm` column layout. Every alarm is derived from a run in `synthetic_run_history_247jobs.csv`: a failure alarm at each failed run of a job with `alarm_if_fail` on, a retries-exhausted alarm on the last attempt, and a max-run alarm for a run longer than `max_run_alarm`. Alarms in the last 3 days of the window are left open. |
| `synthetic_ujo_intcodes_alarm.csv` | The matching `ujo_intcodes` rows. **The state numbers and `fld` values in it are placeholders** (Broadcom does not publish them); a real client export replaces this file. |

The alarm files are test fixtures, not client evidence, and the column layout is
built from Broadcom's published schema rather than a real export. Confirm it
against a client sample before relying on it.

## Regenerating

```bash
# Against the local dev stack's Postgres (from the repo root, with the
# simulator containers up):
docker run --rm --network autosys-clone_default \
  -e AUTOSYS_DB_URL='postgresql://autosys:autosys@postgres:5432/autosys' \
  -v "$PWD/autosys:/app/autosys:ro" \
  -v "$PWD/run_history_files:/work" -w /work \
  autosys-clone:latest python3 generate_synthetic_history.py

# Against any PostgreSQL database holding the estate:
AUTOSYS_DB_URL=postgresql://user:pass@localhost:5432/autosys python3 generate_synthetic_history.py
```

Same seed (`--seed`, default fixed) plus the same job list reproduces the
same profile mix every time; exact timestamps shift slightly between runs
since the window is computed from the current time, not a fixed date.

## Using it

Drag `synthetic_run_history_247jobs.csv` onto WCC's "Import Run History"
modal, or:

```bash
autosys history import run_history_files/synthetic_run_history_247jobs.csv
```

Alarms (import the JIL and the run history first):

```bash
autosys history import-alarms run_history_files/synthetic_ujo_alarm_export.csv \
    --intcodes run_history_files/synthetic_ujo_intcodes_alarm.csv
```

The dashboard's **Import History** button takes the run file, the alarm file,
or both; both are optional.

No `--timezone` needed (timestamps carry an explicit UTC offset). Re-running
the same import is a no-op (idempotent re-import, see the importer's
`run_id` hashing) — safe to try more than once.
