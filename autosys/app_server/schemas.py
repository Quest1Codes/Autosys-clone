"""
API schemas — request/response DTOs.

Kept separate from domain models (autosys.models.*) so the API shape can
evolve independently from the internal data model.
"""
from __future__ import annotations
from datetime import datetime
from typing import Optional, Any
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

class JobResponse(BaseModel):
    """Summary view of a job — used in list responses."""
    job_name:     str
    job_type:     str
    status:       int
    machine:      Optional[str] = None
    box_name:     Optional[str] = None
    condition:    Optional[str] = None
    owner:        Optional[str] = None
    command:      Optional[str] = None
    alarm_if_fail: bool         = True
    last_start:   Optional[datetime] = None
    last_end:     Optional[datetime] = None
    last_run_date: Optional[str] = None

    model_config = {"from_attributes": True}


class JobDetailResponse(JobResponse):
    """Full job detail — returned by GET /api/v1/jobs/{name}."""
    start_times:       list[str]       = []
    days_of_week:      list[str]       = []
    run_calendar:      Optional[str]   = None
    exclude_calendar:  Optional[str]   = None
    n_retrys:          int             = 0
    max_run_alarm:     Optional[int]   = None
    min_run_alarm:     Optional[int]   = None
    term_run_time:     Optional[int]   = None
    alarm_if_terminated: bool          = False
    description:       Optional[str]   = None
    std_out_file:      Optional[str]   = None
    std_err_file:      Optional[str]   = None
    priority:          Optional[int]   = None
    timezone:          Optional[str]   = None
    auto_delete:       bool            = False
    application:       Optional[str]   = None
    sub_application:   Optional[str]   = None
    command_timeout:   Optional[int]   = None
    continuous:        bool            = False
    cpu_usage:         Optional[str]   = None
    disk_space:        Optional[str]   = None
    auth_string:       Optional[str]   = None
    connection_retry:  Optional[int]   = None
    connection_timeout: Optional[int]  = None

    model_config = {"from_attributes": True}


class SendEventRequest(BaseModel):
    """Body for POST /api/v1/jobs/{name}/sendevent."""
    event_type: str = Field(..., description="e.g. STARTJOB, KILLJOB, FORCE_STARTJOB, JOB_ON_HOLD")
    attribute:  Optional[str] = Field(None, description="Extra attribute (required for CHANGE_STATUS: the new status name)")


class SendEventResponse(BaseModel):
    event_id:   str
    event_type: str
    job_name:   Optional[str]
    queued_at:  datetime


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

class EventResponse(BaseModel):
    event_id:     str
    event_type:   str
    job_name:     Optional[str] = None
    status:       str
    attribute:    Optional[str] = None
    source:       Optional[str] = None
    created_at:   Optional[datetime] = None
    processed_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

class RunResponse(BaseModel):
    run_id:           str
    job_name:         str
    status:           int
    exit_code:        Optional[int]   = None
    machine:          Optional[str]   = None
    run_date:         Optional[str]   = None
    start_time:       Optional[datetime] = None
    end_time:         Optional[datetime] = None
    duration_seconds: Optional[float] = None

    model_config = {"from_attributes": True}


class OutputLineResponse(BaseModel):
    seq:  int
    line: str

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Machines
# ---------------------------------------------------------------------------

class MachineResponse(BaseModel):
    machine_name:    str
    host:            str
    port:            int
    status:          str
    last_heartbeat:  Optional[datetime] = None
    description:     Optional[str]      = None

    model_config = {"from_attributes": True}


class RegisterMachineRequest(BaseModel):
    machine_name: str
    host:         str
    port:         int  = 7520
    description:  Optional[str] = None


# ---------------------------------------------------------------------------
# Global variables
# ---------------------------------------------------------------------------

class GlobalVarResponse(BaseModel):
    name:  str
    value: str

    model_config = {"from_attributes": True}


class SetGlobalRequest(BaseModel):
    value: str



# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    status:   str          # "ok" | "degraded"
    db:       str          # "connected" | "error"
    version:  str = "0.1.0"
    details:  dict[str, Any] = {}


# ---------------------------------------------------------------------------
# JIL import / validate
# ---------------------------------------------------------------------------

class JILImportRequest(BaseModel):
    content: str
    dry_run: bool = False


class JILJobResult(BaseModel):
    action: str   # OK | INSERTED | UPDATED | DELETED | MACHINE
    name:   str
    type:   str


class JILImportResponse(BaseModel):
    success:      bool
    jobs:         list[JILJobResult] = []
    n_inserted:   int = 0
    n_updated:    int = 0
    n_deleted:    int = 0
    n_machines:   int = 0
    # Stanzas that were NOT lost, but need a look: n_quarantined couldn't be
    # read as JIL at all (archived verbatim, not persisted); n_warnings loaded
    # but with something imperfect (see each one's `jobs[].type` for why).
    # success=True says nothing about these — check them separately.
    n_quarantined: int = 0
    n_warnings:    int = 0
    # Parsed, but the database refused to store it (archived verbatim, not
    # loaded). Not counted in n_warnings: these jobs are missing.
    n_failed:      int = 0
    error:        Optional[str] = None


# ---------------------------------------------------------------------------
# Execution mode (read-only -- see main.py's _register_settings_routes)
# ---------------------------------------------------------------------------

class ExecutionModeResponse(BaseModel):
    dry_run: bool
    # True in a DRY_RUN_ONLY image build (real-execution code deleted). The UI
    # uses it to hide controls that make no sense in a simulator.
    dry_run_only: bool = False


# ---------------------------------------------------------------------------
# Alarms
# ---------------------------------------------------------------------------

class AlarmResponse(BaseModel):
    alarm_id:            str
    job_name:            str
    run_id:              Optional[str] = None
    alarm_type:          str
    message:             str
    job_status_at_raise: Optional[str] = None
    raised_at:           datetime
    cleared_at:          Optional[datetime] = None
    cleared_by:          Optional[str] = None
    source:              str = "unknown"
    active:              bool

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# WebSocket event broadcast
# ---------------------------------------------------------------------------

class WsStatusChange(BaseModel):
    """Broadcast on the /api/v1/ws/events channel when a job status changes."""
    type:     str      = "STATUS_CHANGE"
    job_name: str
    old:      str
    new:      str
    ts:       str      # ISO 8601


# ---------------------------------------------------------------------------
# Assessment — Phase 1 migration complexity report (consumed by Shinro)
# ---------------------------------------------------------------------------

class AssessmentJobRecord(BaseModel):
    job_name: str
    job_type: str
    box_name: str
    size:     str
    effort_h: int
    drivers:  str
    risk:         str = "NO_DATA"
    risk_drivers: str = ""
    # "observed"             real run history (this instance's own execution,
    #                        or a client's imported export), enough of it to
    #                        report a rate
    # "observed_insufficient" real history exists but below the minimum
    #                        sample (see operational_risk.MIN_OBSERVED_RUNS) —
    #                        risk is NO_DATA, no rate is reported
    # "simulated"            FailureInjector output — not production evidence
    # "none"                 no run history of any kind
    # Before this field distinguished "observed" from "simulated" writes that
    # had no provenance tag, the dry-run event processor's own generated runs
    # were indistinguishable from real ones and were reported as "history" --
    # see dev/task10-productionization/04-simulator-flaws.md F0.
    risk_source:  str = "none"
    blast_radius: int = 0
    gap_tags:     str = ""
    # Migration signals from JIL structural analysis (A1-A10) and the derived
    # Astronomer mapping / risk mitigation suggestions.
    machine_concentration: str  = ""
    command_dialect:       str  = ""
    box_nesting_depth:     int  = 0
    has_cross_box_dep:     bool = False
    schedule_burst_count:  int  = 0
    has_notifications:     bool = False
    has_hardcoded_logs:    bool = False
    timezone:              str  = ""
    astronomer_mapping:    str  = ""
    risk_mitigation:       str  = ""
    # Indicative Otto Token Budget (pre-pilot ROM, see ai_token_estimate.py)
    # -- additive, LOW-confidence planning fields, not a usage or cost quote.
    ai_route:                 str = ""
    ai_pattern_key:           str = ""
    ai_estimate_role:         str = ""
    estimated_otto_tokens_min: int = 0
    estimated_otto_tokens_max: int = 0
    ai_estimate_confidence:   str = ""
    # History-backed facts (analysis/history_insights.py). Blank/zero when no
    # real run history is imported. They sit beside size/effort and never
    # change them.
    run_count:           int = 0
    runs_per_day:        Optional[float] = None
    observed_cadence:    str = ""
    avg_run_minutes:     Optional[float] = None
    # "active" | "likely_dormant" | "inconclusive" | "cannot_judge" | ""
    dormancy_state:      str = ""
    dormancy_reason:     str = ""
    dormancy_confidence: str = ""
    always_failing:      bool = False
    alarm_count:         int = 0
    active_alarms:       int = 0
    # "listed" | "none_listed" | "not_imported" | "" (not computed: no real run
    # history). "none_listed" means the imported alarm history has no alarm for
    # this job, which holds only inside the alarm window and only if the export
    # covers every job.
    alarm_history:       str = ""
    alarm_types:         dict[str, int] = {}
    last_alarm_at:       Optional[datetime] = None
    oldest_open_alarm_at: Optional[datetime] = None
    # Informational; the risk score does not use an alarm rate.
    alarms_per_100_runs: Optional[float] = None


class AssessmentSummaryResponse(BaseModel):
    counts:     dict[str, int]
    hours:      dict[str, int]
    total_jobs: int
    raw_hours:  int
    platform_h: int
    testing_h:  int
    pm_h:       int
    training_h: int
    total_h:    int
    total_days: int
    risk_counts:         dict[str, int] = {}
    gap_severity_counts: dict[str, int] = {}
    machine_count:       int = 0
    migration_signals:   dict[str, Any] = {}


class AssessmentSimulation(BaseModel):
    """
    Provenance of the operational-risk numbers in the report.

    status:
      "not_needed" every job already has run history in the DB
      "ready"      simulated history was used for jobs that had none
      "pending"    a simulation is still running — risk for jobs without
                   history is NO_DATA for now; call again shortly
      "failed"     the simulation errored (see ``error``)
      "skipped"    not attempted (real execution mode, or disabled)
    Simulated numbers come from the deterministic FailureInjector (failure rate
    derived from each job's n_retrys), not from real executions. See
    AssessmentCoverage for how many jobs this affects and AssessmentJobRecord
    .risk_source for which jobs.
    """
    status:         str
    reason:         str = ""
    error:          str = ""
    cycles:         int = 0
    seed:           int = 0
    total_runs:     int = 0
    total_failures: int = 0
    total_alarms:   int = 0
    failure_rate:   float = 0.0
    jobs_simulated: int = 0


class AITokenBudgetResponse(BaseModel):
    """Indicative Otto Token Budget -- pre-pilot ROM, see ai_token_estimate.py.
    Not a usage quote, cost estimate, or contractual commitment."""
    min_tokens: int
    max_tokens: int
    confidence: str
    calibration_status: str
    pattern_count: int
    architecture_pattern_count: int
    by_route: dict[str, dict[str, int]] = {}
    by_tier:  dict[str, dict[str, int]] = {}
    # Per-job route/pattern classification (T32/B3, 10-implementation-plan.md
    # SS6.8's workbook columns) -- route/pattern_key/drivers straight off
    # AITokenEstimate, keyed by job_name. Not used by the token-budget
    # narrative section itself (which only ever needed the aggregates
    # above); exists so the workbook's per-job sheet can cite the same
    # routing decision the token-budget chapter already prices, instead of
    # re-deriving or guessing it.
    by_job: dict[str, dict[str, str]] = {}
    disclaimer:   str = ""
    pricing_note: str = ""


class RouteEffortResponse(BaseModel):
    """Expert-judgment human-hours by AI-delivery route -- see
    effort_by_route.py. Not a quote; see its own disclaimer field."""
    min_hours: float
    max_hours: float
    confidence: str
    calibration_status: str
    by_route: dict[str, dict[str, float]] = {}
    disclaimer: str = ""


class AssessmentCoverage(BaseModel):
    """
    How many jobs' operational-risk numbers rest on real evidence versus a
    generated estimate -- the headline this report should never bury. See
    AssessmentJobRecord.risk_source for the per-job breakdown this is
    aggregated from.
    """
    jobs_total:                 int = 0
    jobs_observed:              int = 0    # risk_source == "observed"
    jobs_observed_insufficient: int = 0    # real evidence, too thin to score
    jobs_simulated:             int = 0
    jobs_no_history:            int = 0    # no evidence of any kind
    # jobs_observed / (jobs_total - BOX jobs), i.e. of jobs that could ever
    # carry their own run history.
    coverage_pct:               float = 0.0
    min_runs_threshold:         int = 0
    min_window_days_threshold:  int = 0
    # Dates the real run and alarm exports cover, measured from the rows. The two
    # can differ, so a missing alarm outside the alarm window is not evidence.
    history_window_start:       Optional[datetime] = None
    history_window_end:         Optional[datetime] = None
    alarms_window_start:        Optional[datetime] = None
    alarms_window_end:          Optional[datetime] = None
    # False means no alarm source (live or imported) contributed anywhere in
    # this estate -- every risk verdict is missing that signal. See
    # score_operational_risk's "alarm history not available" driver.
    alarms_observed:            bool = False


class PrescanResponse(BaseModel):
    """
    T26: a light, read-only estate summary -- no scoring, no simulation.
    Meant to replace the connectivity check's current habit of running
    the whole ``/report`` pipeline just to keep ``job_count`` (N5 in
    ``dev/task13-assessment-report-research/llm-responses/
    11-questionnaire-redesign-opus5.5.md``). Field meanings and intended
    use are documented there, §3.3's response table.
    """
    job_count:              int = 0
    non_box:                int = 0
    by_job_type:            dict[str, int] = Field(default_factory=dict)
    # T10 (09-buyer-acceptance-framework.md SS3): dependency-graph cycles --
    # the one piece of T10 this clone's existing output didn't already
    # cover under another name (weakly-connected-components ~= cutover
    # groups; fan-in outliers = the Migration Hub Jobs blast-radius list).
    cycle_count:            int = 0
    cycles:                 list[list[str]] = Field(default_factory=list)
    # T3: one schedule-pattern bucket per job (Calendar-driven, Intraday
    # cyclic, Multiple daily, Business-day-only, Weekly, Daily fixed-time,
    # Run-window constrained, Event-only/on-demand, Unscheduled).
    schedule_patterns:      dict[str, int] = Field(default_factory=dict)
    # T8: named-resource consuming-job counts. Not the resource's own
    # total capacity -- see analysis/prescan.py's compute_prescan note.
    resources:              list[dict[str, Any]] = Field(default_factory=list)
    max_load_jobs:          int = 0
    machines_named:         int = 0
    machines_defined:       int = 0
    # T6: named-machine assigned-job counts. Not OS/agent version/agent
    # support status/network zone -- those live on the machine's own
    # insert_machine: definition, in the separate machines table, same gap
    # pattern as calendars below; see analysis/prescan.py's compute_prescan.
    machines:               list[dict[str, Any]] = Field(default_factory=list)
    calendars_named:        int = 0
    calendars_defined:      int = 0
    # T5: per-calendar-name run/exclude referencing-job counts. Not the
    # calendar's own date list or a cron-expressibility verdict -- those
    # live in the separate calendars table, which a JIL upload never
    # carries; see analysis/prescan.py's compute_prescan for the same note.
    calendars:              list[dict[str, Any]] = Field(default_factory=list)
    globals_named:          int = 0
    globals_defined:        int = 0
    # T7: named-global-variable referencing-job counts ($$NAME read shape
    # only -- writer detection and value/ownership are a stated gap; see
    # analysis/prescan.py's compute_prescan for why.
    globals:                list[dict[str, Any]] = Field(default_factory=list)
    # T12: one row per top-level box ("workflow"), with its non-box
    # descendant count and longest box-nesting depth. Business process,
    # criticality tier, SLA, upstream/downstream systems and regulatory
    # relevance are a stated gap -- all five are customer/business facts,
    # not derivable from a JIL job definition.
    workflows:              list[dict[str, Any]] = Field(default_factory=list)
    # D5 (SS4 dependency-graph diagram): edges between two top-level boxes
    # where one's job depends on the other's -- collapsed from the same
    # non-dangling condition_job_refs edges risk.cycles is built from, see
    # analysis/prescan.py's compute_prescan/_critical_workflows note.
    workflow_edges:         list[dict[str, Any]] = Field(default_factory=list)
    clock_jobs:             int = 0
    clock_no_tz:            int = 0
    dangling_refs:          int = 0
    credential_jobs:        int = 0
    windows_jobs:           int = 0
    mainframe_native:       int = 0
    families:               dict[str, dict[str, int]] = Field(default_factory=dict)
    unclassified:           int = 0
    jobs_with_app_or_group: int = 0
    history_jobs:           int = 0
    # First and last run time of the real runs behind history_jobs, measured
    # from the rows. Null when there are none.
    history_window_start:   Optional[datetime] = None
    history_window_end:     Optional[datetime] = None
    # Imported alarm history: jobs with at least one imported alarm, and the
    # range those alarms cover (measured from the rows, no retention assumed).
    alarm_history_jobs:     int = 0
    alarms_window_start:    Optional[datetime] = None
    alarms_window_end:      Optional[datetime] = None
    fingerprint:            str = ""


class ManifestJobEntry(BaseModel):
    """One row of the disposition manifest (`analysis/disposition.py`'s
    `JobDisposition`), the shape `shinro`'s `autosys_report.facts.
    build_sheet()` takes as its `manifest` argument."""
    job_name: str
    class_:   str
    best:     str
    worst:    str
    rule_id:  str


class SizeVectorResponse(BaseModel):
    """`analysis/size_model.py`'s `SizeVector`, as `facts.build_sheet()`'s
    `size_vector` argument expects it -- `dominant_order` added as a list
    of pairs, since `SizeVector.dominant_order()` is a method, not a
    stored field."""
    low:            dict[str, float] = Field(default_factory=dict)
    high:           dict[str, float] = Field(default_factory=dict)
    cu:             dict[str, int] = Field(default_factory=dict)
    families:       dict[str, dict[str, int]] = Field(default_factory=dict)
    row_count:      int = 0
    dominant_order: list[list[str]] = Field(default_factory=list)
    #: T32 (S6): per-construct-type job counts (SizeVector.constructs).
    constructs:     dict[str, int] = Field(default_factory=dict)
    #: T32 (S9): job count per cutover group, largest first.
    cutover_group_sizes: list[int] = Field(default_factory=list)


class ManifestResponse(BaseModel):
    """
    T39: the classification/disposition/size data `shinro`'s report
    pipeline (`autosys_report.facts.build_sheet()`) needs, computed fresh
    from stored jobs -- no scoring, no simulation, nothing this endpoint
    invents: every field here is a direct pass-through of T15-T17's
    already-tested `classify_row`/`build_manifest`/`size()`.

    On a very large estate this can be slow (the old full `/report`
    pipeline measured ~500s at 99,960 jobs, though that included scoring
    and simulation this endpoint never does), so the route builds in the
    background through ``analysis/manifest_build.ensure_manifest`` and
    answers 202 "pending" when the caller's `wait_s` runs out -- this
    model is the ready-state body only.
    """
    manifest:      list[ManifestJobEntry] = Field(default_factory=list)
    size_vector:   SizeVectorResponse = Field(default_factory=SizeVectorResponse)
    rules_version: str = ""


class AssessmentWorkload(BaseModel):
    """
    Workload timing measured from REAL run history (imported client export,
    else this instance's own live runs; never simulated history), for sizing
    the target platform. See analysis/workload_profile.py. When ``source`` is
    None nothing could be measured and ``reason`` says what is needed.
    """
    source:                Optional[str] = None
    reason:                str = ""
    jobs_with_history:     int = 0
    total_runs:            int = 0
    days_observed:         int = 0
    first_run:             Optional[datetime] = None
    last_run:              Optional[datetime] = None
    runs_per_job_per_day:  Optional[float] = None
    avg_task_minutes:      Optional[float] = None
    peak_hour:             Optional[int] = None
    peak_hour_share:       Optional[float] = None
    peak_concurrent_runs:  Optional[int] = None
    peak_concurrency_at:   Optional[datetime] = None
    sufficient_window:     bool = False


class AssessmentHistoryInsights(BaseModel):
    """
    Findings that only real run history can give (analysis/history_insights.py):
    dormant jobs judged against each job's own schedule and the window actually
    imported, effort that would fall away if they are confirmed dormant, jobs
    that always fail, the longest-running and busiest jobs, and where the
    schedule and the runs disagree. ``evidence`` states what all of it rests on.
    ``available`` is False (with ``reason``) when no real history is imported.
    """
    available:    bool = False
    reason:       str = ""
    sources:      list[str] = []
    window_start: Optional[datetime] = None
    window_end:   Optional[datetime] = None
    window_days:  int = 0
    evidence:     dict[str, Any] = {}
    dormancy:     dict[str, Any] = {}
    always_failing:       list[dict[str, Any]] = []
    always_failing_count: int = 0
    long_running:         list[dict[str, Any]] = []
    most_frequent:        list[dict[str, Any]] = []
    schedule_mismatches:       list[dict[str, Any]] = []
    schedule_mismatch_count:   int = 0
    # Imported alarm history (a ujo_alarm export): totals, types, noisiest jobs,
    # oldest still-open alarms. {"available": False, "reason": ...} when none.
    alarms:       dict[str, Any] = {}


class AssessmentReportResponse(BaseModel):
    """GET /api/v1/assessment/report — full T-shirt-size complexity report."""
    generated_at:   datetime
    box_filter:     Optional[str] = None
    job_count:      int
    execution_mode: str = "dry_run"     # "dry_run" | "real"
    simulation:     AssessmentSimulation = AssessmentSimulation(status="skipped")
    coverage:       AssessmentCoverage = AssessmentCoverage()
    jobs:           list[AssessmentJobRecord]
    box_breakdown:  list[dict[str, Any]] = []
    summary:        AssessmentSummaryResponse
    ai_token_budget: Optional[AITokenBudgetResponse] = None
    route_effort:   Optional[RouteEffortResponse] = None
    workload:       AssessmentWorkload = AssessmentWorkload()
    history_insights: AssessmentHistoryInsights = AssessmentHistoryInsights()


class EstateClearResponse(BaseModel):
    """DELETE /api/v1/estate -- see routers/estate.py for the safety model."""
    jobs_removed: int = 0
    jobs_failed:  int = 0   # a job remove_jobs_not_in could not delete (see its docstring)
    archive_path: str = ""


class HistoryImportResponse(BaseModel):
    """Result of POST /api/v1/history/import. See
    autosys/parser/run_history_ingest.py's module docstring for what the
    fields mean -- this mirrors RunHistoryReport.as_dict() field for field."""
    import_id:      Optional[int] = None
    status:         str = ""          # "OK" | "WARN" | "REJECTED"
    format:         str = ""          # "csv" | "tsv" | "pipe" | "jsonl"
    encoding:       str = ""
    reject_reason:  str = ""
    n_rows_read:        int = 0
    n_rows_loaded:       int = 0
    n_rows_skipped:      int = 0
    n_rows_duplicate:    int = 0
    n_rows_unknown_job:  int = 0
    n_jobs:              int = 0
    window_start: Optional[datetime] = None
    window_end:   Optional[datetime] = None
    issue_codes: dict[str, int] = {}
    unknown_job_samples: list[str] = []
    aborted:      bool = False
    abort_reason: str = ""


class AlarmImportResponse(BaseModel):
    """Result of POST /api/v1/history/import-alarms. See
    autosys/parser/alarm_history_ingest.py for the file contract."""
    status:         str = ""          # "OK" | "WARN" | "REJECTED"
    format:         str = ""
    encoding:       str = ""
    reject_reason:  str = ""
    n_rows_read:        int = 0
    n_rows_loaded:      int = 0
    n_rows_skipped:     int = 0
    n_rows_duplicate:   int = 0
    n_rows_unknown_job: int = 0
    n_jobs:             int = 0
    n_open:             int = 0
    import_id:          Optional[int] = None
    window_start: Optional[datetime] = None
    window_end:   Optional[datetime] = None
    issue_codes:  dict[str, int] = {}
    unknown_job_samples: list[str] = []


class HistoryCoverageResponse(BaseModel):
    """GET /api/v1/history/coverage -- the same numbers the assessment
    report's `coverage` block exposes, without running the full complexity
    scan."""
    jobs_total:                 int = 0
    jobs_non_box:                int = 0
    jobs_observed_sufficient:    int = 0
    jobs_observed_insufficient:  int = 0
    jobs_no_evidence:            int = 0
    coverage_pct:                float = 0.0
    min_runs_threshold:          int = 0
    min_window_days_threshold:   int = 0
    # Estate-level mode signal, not a per-job count: how many jobs have ANY
    # row of each provenance, regardless of sample sufficiency. Used to keep
    # "import real history" and "Run All Boxes" (which writes source=
    # "simulated" rows via the live dry-run EPS -- see JobMonitor.tsx's
    # handleRunAllBoxes, a real FORCE_STARTJOB, not a rolled-back preview)
    # mutually exclusive at the UI level, so the two provenances are never
    # both deliberately populated for the same estate and the operator
    # always knows which one the estate's risk numbers are resting on.
    jobs_with_imported_evidence: int = 0
    jobs_with_dry_run_evidence:  int = 0
    # Imported alarm rows (a client's ujo_alarm export); 0 = alarm history
    # was never imported, so risk verdicts say "alarm history not available".
    alarms_imported:             int = 0
    jobs_with_imported_alarms:   int = 0
    alarms_open_at_export:       int = 0
    # First and last imported alarm time, measured from the rows. The alarm
    # export and the run export can cover different ranges; report both.
    alarms_window_start:         Optional[datetime] = None
    alarms_window_end:           Optional[datetime] = None


class BoxTraceRequest(BaseModel):
    max_ticks:         int  = Field(50, ge=1, le=500)
    ignore_run_window: bool = False
    ignore_calendar:   bool = False


class BoxTraceTransitionEntry(BaseModel):
    tick:     int
    job_name: str
    old:      int | str
    new:      int | str
    ts:       str


class BoxTraceJobEntry(BaseModel):
    job_name:       str
    job_type:       str
    condition:      Optional[str] = None
    wave:           Optional[int] = None
    activated_tick: Optional[int] = None
    final_status:   str


class BoxTraceResponse(BaseModel):
    """POST /api/v1/assessment/boxes/{box_name}/trace — dry-run state-machine export."""
    box_name:     str
    triggered_at: str
    completed_at: Optional[str] = None
    outcome:      str
    tick_count:   int
    wave_count:   int
    jobs:         list[BoxTraceJobEntry]
    transitions:  list[BoxTraceTransitionEntry]
