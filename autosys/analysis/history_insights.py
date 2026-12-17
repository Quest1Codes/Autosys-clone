"""
History-backed insights for the assessment report.

Size, effort, gap tags and the migration signals are properties of the job
*definitions* and deliberately do not move when run history is imported (see
complexity.py). This module is where history is allowed to say something
extra, as separate findings next to those numbers, never inside them:

* **Dormancy** -- jobs with no runs in the imported window, judged against
  how often the job's own schedule says it should run. Retention differs by
  client, so there is no fixed cut-off: the window is read from the data, and
  a job only counts as ``likely_dormant`` when the window covers at least
  ``DORMANCY_INTERVAL_MULTIPLE`` of its expected intervals. A monthly job
  against a 30-day export is ``inconclusive``, never flagged.
* **Effort if confirmed** -- the raw hours of the likely-dormant jobs, as a
  separate figure; the base effort is untouched.
* **Always-failing jobs**, **long-running jobs**, **most frequent jobs** and
  **schedule vs reality** mismatches.
* An **evidence summary** that states how much history the findings rest on.

Real evidence only: ``("imported",)`` on a dry-run server (its own "live"
runs are stub dispatches), ``("imported", "live")`` in real mode -- the same
rule workload_profile uses. Simulated history is never used.

Framework-free apart from the SQLAlchemy session, like the rest of analysis/.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from autosys.analysis.cleanup_candidates import (
    has_retirement_language, is_test_or_dummy_named,
)
from autosys.analysis.operational_risk import _chunked
from autosys.alarm_types import autosys_name
from autosys.db.schema import AlarmRow, JobRow, JobRunRow
from autosys.models.enums import JobStatus

# A job with no runs is only called dormant when the window covers at least
# this many of its expected run intervals. Two means "it should have run at
# least twice and did not".
DORMANCY_INTERVAL_MULTIPLE = 2

# An export that covers only a small slice of the estate says little about
# the jobs it leaves out (it may be one application's export). Below this
# share of non-BOX jobs having any run, absence is not evidence.
MIN_ESTATE_HISTORY_SHARE = 0.20

# Same bar operational_risk uses for "always fails": two or more runs, every
# one a failure, needs no statistical backing.
ALWAYS_FAILING_MIN_RUNS = 2

# A scheduled job that ran less than this fraction of its expected runs.
UNDERRUN_RATIO = 0.5
# ... and only when the window should have held at least this many runs.
UNDERRUN_MIN_EXPECTED = 4

TOP_N = 10
LIST_CAP = 200

STATE_ACTIVE = "active"
STATE_LIKELY_DORMANT = "likely_dormant"
STATE_INCONCLUSIVE = "inconclusive"
STATE_CANNOT_JUDGE = "cannot_judge"
STATES = (STATE_ACTIVE, STATE_LIKELY_DORMANT, STATE_INCONCLUSIVE, STATE_CANNOT_JUDGE)

_DAY_INDEX = {"mo": 0, "tu": 1, "we": 2, "th": 3, "fr": 4, "sa": 5, "su": 6}
_NO_RUN_TYPES = ("BOX",)


# ---------------------------------------------------------------------------
# Schedule -> expected interval
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Schedule:
    """What a job's own attributes say about when it runs.

    ``max_gap_days`` is the longest gap between two scheduled days (1 for
    daily, 3 for Mon-Fri because of the weekend, 7 for one day a week), the
    conservative figure to judge absence against. ``runs_per_day`` is the
    expected run count on a scheduled day, or None when it cannot be known.
    ``days_per_week`` is how many weekdays are scheduled.
    """
    max_gap_days:  Optional[float] = None
    runs_per_day:  Optional[float] = None
    days_per_week: Optional[int] = None
    reason:        str = ""        # why max_gap_days is None


def _csv(value: Optional[str]) -> list[str]:
    return [t.strip().strip('"').lower() for t in (value or "").split(",") if t.strip()]


def own_schedule(row: JobRow) -> Schedule:
    """Interpret *row*'s own scheduling attributes (not inherited ones).

    Mirrors scheduler/time_trigger.py: ``days_of_week`` empty or ``all`` means
    every day. Calendars override days, and a calendar's dates are not read
    here, so a calendar-driven job has no judgeable interval.
    """
    if not row.date_conditions:
        return Schedule(reason="no time schedule")
    if row.run_calendar or row.exclude_calendar:
        return Schedule(reason="calendar-driven")
    times = _csv(row.start_times)
    mins = _csv(row.start_mins)
    if not times and not mins:
        return Schedule(reason="no start time")

    days = _csv(row.days_of_week)
    if not days or "all" in days:
        idx = set(range(7))
    else:
        idx = {_DAY_INDEX[d] for d in days if d in _DAY_INDEX}
        if not idx:
            return Schedule(reason="unreadable days_of_week")

    ordered = sorted(idx)
    gaps = [(ordered[(i + 1) % len(ordered)] - d) % 7 or 7 for i, d in enumerate(ordered)]
    per_day = float(len(times) if times else 24 * len(mins))
    return Schedule(max_gap_days=float(max(gaps)), runs_per_day=per_day, days_per_week=len(idx))


def effective_interval(
    row: JobRow, by_name: dict[str, JobRow], schedules: dict[str, Schedule],
) -> tuple[Optional[float], str]:
    """Longest expected gap in days for *row*, using its own schedule or else
    the nearest scheduled enclosing BOX. ``(None, reason)`` when neither
    gives one -- e.g. a job that only fires on a condition."""
    seen: set[str] = set()
    cur: Optional[JobRow] = row
    own_reason = ""
    while cur is not None and cur.job_name not in seen:
        seen.add(cur.job_name)
        sched = schedules.get(cur.job_name)
        if sched is None:
            sched = schedules[cur.job_name] = own_schedule(cur)
        if sched.max_gap_days is not None:
            return sched.max_gap_days, ""
        if cur is row:
            own_reason = sched.reason
        # A condition means "runs after something else"; the box schedule
        # then only bounds it, so keep climbing but remember why.
        cur = by_name.get(cur.box_name) if cur.box_name else None
    if row.condition and row.condition.strip():
        return None, "triggered by a condition"
    return None, own_reason or "no schedule"


# ---------------------------------------------------------------------------
# History aggregation
# ---------------------------------------------------------------------------

@dataclass
class JobHistory:
    runs:         int = 0
    failures:     int = 0
    first_run:    Optional[datetime] = None
    last_run:     Optional[datetime] = None
    avg_secs:     Optional[float] = None
    max_secs:     Optional[int] = None


def real_sources(dry_run: bool) -> tuple[str, ...]:
    return ("imported",) if dry_run else ("imported", "live")


def fetch_job_history(
    session: Session, job_names: list[str], sources: tuple[str, ...],
) -> dict[str, JobHistory]:
    """One grouped query per chunk of names; jobs without runs are absent."""
    out: dict[str, JobHistory] = {}
    fail = JobStatus.FAILURE.value
    for chunk in _chunked(job_names):
        stmt = (
            select(
                JobRunRow.job_name,
                func.count(),
                func.sum(case((JobRunRow.status == fail, 1), else_=0)),
                func.min(JobRunRow.start_time),
                func.max(JobRunRow.start_time),
                func.avg(JobRunRow.duration_secs),
                func.max(JobRunRow.duration_secs),
            )
            .where(JobRunRow.job_name.in_(chunk), JobRunRow.source.in_(sources))
            .group_by(JobRunRow.job_name)
        )
        for name, n, f, first, last, avg, mx in session.execute(stmt):
            out[name] = JobHistory(
                runs=n or 0, failures=int(f or 0), first_run=first, last_run=last,
                avg_secs=float(avg) if avg is not None else None,
                max_secs=int(mx) if mx is not None else None,
            )
    return out


def history_window(session: Session, sources: tuple[str, ...]) -> tuple[Optional[datetime], Optional[datetime]]:
    """Estate-wide first and last run start in the real sources."""
    first, last = session.execute(
        select(func.min(JobRunRow.start_time), func.max(JobRunRow.start_time))
        .where(JobRunRow.source.in_(sources), JobRunRow.start_time.is_not(None))
    ).one()
    return first, last


def _days_between(first: datetime, last: datetime) -> int:
    """Calendar days the window touches, inclusive (a single day is 1)."""
    return (last.date() - first.date()).days + 1


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass
class JobFacts:
    """Per-job fields merged into each AssessmentJobRecord."""
    run_count:         int = 0
    runs_per_day:      Optional[float] = None
    observed_cadence:  str = ""
    avg_run_minutes:   Optional[float] = None
    dormancy_state:    str = ""
    dormancy_reason:   str = ""
    dormancy_confidence: str = ""
    always_failing:    bool = False
    alarm_count:       int = 0
    active_alarms:     int = 0
    # "listed" (alarms on file for this job), "none_listed" (alarm history was
    # imported and has none for it, which is not proof none ever happened: it
    # holds only inside the alarm window and only if the export covers every
    # job), or "not_imported".
    alarm_history:     str = ""
    alarm_types:       dict = field(default_factory=dict)
    last_alarm_at:     Optional[datetime] = None
    oldest_open_alarm_at: Optional[datetime] = None
    alarms_per_100_runs: Optional[float] = None


@dataclass
class HistoryInsights:
    available:     bool = False
    reason:        str = ""
    sources:       list[str] = field(default_factory=list)
    window_start:  Optional[datetime] = None
    window_end:    Optional[datetime] = None
    window_days:   int = 0
    evidence:      dict = field(default_factory=dict)
    dormancy:      dict = field(default_factory=dict)
    always_failing: list[dict] = field(default_factory=list)
    always_failing_count: int = 0
    long_running:  list[dict] = field(default_factory=list)
    most_frequent: list[dict] = field(default_factory=list)
    schedule_mismatches: list[dict] = field(default_factory=list)
    schedule_mismatch_count: int = 0
    alarms:        dict = field(default_factory=dict)
    job_facts:     dict[str, JobFacts] = field(default_factory=dict)

    def as_dict(self) -> dict:
        """JSON-able body of the report's ``history_insights`` block
        (per-job facts travel on the job records, not here)."""
        return {
            "available": self.available, "reason": self.reason,
            "sources": self.sources,
            "window_start": self.window_start, "window_end": self.window_end,
            "window_days": self.window_days,
            "evidence": self.evidence, "dormancy": self.dormancy,
            "always_failing": self.always_failing,
            "always_failing_count": self.always_failing_count,
            "long_running": self.long_running, "most_frequent": self.most_frequent,
            "schedule_mismatches": self.schedule_mismatches,
            "schedule_mismatch_count": self.schedule_mismatch_count,
            "alarms": self.alarms,
        }


@dataclass
class AlarmSummary:
    """Real alarms, grouped, from one query: per job, per type, and the window."""
    per_job:       dict[str, tuple[int, int]] = field(default_factory=dict)    # (alarms, still_open)
    per_job_type:  dict[str, dict[str, int]] = field(default_factory=dict)
    by_type:       list[tuple[str, int]] = field(default_factory=list)         # most frequent first
    jobs_by_type:  dict[str, set] = field(default_factory=dict)
    last_by_job:   dict[str, datetime] = field(default_factory=dict)
    oldest_open_by_job: dict[str, datetime] = field(default_factory=dict)
    first:         Optional[datetime] = None
    last:          Optional[datetime] = None


# The JIL attribute that switches each alert on, per canonical alarm type. An
# alert that is configured is one the migration has to reproduce; whether it
# ever fired in the window is what the alarm history adds.
_ALERT_CONFIG: dict[str, tuple[str, Callable[[JobRow], bool]]] = {
    "ALARM_IF_FAIL":       ("alarm_if_fail",       lambda r: bool(r.alarm_if_fail)),
    "ALARM_IF_TERMINATED": ("alarm_if_terminated", lambda r: bool(r.alarm_if_terminated)),
    "MAX_RUN_ALARM":       ("max_run_alarm",       lambda r: bool(r.max_run_alarm)),
    "MIN_RUN_ALARM":       ("min_run_alarm",       lambda r: bool(r.min_run_alarm)),
    "MUST_START_ALARM":    ("must_start_times",    lambda r: bool((r.must_start_times or "").strip())),
    "MUST_COMPLETE_ALARM": ("must_complete_times", lambda r: bool((r.must_complete_times or "").strip())),
    "MAX_RETRYS":          ("n_retrys",            lambda r: (r.n_retrys or 0) > 0),
}


def fetch_alarm_summary(session: Session, sources: tuple[str, ...]) -> AlarmSummary:
    """Group the alarms from *sources* by job and type -- real alarms only (the
    same provenance rule as runs)."""
    open_ = case((AlarmRow.cleared_at.is_(None), 1), else_=0)
    oldest = func.min(case((AlarmRow.cleared_at.is_(None), AlarmRow.raised_at), else_=None))
    out = AlarmSummary()
    type_totals: dict[str, int] = {}
    for job, kind, n, still_open, last, first_open in session.execute(
        select(AlarmRow.job_name, AlarmRow.alarm_type, func.count(), func.sum(open_),
               func.max(AlarmRow.raised_at), oldest)
        .where(AlarmRow.source.in_(sources))
        .group_by(AlarmRow.job_name, AlarmRow.alarm_type)
    ):
        n, still_open = n or 0, int(still_open or 0)
        total, opened = out.per_job.get(job, (0, 0))
        out.per_job[job] = (total + n, opened + still_open)
        out.per_job_type.setdefault(job, {})[kind] = n
        out.jobs_by_type.setdefault(kind, set()).add(job)
        type_totals[kind] = type_totals.get(kind, 0) + n
        if job not in out.last_by_job or last > out.last_by_job[job]:
            out.last_by_job[job] = last
        if first_open is not None and (job not in out.oldest_open_by_job
                                       or first_open < out.oldest_open_by_job[job]):
            out.oldest_open_by_job[job] = first_open
    out.by_type = sorted(type_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    out.first, out.last = session.execute(
        select(func.min(AlarmRow.raised_at), func.max(AlarmRow.raised_at))
        .where(AlarmRow.source.in_(sources))).one()
    return out


def _configured_vs_fired(rows: list[JobRow], summ: AlarmSummary) -> list[dict]:
    """Per alarm type: how many jobs have the alert configured in the JIL, how
    many of those fired in the window, and how many never did. An alert that
    never fired is untested by this history, not proven safe."""
    out = []
    for kind, (attr, is_on) in _ALERT_CONFIG.items():
        configured = {r.job_name for r in rows if is_on(r)}
        fired = summ.jobs_by_type.get(kind, set())
        if not configured and not fired:
            continue
        out.append({
            "alarm_type": kind, "autosys_name": autosys_name(kind), "jil_attribute": attr,
            "configured_jobs": len(configured),
            "fired_jobs": len(fired & configured),
            "never_fired_jobs": len(configured - fired),
            "fired_without_config_jobs": len(fired - configured),
            "fired_count": sum(summ.per_job_type.get(j, {}).get(kind, 0) for j in fired),
        })
    return out


def _alarm_block(session: Session, sources: tuple[str, ...],
                 rows: list[JobRow]) -> tuple[dict, AlarmSummary]:
    summ = fetch_alarm_summary(session, sources)
    if not summ.per_job:
        return ({"available": False,
                 "reason": "no alarm history imported: import the client's ujo_alarm export "
                           "(autosys history import-alarms) so risk can count alarms",
                 }, summ)
    total = sum(n for n, _ in summ.per_job.values())
    open_total = sum(o for _, o in summ.per_job.values())
    noisiest = sorted(summ.per_job.items(), key=lambda kv: (-kv[1][0], kv[0]))[:TOP_N]
    open_rows = session.execute(
        select(AlarmRow.job_name, AlarmRow.alarm_type, AlarmRow.raised_at)
        .where(AlarmRow.source.in_(sources), AlarmRow.cleared_at.is_(None))
        .order_by(AlarmRow.raised_at).limit(50)).all()
    return ({
        "available": True, "reason": "",
        "total": total, "open": open_total, "jobs_with_alarms": len(summ.per_job),
        "first_alarm": summ.first, "last_alarm": summ.last,
        "window_days": _days_between(summ.first, summ.last) if summ.first and summ.last else 0,
        "by_type": [{"alarm_type": t, "autosys_name": autosys_name(t), "count": n,
                     "jobs": len(summ.jobs_by_type.get(t, ()))}
                    for t, n in summ.by_type[:TOP_N]],
        "configured_vs_fired": _configured_vs_fired(rows, summ),
        "noisiest_jobs": [{"job_name": j, "alarms": n, "open": o} for j, (n, o) in noisiest],
        "oldest_open": [{"job_name": j, "alarm_type": t, "raised_at": r} for j, t, r in open_rows],
    }, summ)


def _cadence(runs_per_day: float) -> str:
    if runs_per_day >= 1.5:
        return "multiple per day"
    if runs_per_day >= 0.8:
        return "daily"
    if runs_per_day >= 0.1:
        return "weekly"
    return "monthly or rarer"


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------

def compute_history_insights(
    session: Session,
    rows: list[JobRow],
    results: list,                 # list[JobAssessment]; typed loosely: no import cycle
    *,
    dry_run: bool,
    coverage: Optional[dict] = None,
) -> HistoryInsights:
    """Build the insights for *results* (the jobs the report covers).

    *rows* is the whole estate: box membership and inherited schedules need
    jobs outside a box-filtered report. *coverage* is the report's coverage
    block as a dict, used only for the evidence headline.
    """
    sources = real_sources(dry_run)
    out = HistoryInsights(sources=list(sources))
    if not rows:
        out.reason = "no jobs"
        return out
    out.alarms, alarm_summ = _alarm_block(session, sources, rows)

    first, last = history_window(session, sources)
    if first is None or last is None:
        out.reason = ("no real run history: import the client's AutoSys run-history export "
                      "to unlock dormancy, failure, duration and frequency findings")
        out.evidence = _evidence(out, coverage, None, 0, 0)
        return out

    by_name = {r.job_name: r for r in rows}
    leaf_names = [r.job_name for r in rows if (r.job_type or "").upper() not in _NO_RUN_TYPES]
    hist = fetch_job_history(session, leaf_names, sources)

    out.available = True
    out.window_start, out.window_end = first, last
    out.window_days = _days_between(first, last)

    ran = sum(1 for n in leaf_names if n in hist)
    share = ran / len(leaf_names) if leaf_names else 0.0
    thin_export = share < MIN_ESTATE_HISTORY_SHARE

    schedules: dict[str, Schedule] = {}
    state: dict[str, tuple[str, str, str]] = {}      # name -> (state, reason, confidence)

    for r in rows:
        if (r.job_type or "").upper() in _NO_RUN_TYPES:
            continue
        name = r.job_name
        if name in hist:
            state[name] = (STATE_ACTIVE, f"{hist[name].runs} run(s) in the window", "")
            continue
        interval, why = effective_interval(r, by_name, schedules)
        if interval is None:
            state[name] = (STATE_CANNOT_JUDGE, f"no runs, but absence proves little: {why}", "")
        elif thin_export:
            state[name] = (STATE_INCONCLUSIVE,
                           f"no runs, but the export covers only {share:.0%} of jobs, so it may "
                           "not include this one", "")
        elif out.window_days < DORMANCY_INTERVAL_MULTIPLE * interval:
            state[name] = (STATE_INCONCLUSIVE,
                           f"no runs, but a {out.window_days}-day window is shorter than "
                           f"{DORMANCY_INTERVAL_MULTIPLE} x its {interval:g}-day schedule gap", "")
        else:
            flagged = is_test_or_dummy_named(name) or has_retirement_language(r.description)
            strong = flagged or out.window_days >= 4 * interval
            state[name] = (STATE_LIKELY_DORMANT,
                           f"no runs in {out.window_days} days against a {interval:g}-day schedule gap"
                           + ("; name or description also says test/retired" if flagged else ""),
                           "high" if strong else "medium")

    _roll_up_boxes(rows, by_name, state)

    # --- per-job facts + the ranked lists -------------------------------
    days = max(out.window_days, 1)
    in_scope = {a.job_name: a for a in results}
    facts: dict[str, JobFacts] = {}
    failing: list[dict] = []
    longest: list[dict] = []
    busiest: list[dict] = []
    mismatches: list[dict] = []

    for name, a in in_scope.items():
        f = JobFacts()
        f.alarm_count, f.active_alarms = alarm_summ.per_job.get(name, (0, 0))
        f.alarm_history = ("not_imported" if not out.alarms.get("available")
                           else "listed" if f.alarm_count else "none_listed")
        f.alarm_types = dict(alarm_summ.per_job_type.get(name, {}))
        f.last_alarm_at = alarm_summ.last_by_job.get(name)
        f.oldest_open_alarm_at = alarm_summ.oldest_open_by_job.get(name)
        st = state.get(name)
        if st:
            f.dormancy_state, f.dormancy_reason, f.dormancy_confidence = st
        h = hist.get(name)
        if h:
            f.run_count = h.runs
            f.runs_per_day = round(h.runs / days, 4)
            f.observed_cadence = _cadence(h.runs / days)
            if h.avg_secs is not None:
                f.avg_run_minutes = round(h.avg_secs / 60, 2)
            f.always_failing = h.runs >= ALWAYS_FAILING_MIN_RUNS and h.failures == h.runs
            if f.alarm_history == "listed":
                # Informational only: the risk score does not use an alarm rate.
                f.alarms_per_100_runs = round(100 * f.alarm_count / h.runs, 1)
            if f.always_failing:
                failing.append({"job_name": name, "runs": h.runs, "failures": h.failures,
                                "risk": a.risk, "box_name": a.box_name})
            if h.avg_secs is not None:
                longest.append({"job_name": name, "runs": h.runs,
                                "avg_minutes": round(h.avg_secs / 60, 2),
                                "max_minutes": round((h.max_secs or h.avg_secs) / 60, 2)})
            busiest.append({"job_name": name, "runs": h.runs,
                            "runs_per_day": round(h.runs / days, 2)})
            mm = _mismatch(by_name.get(name), h, days, schedules)
            if mm:
                mismatches.append({"job_name": name, **mm})
        facts[name] = f

    failing.sort(key=lambda d: (-d["runs"], d["job_name"]))
    longest.sort(key=lambda d: (-d["avg_minutes"], d["job_name"]))
    busiest.sort(key=lambda d: (-d["runs"], d["job_name"]))
    mismatches.sort(key=lambda d: d["job_name"])
    out.always_failing_count = len(failing)
    out.always_failing = failing[:LIST_CAP]
    out.long_running = longest[:TOP_N]
    out.most_frequent = busiest[:TOP_N]
    out.schedule_mismatch_count = len(mismatches)
    out.schedule_mismatches = mismatches[:LIST_CAP]
    out.job_facts = facts

    out.dormancy = _dormancy_block(in_scope, facts, by_name, share, thin_export)
    out.evidence = _evidence(out, coverage, share, ran, len(leaf_names))
    return out


def _roll_up_boxes(rows: list[JobRow], by_name: dict[str, JobRow],
                   state: dict[str, tuple[str, str, str]]) -> None:
    """A BOX has no runs of its own: active if anything under it is, likely
    dormant only if everything under it is, otherwise as unsure as its
    least certain child. Deepest boxes first so nested boxes roll up in order."""
    children: dict[str, list[str]] = {}
    for r in rows:
        if r.box_name:
            children.setdefault(r.box_name, []).append(r.job_name)

    def depth(n: str) -> int:
        d, seen, cur = 0, set(), by_name.get(n)
        while cur is not None and cur.box_name and cur.job_name not in seen:
            seen.add(cur.job_name)
            d += 1
            cur = by_name.get(cur.box_name)
        return d

    boxes = [r.job_name for r in rows if (r.job_type or "").upper() in _NO_RUN_TYPES]
    for name in sorted(boxes, key=depth, reverse=True):
        kids = [state[c] for c in children.get(name, []) if c in state]
        if not kids:
            state[name] = (STATE_CANNOT_JUDGE, "empty box", "")
            continue
        kinds = {k[0] for k in kids}
        if STATE_ACTIVE in kinds:
            state[name] = (STATE_ACTIVE, "at least one job inside it ran", "")
        elif kinds == {STATE_LIKELY_DORMANT}:
            conf = "high" if all(k[2] == "high" for k in kids) else "medium"
            state[name] = (STATE_LIKELY_DORMANT, f"all {len(kids)} job(s) inside it show no runs", conf)
        elif STATE_INCONCLUSIVE in kinds:
            state[name] = (STATE_INCONCLUSIVE, "some jobs inside it cannot be judged from this window", "")
        else:
            state[name] = (STATE_CANNOT_JUDGE, "no schedule to judge the jobs inside it", "")


def _mismatch(row: Optional[JobRow], h: JobHistory, days: int,
              schedules: dict[str, Schedule]) -> Optional[dict]:
    """Compare a job's own schedule with what actually ran.

    Two cases only, both clear-cut: a scheduled job that ran well under its
    expected count, and a job with no schedule, box or condition at all that
    ran anyway (so something outside the JIL starts it).
    """
    if row is None or (row.job_type or "").upper() in _NO_RUN_TYPES:
        return None
    sched = schedules.get(row.job_name) or own_schedule(row)
    if sched.max_gap_days is not None and sched.runs_per_day and sched.days_per_week:
        expected = sched.runs_per_day * sched.days_per_week / 7 * days
        if expected >= UNDERRUN_MIN_EXPECTED and h.runs < UNDERRUN_RATIO * expected:
            return {"kind": "ran_less_than_scheduled", "runs": h.runs,
                    "expected_runs": round(expected, 1),
                    "detail": f"ran {h.runs} time(s); its schedule implies about {expected:.0f} "
                              f"in {days} days"}
        return None
    no_trigger = (not row.date_conditions and not row.box_name
                  and not (row.condition and row.condition.strip()))
    if no_trigger and (row.job_type or "").upper() != "FILEWATCH":
        return {"kind": "ran_without_trigger", "runs": h.runs, "expected_runs": 0,
                "detail": f"{h.runs} run(s) but no schedule, box or condition in the JIL; "
                          "started manually or by an external system"}
    return None


def _dormancy_block(in_scope: dict, facts: dict[str, JobFacts], by_name: dict[str, JobRow],
                    share: float, thin_export: bool) -> dict:
    counts = {s: 0 for s in STATES}
    dormant: list[dict] = []
    saved_h = 0
    raw_h = 0
    confirmed_by_name = 0
    name_flagged_active: list[dict] = []
    for name, a in in_scope.items():
        raw_h += a.effort_h
        f = facts[name]
        if f.dormancy_state in counts:
            counts[f.dormancy_state] += 1
        row = by_name.get(name)
        flagged = bool(row) and (is_test_or_dummy_named(name) or has_retirement_language(row.description))
        if f.dormancy_state == STATE_LIKELY_DORMANT:
            saved_h += a.effort_h
            if flagged:
                confirmed_by_name += 1
            dormant.append({"job_name": name, "job_type": a.job_type, "effort_h": a.effort_h,
                            "confidence": f.dormancy_confidence, "reason": f.dormancy_reason,
                            "flagged_by_name": flagged})
        elif f.dormancy_state == STATE_ACTIVE and flagged:
            name_flagged_active.append({"job_name": name, "runs": f.run_count})
    dormant.sort(key=lambda d: (-d["effort_h"], d["job_name"]))
    return {
        "counts": counts,
        "likely_dormant": dormant[:LIST_CAP],
        "likely_dormant_count": counts[STATE_LIKELY_DORMANT],
        "confirmed_by_name_count": confirmed_by_name,
        "name_flagged_but_active": name_flagged_active[:LIST_CAP],
        "name_flagged_but_active_count": len(name_flagged_active),
        "effort_if_confirmed_h": saved_h,
        "effort_if_confirmed_pct": round(saved_h / raw_h, 4) if raw_h else 0.0,
        "history_share_of_jobs": round(share, 4),
        "note": ("Raw effort hours of the likely-dormant jobs, if the client confirms they can be "
                 "dropped. The report's size and effort figures are NOT reduced by this."
                 + (" The export covers too little of the estate to judge absence, so nothing is "
                    "flagged." if thin_export else "")),
    }


def _evidence(out: HistoryInsights, coverage: Optional[dict], share: Optional[float],
              ran: int, leaves: int) -> dict:
    """Headline of what the findings rest on, for the top of the report."""
    c = coverage or {}
    if not out.available:
        return {"headline": "No real run history imported; risk is simulated or missing and "
                            "no history findings are available.",
                "window_days": 0, "jobs_with_runs": 0}
    judged = out.dormancy.get("counts", {})
    bits = [f"History covers {out.window_days} day(s) "
            f"({out.window_start:%Y-%m-%d} to {out.window_end:%Y-%m-%d})",
            f"{ran} of {leaves} non-BOX job(s) have runs"]
    if c:
        bits.append(f"{c.get('jobs_observed', 0)} scored from real evidence, "
                    f"{c.get('jobs_observed_insufficient', 0)} too thin to score, "
                    f"{c.get('jobs_simulated', 0)} simulated")
    al = out.alarms or {}
    if al.get("available"):
        bits.append(f"{al['total']} imported alarm(s) on {al['jobs_with_alarms']} job(s), "
                    f"{al['open']} still open")
    else:
        bits.append("no alarm history imported, so alarms are not part of any risk verdict")
    unsure = judged.get(STATE_INCONCLUSIVE, 0) + judged.get(STATE_CANNOT_JUDGE, 0)
    if unsure:
        bits.append(f"dormancy could not be judged for {unsure} job(s) (schedule longer than the "
                    "window, or no schedule to compare against)")
    return {
        "headline": "; ".join(bits) + ".",
        "window_days": out.window_days,
        "jobs_with_runs": ran, "non_box_jobs": leaves,
        "history_share_of_jobs": round(share, 4) if share is not None else None,
        "jobs_observed": c.get("jobs_observed", 0),
        "jobs_observed_insufficient": c.get("jobs_observed_insufficient", 0),
        "jobs_simulated": c.get("jobs_simulated", 0),
        "dormancy_not_judgeable": unsure,
    }
