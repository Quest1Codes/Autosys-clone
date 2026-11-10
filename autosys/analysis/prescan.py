"""
T26: the pre-scan -- a light, read-only summary of a stored estate, built
to replace the connectivity check's current habit of running the whole
heavy `/report` pipeline (scoring, simulation, structural analysis) just
to keep `job_count` (N5 in `llm-responses/11-questionnaire-redesign-
opus5.5.md`). No scoring, no simulation: this module only counts and
classifies.

Everything here is a pure function of already-stored `JobRow`s -- no
session, no catalog table lookups (machines/calendars/globals *defined*,
run history). The router (`app_server/routers/assessment.py`) merges this
with the handful of fields that genuinely need a session, matching the
field table in `llm-responses/11-questionnaire-redesign-opus5.5.md` §3.3.

Classification lives with the simulator (R7, same reasoning as T15), so
pre-scan's classes and the real manifest's classes can never disagree.
"""
from __future__ import annotations

import collections
import hashlib
import json
from typing import Any

from autosys.analysis.classification import classify_row
from autosys.analysis.condition_refs import condition_job_refs
from autosys.analysis.disposition import is_windows_shaped
from autosys.analysis.size_model import (
    FAMILY, OTHER_INTEGRATION, UNKNOWN_CLASSES, _GLOBAL_RE, split_machines, split_resources,
)
from autosys.db.schema import JobRow

# Every marker classify_row's `traits` can carry that is evidence of a
# credential *shape* -- the free-form flags redact_and_flag sets, plus the
# two rule-defined trait ids (see classification_rules.json's `traits`).
# The other trait ids (T-ENV-AUTOSYS, T-GLOBAL-VAR, T-WIN-PATH, ...) are
# real signals but not credential ones, and must not be counted here.
_CRED_MARKERS = frozenset({
    "inline_kv_secret", "inline_userpass_at", "inline_flag_secret", "sshpass_inline",
    "inline_userpass_flag", "inline_db_connect", "credential_via_scriptfile",
    "positional_credential_shape", "T-CRED-INLINE", "T-CRED-DB",
})


_NO_MORE = object()


def _find_cycles(deps_of: dict[str, frozenset[str]], cap: int = 20) -> tuple[int, list[list[str]]]:
    """T10 (09-buyer-acceptance-framework.md SS3): weakly-connected-component
    and chain-depth both already exist elsewhere in this report (cutover
    groups, box-wave findings) under different names -- this is the one
    piece of T10 genuinely missing: AutoSys condition chains can cycle
    (A depends on B depends on A), and an Airflow DAG cannot represent one
    at all. Flagging every such cycle by name is a real, estate-specific
    finding, not a generic migration risk statement.

    Standard iterative white/gray/black DFS over `deps_of` (job -> the
    jobs its condition references) -- iterative so a large estate's chain
    depth can never hit Python's recursion limit. Returns (total distinct
    cycles found, up to `cap` of them as node-name paths for display);
    the total is never capped, only the list shown is.
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    seen_cycles: set[frozenset] = set()
    shown: list[list[str]] = []

    for start in sorted(deps_of):
        if color.get(start, WHITE) != WHITE:
            continue
        path = [start]
        color[start] = GRAY
        stack = [iter(sorted(deps_of.get(start, ())))]
        while stack:
            nxt = next(stack[-1], _NO_MORE)
            if nxt is _NO_MORE:
                color[path.pop()] = BLACK
                stack.pop()
                continue
            state = color.get(nxt, WHITE)
            if state == WHITE:
                color[nxt] = GRAY
                path.append(nxt)
                stack.append(iter(sorted(deps_of.get(nxt, ()))))
            elif state == GRAY:
                idx = path.index(nxt)
                cycle_nodes = path[idx:]
                key = frozenset(cycle_nodes)
                if key not in seen_cycles:
                    seen_cycles.add(key)
                    if len(shown) < cap:
                        shown.append(cycle_nodes + [nxt])
            # state == BLACK: fully explored elsewhere, not a new cycle here
    return len(seen_cycles), shown


def _critical_workflows(rows: list["JobRow"], deps_of: dict[str, frozenset[str]]) -> dict[str, Any]:
    """T12 (09-buyer-acceptance-framework.md SS3) + D5 (SS4, "Dependency
    graph, critical workflows"): one row per top-level box -- a "workflow"
    in the buyer sense is a named, orchestrated flow, not a bare standalone
    job (those are already covered, at depth 0, by T4's box-nesting table).
    `job_count` is the non-box descendant count found anywhere beneath that
    root; `longest_chain` is the deepest box-nesting level reached under
    it. Business process, criticality tier, SLA, upstream/downstream
    systems and regulatory relevance are deliberately absent: none of the
    five is derivable from a JIL job definition, all five are
    customer/business facts (SS8's questionnaire covers criticality
    explicitly).

    D5 additionally needs the dependency edges *between* workflows, for the
    dependency-graph diagram: reusing `deps_of` (job -> real prerequisite
    jobs, already built once in compute_prescan's main loop) rather than a
    second condition_job_refs pass, collapsed through each job's workflow
    root. An edge only counts when both ends resolve to a named workflow
    (a top-level box) -- the same "no bare top-level job is a workflow"
    rule `job_count` applies above."""
    parent_of: dict[str, str] = {}
    is_box: dict[str, bool] = {}
    for r in rows:
        is_box[r.job_name] = (r.job_type or "CMD").upper() == "BOX"
        if r.box_name:
            parent_of[r.job_name] = r.box_name

    def root_and_depth(name: str) -> tuple[str, int]:
        depth, seen, current = 0, set(), name
        while current in parent_of and current not in seen:
            seen.add(current)
            current = parent_of[current]
            depth += 1
        return current, depth

    job_count: collections.Counter = collections.Counter()
    longest_chain: dict[str, int] = {}
    root_of: dict[str, str] = {}
    for r in rows:
        root, _ = root_and_depth(r.job_name)
        root_of[r.job_name] = root
        if (r.job_type or "CMD").upper() == "BOX":
            continue  # only real work units count toward a workflow's size
        _, depth = root_and_depth(r.job_name)
        if not is_box.get(root, False):
            continue  # a bare top-level job is not a named workflow
        job_count[root] += 1
        if depth > longest_chain.get(root, 0):
            longest_chain[root] = depth

    cross_edges: collections.Counter = collections.Counter()
    for job_name, prereqs in deps_of.items():
        job_root = root_of.get(job_name)
        if job_root is None or not is_box.get(job_root, False):
            continue
        for prereq in prereqs:
            prereq_root = root_of.get(prereq)
            if prereq_root is None or not is_box.get(prereq_root, False):
                continue
            if prereq_root != job_root:
                cross_edges[(prereq_root, job_root)] += 1

    return {
        "workflows": [
            {"name": name, "job_count": n, "longest_chain": longest_chain.get(name, 0)}
            for name, n in job_count.most_common()
        ],
        "workflow_edges": [
            {"from": a, "to": b, "jobs": n}
            for (a, b), n in sorted(cross_edges.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


_WEEKDAY_TOKENS = frozenset({"mo", "tu", "we", "th", "fr"})


def _schedule_pattern(r: JobRow) -> str:
    """T3 (09-buyer-acceptance-framework.md SS3): one schedule-pattern
    bucket per job, in priority order -- a job routinely has more than one
    scheduling mechanism set at once (e.g. days_of_week plus start_times
    is normal), so this must pick one bucket per job the same way
    classify_for_sizing picks one class, not count every field independently.

    Calendar-driven takes priority over raw day/time fields because a
    calendar overrides them operationally (AutoSys evaluates run_calendar
    before days_of_week); intraday/multi-daily take priority over a plain
    weekly/daily bucket because they are the more specific fact. "Monthly"
    is deliberately not its own bucket: in a real AutoSys estate a monthly
    pattern is expressed via a named calendar (e.g. "month_end"), which
    this function already buckets as calendar-driven -- inventing a
    separate monthly guess from no calendar data would be less honest.
    """
    if r.run_calendar or r.exclude_calendar:
        return "Calendar-driven"
    if r.start_mins:
        return "Intraday cyclic"
    start_times = [t for t in (r.start_times or "").split(",") if t.strip()]
    days = {d.strip().lower() for d in (r.days_of_week or "").split(",") if d.strip()}
    if len(start_times) > 1:
        return "Multiple daily"
    if start_times:
        if days == _WEEKDAY_TOKENS:
            return "Business-day-only"
        if days and days != {"all"}:
            return "Weekly"
        return "Daily fixed-time"
    if r.run_window:
        return "Run-window constrained"
    if r.condition and r.condition.strip():
        return "Event-only / on-demand"
    return "Unscheduled"


def _fingerprint(rows: list[JobRow]) -> str:
    """Same estate, same fingerprint, regardless of row order -- used by
    the caller (T26's §3.4) to detect whether the JIL changed between the
    pre-scan and a later run, not computed fresh each time against clock
    time or row id."""
    body = sorted((r.job_name, r.job_type) for r in rows)
    return hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


def compute_prescan(rows: list[JobRow]) -> dict[str, Any]:
    """Every field in the design's pre-scan response that's derivable from
    `rows` alone. `machines_defined`, `calendars_defined`, `globals_defined`
    and `history_jobs` are deliberately absent -- they need the machine,
    calendar, global-variable and run-history tables, which only the
    router can reach (it has the session)."""
    names = {r.job_name for r in rows}
    by_job_type: collections.Counter = collections.Counter()
    machines_named: set[str] = set()
    # T6 (09-buyer-acceptance-framework.md SS3): named-machine assigned-job
    # counts, same shape as T5's calendars_by_name and T8's resources_by_name.
    # NOT OS/agent-version/agent-support-status/network-zone -- those live on
    # the machine's own insert_machine: definition, in the separate machines
    # table (models/machine.py), same gap pattern as T5's calendar dates and
    # T8's resource capacity: machine_repo, reachable only with a session,
    # fills machines_defined; a JIL job-rows upload never carries it.
    machines_by_name: dict[str, int] = collections.Counter()
    calendars_named: set[str] = set()
    # T5 (09-buyer-acceptance-framework.md SS3): per-calendar-name
    # referencing-job counts, split by run_calendar vs exclude_calendar --
    # both JIL attributes on Job itself, so this needs no new input beyond
    # the JIL already loaded. Deliberately NOT the calendar's actual date
    # list or a cron-expressibility verdict: those live in the separate
    # `calendars` DB table (models/calendar.py), which a JIL upload never
    # carries -- out of this function's reach, and out of scope for a plain
    # JIL-only assessment until that table's data is an accepted input too.
    calendars_by_name: dict[str, dict[str, int]] = {}
    globals_named: set[str] = set()
    # T7 (09-buyer-acceptance-framework.md SS3): named-global-variable
    # referencing-job counts -- a job whose command/std_out/std_err/std_in
    # contains `$$NAME` is a *reader* of that value at run time. Real
    # AutoSys has no comparable job-attribute shape for *writing* a global
    # (that happens via a `sendevent -E SET_GLOBAL` command invocation, a
    # free-form shape this codebase has no existing detection rule for --
    # see classification_rules.json's T-GLOBAL-VAR, which only matches the
    # `$$NAME` read shape). Writer/reader split, update mechanism and
    # cross-job-signal verdict are therefore a stated gap, not a guess;
    # value and ownership are questionnaire inputs (SS8).
    globals_by_name: dict[str, int] = collections.Counter()
    clock_jobs = 0
    clock_no_tz = 0
    dangling_refs: set[str] = set()
    credential_jobs = 0
    windows_jobs = 0
    mainframe_native = 0
    unclassified = 0
    jobs_with_app_or_group = 0
    families: dict[str, dict[str, int]] = collections.defaultdict(lambda: {"wrapper": 0, "native": 0})
    # T10: real (non-dangling) job->prerequisite edges, for cycle detection
    # after this loop -- built here since condition_job_refs is already
    # being called per row for dangling_refs; no second parse pass.
    deps_of: dict[str, frozenset[str]] = {}
    schedule_patterns: collections.Counter = collections.Counter()
    # T8 (S3 virtual resources & concurrency): named-resource consuming-job
    # counts, same shape as calendars_by_name. NOT the resource's own total
    # capacity (max_load on the resource DEFINITION, models/resource.py's
    # VirtualResource) -- that lives in the separate virtual_resources
    # table, same gap pattern as T5's calendar dates. job_load defaults to
    # 1 on every job regardless of whether concurrency control is actually
    # configured, so max_load_jobs counts only jobs that explicitly set a
    # ceiling -- the real signal that someone configured this.
    resources_by_name: dict[str, int] = collections.Counter()
    max_load_jobs = 0

    for r in rows:
        jt = (r.job_type or "CMD").upper()
        by_job_type[jt] += 1
        schedule_patterns[_schedule_pattern(r)] += 1
        for m in split_machines(r.machine):
            machines_named.add(m)
            machines_by_name[m] += 1
        for cal, kind in ((r.run_calendar, "run"), (r.exclude_calendar, "exclude")):
            if cal and cal.strip():
                name = cal.strip()
                calendars_named.add(name)
                entry = calendars_by_name.setdefault(name, {"run_jobs": 0, "exclude_jobs": 0})
                entry[f"{kind}_jobs"] += 1
        job_globals: set[str] = set()
        for text in (r.command, r.std_out_file, r.std_err_file, r.std_in_file):
            if text:
                job_globals.update(_GLOBAL_RE.findall(text))
        globals_named.update(job_globals)
        for g in job_globals:
            globals_by_name[g] += 1
        if r.start_times or r.start_mins:
            clock_jobs += 1
            if not r.timezone:
                clock_no_tz += 1
        refs = condition_job_refs(r.condition)
        if refs:
            real_refs = refs & names
            if real_refs:
                deps_of[r.job_name] = real_refs
            for ref in refs:
                if ref not in names:
                    dangling_refs.add(ref)
        if r.application or r.sub_application or r.group:
            jobs_with_app_or_group += 1
        for res in split_resources(r.resources):
            resources_by_name[res] += 1
        if r.max_load is not None:
            max_load_jobs += 1

        if jt == "BOX":
            continue  # boxes carry no command, no class, no family membership

        result = classify_row(r)
        cls = result["class"]
        if cls == "unclassified":
            unclassified += 1
        if cls == "mainframe_native":
            mainframe_native += 1
        if _CRED_MARKERS.intersection(result["traits"]):
            credential_jobs += 1
        if is_windows_shaped(r.command):
            windows_jobs += 1
        family, kind = FAMILY.get(cls, (OTHER_INTEGRATION.get(cls), None))
        if family and kind:
            families[family][kind] += 1

    cycle_count, cycles_shown = _find_cycles(deps_of)
    workflow_data = _critical_workflows(rows, deps_of)

    return {
        "job_count": len(rows),
        "non_box": sum(1 for r in rows if (r.job_type or "CMD").upper() != "BOX"),
        "by_job_type": dict(by_job_type),
        "cycle_count": cycle_count,
        "schedule_patterns": dict(schedule_patterns),
        "resources": [
            {"name": name, "consuming_jobs": n}
            for name, n in sorted(resources_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "max_load_jobs": max_load_jobs,
        "cycles": cycles_shown,
        "machines_named": len(machines_named),
        "machines": [
            {"name": name, "assigned_jobs": n}
            for name, n in sorted(machines_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "calendars_named": len(calendars_named),
        "calendars": [
            {"name": name, "run_jobs": e["run_jobs"], "exclude_jobs": e["exclude_jobs"]}
            for name, e in sorted(
                calendars_by_name.items(),
                key=lambda kv: (-(kv[1]["run_jobs"] + kv[1]["exclude_jobs"]), kv[0]),
            )
        ],
        "globals_named": len(globals_named),
        "globals": [
            {"name": name, "referencing_jobs": n}
            for name, n in sorted(globals_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "workflows": workflow_data["workflows"],
        "workflow_edges": workflow_data["workflow_edges"],
        "clock_jobs": clock_jobs,
        "clock_no_tz": clock_no_tz,
        "dangling_refs": len(dangling_refs),
        "credential_jobs": credential_jobs,
        "windows_jobs": windows_jobs,
        "mainframe_native": mainframe_native,
        "families": {k: dict(v) for k, v in families.items()},
        "unclassified": unclassified,
        "jobs_with_app_or_group": jobs_with_app_or_group,
        "fingerprint": _fingerprint(rows),
    }
