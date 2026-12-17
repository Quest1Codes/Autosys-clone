"""
Job/Box complexity scoring — Phase 1 migration assessment.

Applies the T-shirt sizing model from docs/strategy-and-approach.md to score
every job definition and estimate migration effort.  Consumed by both the
`autosys analyze` CLI and the `/api/v1/assessment/report` REST endpoint so
the two never drift apart.

Complexity sizes (from docs/strategy-and-approach.md)
------------------------------------------------------
  XS  Simple command job, no dependencies.                      1-2 h per DAG
  S   Box with linear deps OR cmd with one simple condition.    2-4 h per DAG
  M   Calendar, time triggers, date_conditions, or file-watchers. 4-8 h per DAG
  L   look_back, virtual resources, complex conditions.         1-3 days per DAG
  XL  FTP jobs, cross-instance deps, deep BOX trees.             1+ week per DAG

Two rules keep the tiers honest about what they are measuring, both added
after the reference estate scored implausibly high (see score_job):

  * An attribute whose Airflow equivalent is a keyword argument is not a
    complexity signal, however operationally significant it is.
  * A dependency chain spanning N boxes is one design decision, so it is
    charged once - at the box the chain ends at - not N times.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from autosys.analysis.dependency_graph import (
    dependency_wave,
    fan_in_counts,
    upstream_closure,
)
from autosys.analysis.gap_analysis import GAP_CATALOGUE, compute_gap_tags
from autosys.analysis.operational_risk import RISK_LEVELS, RunStats, score_operational_risk
from autosys.db.schema import JobRow

# ---------------------------------------------------------------------------
# T-shirt size catalogue
# ---------------------------------------------------------------------------

SIZES = ("XS", "S", "M", "L", "XL")

# Effort in hours — mid-point of each range in the strategy doc
EFFORT_HOURS: dict[str, int] = {
    "XS": 2,    # 1-2 h
    "S":  4,    # 2-4 h
    "M":  8,    # 4-8 h
    "L":  24,   # 1-3 days  (1 day = 8 h)
    "XL": 60,   # 1+ week   (1.5 weeks x 5 days x 8 h)
}

SIZE_DESCRIPTIONS: dict[str, str] = {
    "XS": "Simple CMD, no deps",
    "S":  "Linear deps / simple BOX",
    "M":  "Calendar / time / file triggers",
    "L":  "look_back / resources / complex conditions",
    "XL": "FTP / cross-instance / re-engineering",
}

# Overhead percentages applied on top of raw job effort (strategy doc)
PLATFORM_OVERHEAD_PCT = 0.20
TESTING_OVERHEAD_PCT  = 0.30
PM_OVERHEAD_PCT       = 0.15
TRAINING_OVERHEAD_PCT = 0.10

# Standard AutoSys date/time built-ins — not counted as "business" global vars
_DT_BUILTINS: frozenset[str] = frozenset({
    "DATE", "YEAR", "MM", "DD", "TIME", "HH", "MIN",
    "ODATE", "OYEAR", "OMM", "ODD", "OTIME",
    "TIMESTAMP", "UNIX_TIMESTAMP",
})

# Dependency-chain depth thresholds (see dependency_graph.dependency_wave).
# A chain this deep can't be trivially parallelised into independent Airflow
# tasks, regardless of how many boolean operators its conditions use.
WAVE_DEPTH_L_THRESHOLD  = 4
WAVE_DEPTH_XL_THRESHOLD = 7


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass
class JobAssessment:
    job_name: str
    job_type: str
    box_name: str
    size:     str
    effort_h: int
    drivers:  str
    # Operational risk (FSM current state + JobRunRow/AlarmRow history) —
    # orthogonal to size/effort_h, see operational_risk.py. Defaults to
    # NO_DATA so existing positional-construction call sites (e.g. tests)
    # keep working when a caller doesn't supply run_stats.
    risk:         str = "NO_DATA"
    risk_drivers: str = ""
    # Where the risk verdict's run history came from: "observed" (real run
    # rows, enough of them -- this instance's own execution, source="live",
    # or a client's imported export, source="imported"; see
    # JobRunRow.source), "observed_insufficient" (real rows but below
    # operational_risk.MIN_OBSERVED_RUNS -- verdict is NO_DATA, no rate is
    # reported), "simulated" (scratch-DB dry run, see simulated_risk.py; see
    # also dev/task10-productionization/04-simulator-flaws.md F0 for why rows
    # with no provenance tag used to be mislabelled "observed") or "none"
    # (NO_DATA, no history of any kind). BOX jobs that inherit risk inherit
    # the source too.
    risk_source:  str = "none"
    # Cross-job blast radius — how many other jobs' conditions reference
    # this one (see dependency_graph.fan_in_counts).
    blast_radius: int = 0
    # Airflow gap tags — see gap_analysis.GAP_CATALOGUE.
    gap_tags:     str = ""
    # Dependency-chain depth (see dependency_graph.dependency_wave) — already
    # computed by build_report() to feed score_job()'s wave-depth signal, but
    # previously discarded after scoring. Exposed here so downstream analyses
    # (e.g. ai_token_estimate.py's pattern clustering) don't have to re-derive
    # it by regex-scraping the free-text `drivers` string.
    wave_depth:   int = 1
    # Migration signals from JIL structural analysis (A1-A10)
    machine:               str = ""
    machine_concentration: str = ""
    command_dialect:       str = ""
    box_nesting_depth:     int = 0
    has_cross_box_dep:     bool = False
    schedule_burst_count:  int = 0
    has_notifications:     bool = False
    has_hardcoded_logs:    bool = False
    timezone:              str = ""
    migration_signals:     str = ""


@dataclass
class AssessmentSummary:
    counts:      dict[str, int]
    hours:       dict[str, int]
    total_jobs:  int
    raw_hours:   int
    platform_h:  int
    testing_h:   int
    pm_h:        int
    training_h:  int
    total_h:     int
    total_days:  int
    risk_counts:          dict[str, int] = field(default_factory=dict)
    gap_severity_counts:  dict[str, int] = field(default_factory=dict)
    # Migration signal summary (A1-A10)
    machine_count:            int = 0
    cross_box_dep_count:      int = 0
    max_box_nesting:          int = 0
    max_schedule_burst:       int = 0
    notification_job_count:    int = 0
    hardcoded_log_job_count:  int = 0
    timezone_count:           int = 0
    dialect_counts:           dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Complexity scorer
# ---------------------------------------------------------------------------

def _count_condition_operators(condition: Optional[str]) -> int:
    """Return the total count of & and | operators in a condition string."""
    if not condition:
        return 0
    return condition.count("&") + condition.count("|")


def _has_look_back(condition: Optional[str]) -> bool:
    """Return True if condition contains a look_back arg: success(job,12)."""
    if not condition:
        return False
    return bool(re.search(r"\(\s*\w[\w_]+\s*,\s*\d+", condition))


def _business_globals(command: Optional[str]) -> list[str]:
    """Return %%VAR%% tokens in command that are not AutoSys date/time builtins."""
    if not command:
        return []
    all_vars = re.findall(r"%%([A-Z_][A-Z_0-9]*)%%", command)
    return [v for v in all_vars if v not in _DT_BUILTINS]


def score_job(
    row: JobRow,
    all_rows: dict[str, "JobRow"],
    wave_depth: int = 1,
    chain_interior: bool = False,
    child_counts: Optional[dict[str, int]] = None,
) -> tuple[str, list[str]]:
    """
    Assign a T-shirt size to *row* and return (size, [driver_strings]).

    Priority: XL -> L -> M -> S -> XS.

    *wave_depth* is the job's dependency-chain depth within its scope (see
    dependency_graph.dependency_wave), precomputed by build_report — a chain
    where success(a)->success(b)->success(c) runs deep can't be trivially
    parallelised into independent Airflow tasks, which the &/| operator count
    below can't see on its own.

    *chain_interior* says this row sits upstream of another row that is
    already being charged for the same chain (see
    dependency_graph.upstream_closure). Splitting a long chain into separate
    DAGs is one design decision covering the whole chain, so only the node the
    chain ends at carries the XL re-architecture driver; interior members drop
    to L, which is the coordinated-migration cost they genuinely still carry.
    Without this, a single N-box business flow manufactures N XL "projects" —
    on the reference estate that was 22 XL boxes standing for 4 real chains.

    *child_counts* is {box_name: number of jobs whose box_name is that box},
    counted over *all_rows*. build_report precomputes it once (task E6):
    counting here by scanning all_rows made every BOX cost a full pass over
    the estate, so the report was quadratic -- ~32s at 8K jobs, extrapolating
    to about an hour at 85K. When omitted it is counted the old way, so a
    one-off caller gets the same answer.
    """
    xl: list[str] = []
    l:  list[str] = []
    m:  list[str] = []
    s:  list[str] = []

    jt = (row.job_type or "CMD").upper()

    child_count = 0
    if jt == "BOX":
        child_count = (
            child_counts.get(row.job_name, 0) if child_counts is not None
            else sum(1 for r in all_rows.values() if r.box_name == row.job_name)
        )

    if wave_depth >= WAVE_DEPTH_XL_THRESHOLD and not chain_interior:
        xl.append(f"dependency chain depth={wave_depth} (chain terminal)")
    elif wave_depth >= WAVE_DEPTH_L_THRESHOLD:
        l.append(
            f"dependency chain depth={wave_depth}"
            + (" (inside a longer chain)" if chain_interior else "")
        )

    # ---- XL signals -------------------------------------------------------
    if jt == "FTP":
        xl.append(f"FTP job ({row.ftp_type or 'unknown'})")

    if row.condition and "^" in row.condition:
        xl.append("cross-instance dependency (^)")

    if jt == "BOX":
        if child_count > 15:
            xl.append(f"BOX with {child_count} children (>15)")

    # ---- L signals --------------------------------------------------------
    if _has_look_back(row.condition):
        l.append("look_back condition")

    op_count = _count_condition_operators(row.condition)
    if op_count >= 3:
        l.append(f"complex condition ({op_count} operators)")

    biz_vars = _business_globals(row.command)
    if len(biz_vars) >= 3:
        l.append(f"{len(biz_vars)} business globals: {', '.join(biz_vars[:3])}...")

    if row.resources:
        l.append(f"virtual resource: {row.resources}")

    if row.box_success or row.box_failure:
        l.append("custom box_success/box_failure")

    if row.max_exit_success is not None:
        l.append(f"max_exit_success={row.max_exit_success}")

    # NOTE: n_retrys is deliberately *not* scored at any tier — see the
    # "direct parameter mappings" note in the M block below. A high retry
    # count says the job is flaky, not that it is hard to translate, and
    # flakiness is already the operational_risk axis's job (simulated_risk.py
    # seeds its failure injector from this same attribute).

    # ---- M signals --------------------------------------------------------
    if row.run_calendar:
        m.append(f"run_calendar={row.run_calendar}")
    if row.exclude_calendar:
        m.append(f"exclude_calendar={row.exclude_calendar}")
    if row.date_conditions:
        m.append("date_conditions=1")
    if jt == "FILEWATCH":
        m.append(f"FILEWATCH ({row.watch_file or '?'})")
    if row.start_times:
        m.append(f"start_times={row.start_times}")
    if row.start_mins:
        m.append("start_mins set")
    if row.run_window:
        m.append(f"run_window={row.run_window}")
    if row.must_start_times:
        m.append("must_start_times")
    if row.must_complete_times:
        m.append("must_complete_times")
    if row.timezone:
        m.append(f"timezone={row.timezone}")
    # Direct parameter mappings are NOT complexity signals.
    #
    #   term_run_time  ->  execution_timeout=timedelta(minutes=N)
    #   n_retrys       ->  retries=N
    #
    # Both are one line in a DAG with no design decision attached, and
    # neither appears in gap_analysis.GAP_CATALOGUE — the scorer itself does
    # not consider them capability gaps. Scoring them as M put 163 of the
    # reference estate's 227 M-tier jobs there on those two attributes alone
    # (~1,300 raw hours), which is why M looked implausibly large. Anything
    # whose Airflow equivalent is a keyword argument belongs here as a
    # comment, not in a bucket.
    if 1 <= op_count <= 2:
        m.append(f"compound condition ({op_count} operators)")
    if 1 <= len(biz_vars) < 3:
        m.append(f"business globals: {', '.join(biz_vars)}")

    # ---- S signals --------------------------------------------------------
    if jt == "BOX":
        s.append(f"BOX ({child_count} children)")
    if row.condition and not l and not m:
        s.append(f"condition: {row.condition[:70]}")
    if row.days_of_week:
        s.append(f"days_of_week={row.days_of_week}")
    if row.alarm_if_fail:
        s.append("alarm_if_fail")

    # ---- Apply priority -----------------------------------------------------
    if xl:
        return "XL", xl
    if l:
        return "L", l
    if m:
        return "M", m
    if s or row.condition:
        return "S", s or [f"condition: {(row.condition or '')[:70]}"]
    return "XS", ["no dependencies or schedule complexity"]


# ---------------------------------------------------------------------------
# Report builders
# ---------------------------------------------------------------------------

def build_report(
    rows: list[JobRow],
    box_pattern: Optional[str] = None,
    run_stats: Optional[dict[str, RunStats]] = None,
    migration_signals: Optional[dict] = None,
    risk_sources: Optional[dict[str, str]] = None,
) -> list[JobAssessment]:
    """
    Score every job and return a list of JobAssessment results.

    When *box_pattern* is given (SQL LIKE syntax with %-wildcards), restrict
    to BOX jobs matching the pattern and their children.

    *run_stats* is an optional {job_name: RunStats} map (see
    operational_risk.fetch_run_stats) used to score operational risk. This
    function itself stays DB-session-free — callers that want risk scoring
    fetch run_stats themselves and pass it in; omitting it scores every job
    as NO_DATA risk.

    *migration_signals* is an optional dict from
    migration_signals.run_all_structural_analyses() — when provided, each
    JobAssessment is enriched with machine concentration, command dialect,
    box nesting depth, cross-box deps, schedule burst, notifications, log
    paths, and timezone signals.

    *risk_sources* optionally labels where each job's run_stats came from
    ({job_name: "observed" | "observed_insufficient" | "simulated"}); jobs
    absent from it fall back to "observed" if they have run_stats (a caller
    that didn't classify its own stats is assumed to mean real evidence) and
    "none" otherwise. routers/assessment.py always supplies this dict.
    """
    all_by_name: dict[str, JobRow] = {r.job_name: r for r in rows}
    # Blast radius is a global-graph property — computed once over the full,
    # unfiltered job set before any box_pattern narrowing below.
    blast_radius = fan_in_counts(all_by_name)
    # Children per box over the full unfiltered set, indexed once (task E6).
    # score_job's child count and the BOX risk roll-up below both used to
    # rescan every row for every BOX, which made the report quadratic: ~32s at
    # 8K jobs, about an hour extrapolated to 85K. Lists keep all_by_name's
    # order, which the roll-up's max() tie-break depends on.
    children_by_box: dict[str, list[JobRow]] = {}
    for r in all_by_name.values():
        if r.box_name:
            children_by_box.setdefault(r.box_name, []).append(r)
    child_counts = {box: len(kids) for box, kids in children_by_box.items()}
    results: list[JobAssessment] = []

    if box_pattern:
        # A SQL LIKE pattern, not a regex: escape everything, then turn the
        # % wildcard into .*. Unescaped, a request such as ?box=(%%)*! made
        # the regex engine backtrack catastrophically and froze the whole API
        # process, and ?box=( raised a 500 (audit SEC-02). Matching stays
        # case-insensitive and "_" stays literal, as before.
        pat = re.escape(box_pattern.lower()).replace("%", ".*")
        box_names = {
            r.job_name
            for r in rows
            if r.job_type and r.job_type.upper() == "BOX"
            and re.fullmatch(pat, r.job_name.lower())
        }
        rows = [
            r for r in rows
            if r.job_name in box_names
            or r.box_name in box_names
        ]

    # Sort: BOX jobs first (alphabetical), then children under their parent
    boxes   = [r for r in rows if not r.box_name]
    orphans = []  # children whose parent box wasn't included in the filter
    child_map: dict[str, list[JobRow]] = {}
    for r in rows:
        if r.box_name:
            child_map.setdefault(r.box_name, []).append(r)

    # Depth-first through nested boxes, so a nested box's own children follow
    # it at every level (audit SEM-03: grandchildren used to fall through to
    # `orphans` and be scored as chain depth 1). Iterative, and for an estate
    # without nesting the order is exactly the old box-then-children order.
    ordered: list[JobRow] = []
    parents: list[JobRow] = []   # every included job with children, any depth
    seen: set[str] = set()
    stack = sorted(boxes, key=lambda r: r.job_name, reverse=True)
    while stack:
        r = stack.pop()
        if r.job_name in seen:
            continue
        seen.add(r.job_name)
        ordered.append(r)
        kids = sorted(child_map.get(r.job_name, []), key=lambda c: c.job_name)
        if kids:
            parents.append(r)
        stack.extend(reversed(kids))
    for r in rows:
        if r.job_name not in seen:
            orphans.append(r)
    ordered.extend(sorted(orphans, key=lambda r: r.job_name))

    # Dependency-chain depth (see dependency_graph.dependency_wave), computed
    # once per scope group rather than per-row: the root scope (top-level
    # jobs referencing each other) and one scope per BOX at every nesting
    # level (its own children). Orphans (children whose parent box fell
    # outside a box_pattern filter) get a conservative depth of 1 — there
    # isn't enough context to walk their chain.
    wave_depth_by_name: dict[str, int] = {}
    root_scope = {b.job_name for b in boxes}
    root_conditions = {name: all_by_name[name].condition for name in root_scope}
    root_memo: dict[str, int] = {}
    for b in boxes:
        wave_depth_by_name[b.job_name] = dependency_wave(
            b.job_name, root_conditions, root_scope, root_memo
        )
    for b in parents:
        children = child_map[b.job_name]
        child_scope = {b.job_name} | {c.job_name for c in children}
        child_conditions = {name: all_by_name[name].condition for name in child_scope}
        child_memo: dict[str, int] = {}
        for c in children:
            wave_depth_by_name[c.job_name] = dependency_wave(
                c.job_name, child_conditions, child_scope, child_memo
            )
    for r in orphans:
        wave_depth_by_name[r.job_name] = 1

    # Boxes upstream of a box that already crosses the XL depth threshold are
    # covered by that box's chain-splitting design decision, so they must not
    # each be charged a full re-architecture (see score_job's chain_interior).
    # Scoped to the root graph only: a chain *within* one box is a genuine
    # per-box parallelisation problem and is never shared with another box.
    deep_roots = {
        name for name in root_scope
        if wave_depth_by_name.get(name, 1) >= WAVE_DEPTH_XL_THRESHOLD
    }
    chain_interior = upstream_closure(deep_roots, root_conditions, root_scope)

    for r in ordered:
        wave_depth = wave_depth_by_name.get(r.job_name, 1)
        size, drivers = score_job(
            r, all_by_name, wave_depth, r.job_name in chain_interior,
            child_counts=child_counts,
        )
        # A simulated job's stats carry no real calendar window (see
        # operational_risk.RunStats.has_sufficient_sample), so the window
        # gate must not apply to it -- only to observed (live/imported)
        # evidence, which is everything risk_sources does NOT label
        # "simulated" (including the default when no label was supplied).
        risk, risk_drivers = score_operational_risk(
            r, (run_stats or {}).get(r.job_name),
            require_window=((risk_sources or {}).get(r.job_name) != "simulated"),
        )
        results.append(JobAssessment(
            job_name = r.job_name,
            job_type = (r.job_type or "CMD").upper(),
            box_name = r.box_name or "",
            size     = size,
            effort_h = EFFORT_HOURS[size],
            drivers  = "; ".join(drivers),
            wave_depth = wave_depth,
            risk         = risk,
            risk_drivers = "; ".join(risk_drivers),
            risk_source  = (
                (risk_sources or {}).get(r.job_name)
                or ("observed" if r.job_name in (run_stats or {}) else "none")
            ),
            blast_radius = blast_radius.get(r.job_name, 0),
            gap_tags     = ", ".join(compute_gap_tags(r)),
            machine = (
                migration_signals.get("machine_concentration", {})
                .get("by_job", {}).get(r.job_name, {}).get("machine", "")
                if migration_signals else ""
            ),
            machine_concentration = (
                migration_signals.get("machine_concentration", {})
                .get("by_job", {}).get(r.job_name, {}).get("score", "")
                if migration_signals else ""
            ),
            command_dialect = (
                (migration_signals.get("command_analysis", {})
                 .get(r.job_name, {}).get("dialect") or "")
                if migration_signals else ""
            ),
            box_nesting_depth = (
                migration_signals.get("box_nesting_depth", {})
                .get(r.job_name, {}).get("depth", 0)
                if migration_signals else 0
            ),
            has_cross_box_dep = (
                migration_signals.get("cross_box_dependencies", {})
                .get("by_job", {}).get(r.job_name, {}).get("has_cross_box", False)
                if migration_signals else False
            ),
            schedule_burst_count = (
                migration_signals.get("schedule_burst_analysis", {})
                .get("by_job", {}).get(r.job_name, {}).get("burst_count", 0)
                if migration_signals else 0
            ),
            has_notifications = (
                r.job_name in (migration_signals or {}).get("notification_mapping", {})
                if migration_signals else False
            ),
            has_hardcoded_logs = (
                migration_signals.get("log_path_analysis", {})
                .get(r.job_name, {}).get("hardcoded", False)
                if migration_signals else False
            ),
            timezone = (
                migration_signals.get("timezone_analysis", {})
                .get(r.job_name, {}).get("timezone", "")
                if migration_signals else ""
            ),
            migration_signals = "; ".join([
                f"machine={migration_signals.get('machine_concentration', {}).get('by_job', {}).get(r.job_name, {}).get('score', '')}" if migration_signals else "",
                f"dialect={migration_signals.get('command_analysis', {}).get(r.job_name, {}).get('dialect', '')}" if migration_signals else "",
                f"nesting={migration_signals.get('box_nesting_depth', {}).get(r.job_name, {}).get('depth', 0)}" if migration_signals else "",
            ]) if migration_signals else "",
        ))

    # BOX risk aggregation: BOX jobs inherit the worst risk from their children
    # instead of showing NO_DATA (boxes don't have their own run history).
    _risk_order = {"HIGH": 4, "MEDIUM": 3, "LOW": 2, "NONE": 1, "NO_DATA": 0}
    by_name = {a.job_name: a for a in results}
    # Bottom-up: results are in depth-first order (a box before its nested
    # boxes), so walking them in reverse rolls each nested box up before its
    # parent reads it. In report order a parent could read a child box's risk
    # before that child had inherited its own children's.
    for a in reversed(results):
        if a.job_type != "BOX":
            continue
        # Children from the full unfiltered set (see children_by_box above)
        children_rows = children_by_box.get(a.job_name, [])
        children = [by_name[c.job_name] for c in children_rows if c.job_name in by_name]
        if not children:
            continue
        worst = max(children, key=lambda c: _risk_order.get(c.risk, 0))
        if _risk_order.get(worst.risk, 0) > _risk_order.get(a.risk, 0):
            a.risk = worst.risk
            a.risk_source = worst.risk_source
            a.risk_drivers =f"inherited from child {worst.job_name}: {worst.risk_drivers}"

    return results


def compute_summary(results: list[JobAssessment]) -> AssessmentSummary:
    """Compute the T-shirt size breakdown + effort estimate for *results*."""
    counts: dict[str, int] = {s: 0 for s in SIZES}
    hours:  dict[str, int] = {s: 0 for s in SIZES}
    risk_counts: dict[str, int] = {r: 0 for r in RISK_LEVELS}
    gap_severity_counts: dict[str, int] = {"RED": 0, "YELLOW": 0, "GREEN": 0}
    dialect_counts: dict[str, int] = {}
    machine_names: set = set()
    cross_box_count = 0
    max_nesting = 0
    max_burst = 0
    notification_count = 0
    hardcoded_log_count = 0
    timezone_count = 0

    for rec in results:
        counts[rec.size] += 1
        hours[rec.size]  += rec.effort_h
        risk_counts[rec.risk] += 1
        for tag in (t for t in rec.gap_tags.split(", ") if t):
            severity = GAP_CATALOGUE[tag][0]
            gap_severity_counts[severity] += 1
        # Migration signal aggregation
        if rec.machine:
            machine_names.add(rec.machine)
        if rec.command_dialect:
            dialect_counts[rec.command_dialect] = dialect_counts.get(rec.command_dialect, 0) + 1
        if rec.has_cross_box_dep:
            cross_box_count += 1
        if rec.box_nesting_depth > max_nesting:
            max_nesting = rec.box_nesting_depth
        if rec.schedule_burst_count > max_burst:
            max_burst = rec.schedule_burst_count
        if rec.has_notifications:
            notification_count += 1
        if rec.has_hardcoded_logs:
            hardcoded_log_count += 1
        if rec.timezone:
            timezone_count += 1

    total_jobs = sum(counts.values())
    raw_hours  = sum(hours.values())

    platform_h = int(raw_hours * PLATFORM_OVERHEAD_PCT)
    testing_h  = int(raw_hours * TESTING_OVERHEAD_PCT)
    pm_h       = int(raw_hours * PM_OVERHEAD_PCT)
    training_h = int(raw_hours * TRAINING_OVERHEAD_PCT)
    total_h    = raw_hours + platform_h + testing_h + pm_h + training_h
    total_days = round(total_h / 8)

    return AssessmentSummary(
        counts     = counts,
        hours      = hours,
        total_jobs = total_jobs,
        raw_hours  = raw_hours,
        platform_h = platform_h,
        testing_h  = testing_h,
        pm_h       = pm_h,
        training_h = training_h,
        total_h    = total_h,
        total_days = total_days,
        risk_counts         = risk_counts,
        gap_severity_counts = gap_severity_counts,
        machine_count           = len(machine_names),
        cross_box_dep_count     = cross_box_count,
        max_box_nesting         = max_nesting,
        max_schedule_burst      = max_burst,
        notification_job_count  = notification_count,
        hardcoded_log_job_count = hardcoded_log_count,
        timezone_count          = timezone_count,
        dialect_counts          = dialect_counts,
    )


# ---------------------------------------------------------------------------
# Astronomer mapping recommendations
# ---------------------------------------------------------------------------

def astronomer_mapping(a: JobAssessment) -> str:
    """
    Recommend an Astronomer/Airflow construct for this job.
    """
    if a.job_type == "BOX":
        child_count = a.drivers.count("children") if "children" in a.drivers else 0
        if a.has_cross_box_dep:
            return ("DAG scheduled on Assets for cross-box dependencies "
                    "(deferrable ExternalTaskSensor where one specific run must be awaited)")
        return "TaskGroup (nested DAG)"
    parts = []
    if a.command_dialect == "python":
        parts.append("PythonOperator / @task decorator")
    elif a.command_dialect in ("bash", "ksh"):
        parts.append("BashOperator")
    elif a.command_dialect == "perl":
        parts.append("BashOperator (wrap perl script)")
    else:
        parts.append("BashOperator (generic)")
    if a.has_cross_box_dep:
        parts.append("Asset-based schedule for cross-box dep")
    if a.has_notifications:
        parts.append("on_failure_callback / SlackNotifier")
    if a.has_hardcoded_logs:
        parts.append("remap log paths to S3/GCS")
    if a.timezone:
        parts.append(f"timezone-aware schedule in {a.timezone} (not a fixed UTC cron)")
    if a.schedule_burst_count > 10:
        parts.append("stagger start times to avoid worker saturation")
    return " + ".join(parts)


# ---------------------------------------------------------------------------
# Risk mitigation suggestions
# ---------------------------------------------------------------------------

def risk_mitigation(a: JobAssessment) -> str:
    """
    Suggest mitigation actions based on risk level and drivers.
    """
    if a.risk == "NO_DATA":
        return "Run simulation with more cycles to generate runtime history"
    actions = []
    if a.risk == "HIGH":
        actions.append("PRIORITY: migrate early with extra testing")
    if "failure rate" in (a.risk_drivers or "").lower():
        actions.append("add Airflow retries + retry_exponential_backoff")
    if "retry rate" in (a.risk_drivers or "").lower():
        actions.append("tune retries and retry_delay in Airflow")
    if "active alarms" in (a.risk_drivers or "").lower():
        actions.append("set up Airflow alerts + PagerDuty integration")
    if "termination" in (a.risk_drivers or "").lower():
        actions.append("add timeout + on_failure_callback")
    if a.has_hardcoded_logs:
        actions.append("replace hardcoded paths with Airflow templates / XCom")
    if a.timezone:
        actions.append(f"keep the schedule in {a.timezone} with a timezone-aware DAG; "
                       "a cron converted to UTC is an hour off after each DST change")
    if a.has_cross_box_dep:
        actions.append("replace cross-box conditions with Asset-based scheduling "
                       "(or a deferrable ExternalTaskSensor)")
    if not actions:
        actions.append("standard migration — no special handling needed")
    return "; ".join(actions)


# ---------------------------------------------------------------------------
# Per-box effort breakdown
# ---------------------------------------------------------------------------

def box_effort_breakdown(assessments: list[JobAssessment]) -> list[dict]:
    """
    Group assessments by box and compute per-box effort totals.
    """
    by_box: dict[str, list[JobAssessment]] = defaultdict(list)
    for a in assessments:
        box = a.box_name or "(top-level)"
        by_box[box].append(a)

    result = []
    for box, jobs in sorted(by_box.items()):
        total_h = sum(j.effort_h for j in jobs)
        sizes = {s: sum(1 for j in jobs if j.size == s) for s in SIZES}
        risks = {r: sum(1 for j in jobs if j.risk == r) for r in RISK_LEVELS}
        result.append({
            "box_name": box,
            "job_count": len(jobs),
            "total_effort_h": total_h,
            "sizes": sizes,
            "risks": risks,
            "high_risk_jobs": [j.job_name for j in jobs if j.risk == "HIGH"],
        })
    return result


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def export_csv(assessments: list[JobAssessment], job_facts: Optional[dict] = None) -> str:
    """
    Export assessments as CSV string.

    The trailing columns say where each risk verdict came from and what the
    run history showed, so a reader of the CSV alone can tell real evidence
    from simulated. *job_facts* is ``{job_name: JobFacts}`` from
    history_insights; without it those history columns are blank.
    """
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "job_name", "job_type", "box_name", "size", "effort_h",
        "risk", "risk_drivers", "blast_radius", "gap_tags",
        "command_dialect", "machine_concentration", "box_nesting_depth",
        "has_cross_box_dep", "schedule_burst_count", "has_notifications",
        "has_hardcoded_logs", "timezone", "drivers",
        "astronomer_mapping", "risk_mitigation",
        "risk_source", "run_count", "observed_cadence", "dormancy_state", "always_failing",
        "alarm_count", "active_alarms",
    ])
    for a in assessments:
        f = (job_facts or {}).get(a.job_name)
        w.writerow([
            a.job_name, a.job_type, a.box_name, a.size, a.effort_h,
            a.risk, a.risk_drivers, a.blast_radius, a.gap_tags,
            a.command_dialect, a.machine_concentration, a.box_nesting_depth,
            a.has_cross_box_dep, a.schedule_burst_count, a.has_notifications,
            a.has_hardcoded_logs, a.timezone, a.drivers,
            astronomer_mapping(a), risk_mitigation(a),
            a.risk_source,
            f.run_count if f else "", f.observed_cadence if f else "",
            f.dormancy_state if f else "", (f.always_failing if f else ""),
            f.alarm_count if f else "", f.active_alarms if f else "",
        ])
    return buf.getvalue()
