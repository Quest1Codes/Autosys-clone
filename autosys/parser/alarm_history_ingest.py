"""
Alarm-history import -- loading a client's real AutoSys alarms.

Companion to run_history_ingest.py. Run history says what ran and how it
ended; alarms are a separate record (AutoSys keeps them in the ``ujo_alarm``
table, not in ``ujo_job_runs``), and risk scoring uses them (2+ active alarms
is HIGH, one is MEDIUM). Rows written here carry ``AlarmRow.source =
"imported"`` and the ``import_id`` of their audit row (``RunImportRow`` with
``kind="alarms"``).

File contract
-------------
A header row, then rows, in CSV / TSV / pipe-delimited text or JSON Lines
(a DBA's ``SELECT ... FROM ujo_alarm`` export, or any tool's equivalent).
Real ``ujo_alarm`` column names and generic names are both accepted:

    job_name                 required. Must exist in the imported JIL
    alarm_type | alarm       required. Alarm number (503) or name (JOBFAILURE)
    raised_at | alarm_time   required. Epoch seconds/ms, or ISO-8601
    cleared_at | state_time  optional. When the alarm was handled
    status | state           name, or a number (see below)
    alarm_id | eoid          optional. The client's own id; makes re-import safe

Never stored: ``message``, ``event_comment``, ``response``, ``the_user``,
``joid``, ``evt_num``, ``len``. Free text and personal names from a client
stay out of this database; one file-level warning says they were dropped.

State -- never guessed
----------------------
Broadcom does not publish the numeric state codes, so none are assumed.
Text states are accepted (OPEN is active; ACKNOWLEDGED, CLOSED, CLEARED,
RESOLVED are handled). A number is accepted only when the optional
``ujo_intcodes`` export (``code,fld,text``) or an explicit state map
resolves it. A state that cannot be resolved rejects the *whole file* and
names the values: treating it as handled would silently erase real open
alarms from the risk score, and treating it as open would inflate it. A file
with no state column and no handled-time column is rejected for the same
reason.

Alarm names come from ``autosys.alarm_types`` (one name per alarm).

Row outcomes: a malformed row is skipped and counted; a job not in the JIL
is counted and left out; a file-level problem rejects the file. Re-importing
inserts nothing twice.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from autosys.alarm_types import BROADCOM_ALARM_CODES, canonical_alarm_type
from autosys.db.schema import AlarmRow, JobRow, JobRunRow, RunImportRow
from autosys.timeutil import utcnow
from autosys.parser.jil_ingest import decode_bytes
from autosys.parser.run_history_ingest import (
    _check_timezone_resolvable, _parse_timestamp, _serialise_history_imports,
)

OK, WARN, REJECTED = "OK", "WARN", "REJECTED"

# Kept under this name for callers that read the built-in code table.
ALARM_CODES = BROADCOM_ALARM_CODES

# Pairs of accepted header names, canonical first. A file may use either.
_ALIASES: dict[str, tuple[str, ...]] = {
    "job_name":   ("job_name",),
    "alarm_type": ("alarm_type", "alarm"),
    "raised_at":  ("raised_at", "alarm_time"),
    "cleared_at": ("cleared_at", "state_time"),
    "state":      ("status", "state"),
    "alarm_id":   ("alarm_id", "eoid"),
}
_REQUIRED = ("job_name", "alarm_type", "raised_at")
# Client text and personal names: read from the file, never stored (D5).
_DROPPED = ("message", "event_comment", "response", "the_user", "joid", "evt_num", "len")

_OPEN_STATES = frozenset({"OPEN"})
_HANDLED_STATES = frozenset({"ACKNOWLEDGED", "ACK", "CLOSED", "CLEARED", "RESOLVED"})

# One INSERT binds rows x columns values; PostgreSQL's cap is 65,535, so stay
# well under it and derive the row count from the real column count.
_VALUE_BUDGET = 50_000
_COLUMNS_PER_ROW = len(AlarmRow.__table__.columns)
_BATCH_ROWS = _VALUE_BUDGET // _COLUMNS_PER_ROW

_UNKNOWN_SAMPLES = 20
_FUTURE_SLACK = timedelta(minutes=5)
_IMPORTED_BY = "imported"
_NAIVE_REASON = ("a timestamp has no UTC offset and no timezone was declared; "
                 "declare one (UTC or an IANA name) rather than have it guessed")


@dataclass
class AlarmImportReport:
    import_id:          Optional[int] = None
    status:             str = OK
    format:             str = ""
    encoding:           str = ""
    reject_reason:      str = ""
    n_rows_read:        int = 0
    n_rows_loaded:      int = 0
    n_rows_skipped:     int = 0
    n_rows_duplicate:   int = 0
    n_rows_unknown_job: int = 0
    n_jobs:             int = 0
    n_open:             int = 0
    window_start:       Optional[datetime] = None
    window_end:         Optional[datetime] = None
    issue_codes:        dict[str, int] = field(default_factory=dict)
    unknown_job_samples: list[str] = field(default_factory=list)


def parse_intcodes(text: str) -> tuple[dict[int, str], dict[int, str]]:
    """``code,fld,text`` rows -> (alarm names, state names). Empty maps when
    the file has no usable rows."""
    alarms: dict[int, str] = {}
    states: dict[int, str] = {}
    for row in _rows(text)[1]:
        norm = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
        try:
            code = int(str(norm.get("code", "")).strip())
        except ValueError:
            continue
        fld = str(norm.get("fld", "")).strip().lower()
        name = str(norm.get("text", "")).strip().upper()
        if not name:
            continue
        if fld == "alarm":
            alarms[code] = name
        elif fld in ("alarm_state", "state"):
            states[code] = name
    return alarms, states


def parse_state_map(spec: str) -> dict[int, str]:
    """``"1=OPEN,3=CLOSED"`` -> {1: "OPEN", 3: "CLOSED"}. Raises ValueError
    on a malformed pair so the CLI can report it."""
    out: dict[int, str] = {}
    for pair in filter(None, (p.strip() for p in spec.split(","))):
        num, sep, name = pair.partition("=")
        if not sep or not num.strip().isdigit() or not name.strip():
            raise ValueError(f"bad state mapping {pair!r}; expected NUMBER=NAME")
        out[int(num)] = name.strip().upper()
    return out


def _sniff(first_line: str) -> tuple[str, Optional[str]]:
    if first_line.lstrip().startswith("{"):
        return "jsonl", None
    counts = {d: first_line.count(d) for d in (",", "\t", "|")}
    delim = max(counts, key=counts.get) if any(counts.values()) else ","
    return {",": "csv", "\t": "tsv", "|": "pipe"}[delim], delim


def _rows(text: str) -> tuple[str, list[dict]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "", []
    fmt, delim = _sniff(lines[0])
    if fmt == "jsonl":
        out = []
        for ln in lines:
            try:
                obj = json.loads(ln)
                out.append(obj if isinstance(obj, dict) else {"__bad__": ln})
            except ValueError:
                out.append({"__bad__": ln})
        return fmt, out
    return fmt, list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim))


def _timestamp(value, declared_tz: Optional[str]) -> tuple[Optional[datetime], str]:
    """Epoch seconds/ms, or whatever run history accepts (ISO-8601, AutoSys's
    MM/DD/YYYY). Returns (naive UTC or None, issue code); the codes are the
    run importer's: bad_timestamp, naive_no_tz, bad_timezone."""
    s = str(value if value is not None else "").strip()
    if not s or s.lower() in ("null", "none"):
        return None, ""
    if s.lstrip("-").isdigit():
        n = int(s)
        if n > 10**11:                               # milliseconds
            n //= 1000
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc).replace(tzinfo=None), ""
        except (OverflowError, OSError, ValueError):
            return None, "bad_timestamp"
    return _parse_timestamp(s, declared_tz)


def _alarm_id(client_id: str, job: str, alarm: str, raised: datetime) -> str:
    """36 characters: "imp:" + 32 hex. Hashing the client's id keeps two real
    alarms with the same job, type and second apart; without one the key is
    job + type + raised time."""
    key = client_id if client_id else f"{job}|{alarm}|{raised.isoformat()}"
    return "imp:" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _column(header: set[str], canonical: str) -> Optional[str]:
    return next((a for a in _ALIASES[canonical] if a in header), None)


def _reject(rep: AlarmImportReport, reason: str) -> AlarmImportReport:
    rep.status, rep.reject_reason = REJECTED, reason
    return rep


def _finalise(session: Session, audit: RunImportRow, rep: AlarmImportReport,
              issues: Counter) -> None:
    audit.encoding = rep.encoding
    audit.window_start, audit.window_end = rep.window_start, rep.window_end
    audit.n_rows_read, audit.n_rows_loaded = rep.n_rows_read, rep.n_rows_loaded
    audit.n_rows_skipped, audit.n_rows_duplicate = rep.n_rows_skipped, rep.n_rows_duplicate
    audit.n_rows_unknown_job, audit.n_jobs = rep.n_rows_unknown_job, rep.n_jobs
    audit.status = rep.status
    audit.issues_json = json.dumps({
        "counts": dict(issues), "unknown_job_samples": rep.unknown_job_samples,
        "reject_reason": rep.reject_reason,
    })
    session.commit()


def ingest_alarm_history_stream(
    session: Session,
    fh: BinaryIO,
    path_label: str = "alarms",
    *,
    intcodes_text: Optional[str] = None,
    state_map: Optional[Mapping[int, str]] = None,
    declared_timezone: Optional[str] = None,
    on_conflict: str = "skip",
) -> AlarmImportReport:
    """Load one ``ujo_alarm`` export from *fh* with ``source="imported"``.

    Every call leaves one audit row (``RunImportRow``, ``kind="alarms"``),
    including a rejected one. ``state_map`` overrides ``intcodes_text`` for
    state numbers. ``on_conflict="replace"`` lets a corrected re-export update
    alarms already loaded; the default skips them. See the module docstring
    for the contract.
    """
    _serialise_history_imports(session)
    rep = AlarmImportReport()
    issues: Counter = Counter()

    audit = RunImportRow(path=path_label, status="IN_PROGRESS", kind="alarms",
                         declared_timezone=declared_timezone)
    session.add(audit)
    session.flush()
    rep.import_id = audit.import_id

    def done() -> AlarmImportReport:
        rep.issue_codes = dict(issues)
        _finalise(session, audit, rep, issues)
        return rep

    bad_tz = _check_timezone_resolvable(declared_timezone)
    if bad_tz:
        _reject(rep, bad_tz)
        return done()

    names: Optional[dict[int, str]] = None
    states: dict[int, str] = {}
    if intcodes_text:
        a, st = parse_intcodes(intcodes_text)
        if a:
            names = {**BROADCOM_ALARM_CODES, **a}
        states.update(st)
    if state_map:
        states.update(state_map)

    raw_bytes = fh.read()
    audit.sha256 = hashlib.sha256(raw_bytes).hexdigest()
    audit.size_bytes = len(raw_bytes)
    text, rep.encoding, _ = decode_bytes(raw_bytes)
    rep.format, rows = _rows(text)
    if not rows:
        _reject(rep, "file is empty")
        return done()

    header = {str(k).strip().lower() for k in rows[0] if k is not None}
    missing = [c for c in _REQUIRED if _column(header, c) is None]
    if missing and "__bad__" not in rows[0]:
        _reject(rep, "header is missing required column(s): "
                + ", ".join("/".join(_ALIASES[m]) for m in missing)
                + f"; found: {', '.join(sorted(header))}")
        return done()
    col = {c: _column(header, c) for c in _ALIASES}
    if col["state"] is None and col["cleared_at"] is None:
        _reject(rep, "the file has neither a state column (status/state) nor a "
                "handled-time column (cleared_at/state_time), so open alarms "
                "cannot be told from handled ones; add one rather than guess")
        return done()
    if header & set(_DROPPED):
        issues["client_text_dropped"] = 1

    known_jobs = set(session.execute(select(JobRow.job_name)).scalars())
    now = utcnow()
    parsed: list[dict] = []
    unresolved: Counter = Counter()
    unknown_samples: dict[str, None] = {}

    for raw in rows:
        rep.n_rows_read += 1
        row = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}
        if "__bad__" in row:
            issues["bad_json"] += 1
            rep.n_rows_skipped += 1
            continue

        def get(name: str) -> str:
            c = col[name]
            return str(row.get(c) if c and row.get(c) is not None else "").strip()

        job = get("job_name")
        atype = canonical_alarm_type(get("alarm_type"), names)
        raised, code = _timestamp(get("raised_at"), declared_timezone)
        if code == "naive_no_tz":
            _reject(rep, _NAIVE_REASON)
            return done()
        if not job or atype is None or raised is None:
            issues[code or "missing_field"] += 1
            rep.n_rows_skipped += 1
            continue
        if raised > now + _FUTURE_SLACK:
            issues["future_timestamp"] += 1
            rep.n_rows_skipped += 1
            continue
        cleared, code = _timestamp(get("cleared_at"), declared_timezone)
        if code == "naive_no_tz":
            _reject(rep, _NAIVE_REASON)
            return done()
        if code:
            issues[code] += 1
            rep.n_rows_skipped += 1
            continue
        if cleared is not None and cleared < raised:
            issues["cleared_before_raised"] += 1
            rep.n_rows_skipped += 1
            continue

        st = get("state")
        if st:
            name = states.get(int(st)) if st.isdigit() else st.upper()
            if name is None or name not in _OPEN_STATES | _HANDLED_STATES:
                unresolved[st if name is None else f"{st}={name}"] += 1
                continue
            is_open = name in _OPEN_STATES
        else:
            is_open = cleared is None
        if not is_open and cleared is None:
            # Handled, but the file does not say when.
            issues["handled_time_missing"] += 1
            cleared = raised
        if is_open:
            cleared = None

        if job not in known_jobs:
            rep.n_rows_unknown_job += 1
            if len(unknown_samples) < _UNKNOWN_SAMPLES:
                unknown_samples[job] = None
            continue

        parsed.append(dict(
            alarm_id=_alarm_id(get("alarm_id"), job, atype, raised),
            job_name=job, run_id=None, alarm_type=atype,
            message=f"Imported {atype}", job_status_at_raise=None,
            raised_at=raised, cleared_at=cleared,
            cleared_by=None if cleared is None else _IMPORTED_BY,
            notified=False, source="imported", import_id=audit.import_id,
        ))

    if unresolved:
        shown = ", ".join(f"{v!r} ({n} row(s))" for v, n in unresolved.most_common(10))
        _reject(rep, "alarm state(s) could not be resolved: " + shown
                + ". Supply the client's ujo_intcodes export or a state map "
                "(e.g. 1=OPEN,3=CLOSED); states are never guessed")
        rep.n_rows_skipped = rep.n_rows_read - rep.n_rows_unknown_job
        return done()

    rep.unknown_job_samples = list(unknown_samples)
    _insert(session, parsed, rep, on_conflict)

    jobs = {r["job_name"] for r in parsed}
    rep.n_jobs = len(jobs)
    rep.n_open = sum(1 for r in parsed if r["cleared_at"] is None)
    if parsed:
        rep.window_start = min(r["raised_at"] for r in parsed)
        rep.window_end = max(r["raised_at"] for r in parsed)
    if jobs:
        with_runs = set(session.execute(
            select(JobRunRow.job_name).where(JobRunRow.source == "imported",
                                             JobRunRow.job_name.in_(jobs)).distinct()
        ).scalars())
        if jobs - with_runs:
            issues["alarms_without_run_history"] = len(jobs - with_runs)
    if rep.n_rows_skipped or rep.n_rows_unknown_job or issues:
        rep.status = WARN
    return done()


def _insert(session: Session, parsed: list[dict], rep: AlarmImportReport,
            on_conflict: str = "skip") -> None:
    """Idempotent bulk insert in batches sized by the value budget."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    ins = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    for i in range(0, len(parsed), _BATCH_ROWS):
        batch = parsed[i:i + _BATCH_ROWS]
        stmt = ins(AlarmRow).values(batch)
        if on_conflict == "replace":
            stmt = stmt.on_conflict_do_update(
                index_elements=["alarm_id"],
                set_={c: stmt.excluded[c] for c in ("cleared_at", "cleared_by", "import_id")},
                where=AlarmRow.source == "imported")
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=["alarm_id"])
        got = len(session.execute(stmt.returning(AlarmRow.alarm_id)).fetchall())
        rep.n_rows_loaded += got
        rep.n_rows_duplicate += len(batch) - got
