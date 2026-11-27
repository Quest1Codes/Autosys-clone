"""
Condition evaluator — the dependency engine of AutoSys.

This module is the bridge between the JIL condition language and the
Scheduler ACE's job activation logic.  It answers one question:

    "Given the current status of all jobs, is this job's condition satisfied?"

If yes, the Event Processor transitions the job to STARTING.
If no, the event is dropped and the job stays in its current state until a
future status-change event re-triggers the check.

Condition language recap
------------------------
Conditions are JIL expressions evaluated by the recursive-descent parser in
``autosys/parser/condition_parser.py``.  This module is a thin wrapper:

    condition_str = "success(extract_sales) & success(generate_report)"
    statuses = {"extract_sales": "SUCCESS", "generate_report": "FAILURE"}
    is_satisfied(condition_str, statuses)  →  False

Built-in status predicates:
    success(job)    →  job.status == SUCCESS
    failure(job)    →  job.status == FAILURE
    terminated(job) →  job.status == TERMINATED
    done(job)       →  job.status in {SUCCESS, FAILURE, TERMINATED}
    running(job)    →  job.status == RUNNING
    notrunning(job) →  job.status not in {STARTING, RUNNING}

Boolean operators:
    &   AND  (higher precedence — binds tighter than |)
    |   OR

Examples
--------
    "success(a)"                                    →  a finished OK
    "success(a) & success(b)"                       →  both finished OK
    "success(a) | success(b)"                       →  at least one OK
    "success(a) & (success(b) | failure(b))"        →  a OK and b is done
    "done(extract_sales)"                           →  extract finished (OK or failed)
    "success(box) & value(RUN_DATE) = \"20260625\"" →  box OK and global var set
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from loguru import logger

from autosys.parser.condition_parser import (
    parse_condition,
    evaluate,
    list_job_dependencies,
    ConditionSyntaxError as ConditionParseError,
)
from autosys.scheduler.state_machine import _norm_status


def is_satisfied(
    condition_str: Optional[str],
    job_statuses: dict[str, str],
    globals_dict: Optional[dict[str, str]] = None,
    date_conditions: bool = False,
    today_str: Optional[str] = None,
    job_exitcodes: Optional[dict[str, int]] = None,
    job_last_times: Optional[dict[str, Optional[datetime]]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """
    Return True if *condition_str* is satisfied given the current *job_statuses*.

    Parameters
    ----------
    condition_str:
        The raw JIL condition string from the job definition, e.g.
        ``"success(extract_sales) & success(generate_report)"``.
        ``None`` or empty string means "no condition" → always satisfied.
    job_statuses:
        A mapping of ``{job_name: status_string}`` for every job currently
        in the system.  The evaluator looks up job names from this dict.
    globals_dict:
        Optional ``{name: value}`` dict of AutoSys global variables.
        Required for ``value(GLOBAL) = "x"`` conditions to work correctly.
    job_exitcodes:
        Optional ``{job_name: exit_code}`` dict of each job's most recent
        run.  Required for ``exitcode(job) = N`` conditions to work
        correctly; see ``autosys.db.repository.runs.latest_exit_codes()``.
    job_last_times:
        Optional ``{job_name: last_end}`` dict.  Required for lookback
        predicates like ``success(job, 12.00)`` to work correctly; see
        ``build_last_times_snapshot()``.
    now:
        Current time; required for lookback predicates.
    date_conditions:
        If True, only consider job statuses for jobs that ran *today*.
        Any job whose last_run_date != today is treated as INACTIVE for
        condition evaluation purposes.
    today_str:
        Today's date as "YYYY-MM-DD".  Used when date_conditions=True.

    Returns
    -------
    bool
        True  → condition is met, the job can be activated.
        False → condition is not met, the job must keep waiting.

    Notes
    -----
    Undefined job names in the condition expression evaluate to False for
    all predicates (a job that doesn't exist is never SUCCESS, FAILURE, etc.).
    This mirrors real AutoSys behaviour — a typo in a condition expression
    will silently prevent the job from ever starting.
    """
    if not condition_str:
        return True

    # If date_conditions is active, mask out statuses for jobs that haven't
    # run today — treat them as INACTIVE.
    effective_statuses = job_statuses
    if date_conditions and today_str:
        effective_statuses = {
            name: (status if _ran_today(name, status, today_str) else "INACTIVE")
            for name, status in job_statuses.items()
        }

    try:
        node = parse_condition(condition_str)
        result = evaluate(
            node, effective_statuses,
            global_vars=globals_dict, job_exitcodes=job_exitcodes,
            job_last_times=job_last_times, now=now,
        )
        logger.debug(
            "Condition {!r} → {}  (given {} job statuses)",
            condition_str, result, len(job_statuses),
        )
        return result
    except ConditionParseError as exc:
        # Malformed condition → treat as unsatisfied and warn.
        # Real AutoSys raises an alarm in this case.
        logger.warning(f"Condition parse error for {condition_str!r}: {exc} — treating as unsatisfied")
        return False
    except Exception as exc:
        logger.error(f"Unexpected error evaluating condition {condition_str!r}: {exc}")
        return False


def referenced_job_names(condition_str: Optional[str]) -> set[str]:
    """
    Return the set of job names referenced by *condition_str*.

    Used by BoxManager to decide whether an INACTIVE child can still
    possibly activate: if every job its condition references is already
    terminal (or doesn't exist at all) and the condition is still False,
    nothing left in the system can ever make it True — e.g. an alert job
    with ``condition: failure(x)`` once ``x`` has already reached SUCCESS.
    """
    if not condition_str:
        return set()
    try:
        return set(list_job_dependencies(parse_condition(condition_str)))
    except ConditionParseError:
        return set()


def _ran_today(job_name: str, status: str, today_str: str) -> bool:
    """
    Placeholder: in a full implementation this would check job_runs.run_date.
    For now we conservatively keep the current status (don't mask it).
    Only INACTIVE jobs are definitively 'not run today'.
    """
    return status != "INACTIVE"


def build_status_snapshot(session, names: Optional[set[str]] = None) -> dict[str, str]:
    """
    Build a {job_name: status} snapshot of every job in the DB.

    The Event Processor calls this once per tick so that all condition
    evaluations within a single tick see a consistent snapshot.  This
    matches how the real AutoSys EPS batches events: it reads the world
    state at the START of a tick, processes all queued events against that
    snapshot, then writes back the resulting state changes in one pass.

    Parameters
    ----------
    session:
        An open SQLAlchemy Session.

    names:
        Optional set of job names to restrict the snapshot to. Conditions look
        jobs up by exact name, so a snapshot holding just the names a set of
        conditions references (see ``referenced_job_names``) evaluates them
        identically while reading a handful of rows instead of the estate.

    Returns
    -------
    dict[str, str]
        Maps ``job_name → status`` for every row in the ``jobs`` table
        (or for *names*, when given).
    """
    from autosys.db.repository import jobs as job_repo
    rows = job_repo.list_status_only(session, names)
    return {job_name: _norm_status(status) for job_name, status in rows}


def build_exitcode_snapshot(session, names: Optional[set[str]] = None) -> dict[str, Optional[int]]:
    """
    Build a {job_name: exit_code} snapshot from each job's most recent run.

    Companion to ``build_status_snapshot()`` — pass the result as
    ``job_exitcodes=`` to ``is_satisfied()`` so ``exitcode(job) = N``
    conditions (and the ``e(job) = N`` shorthand) can resolve. *names*
    restricts it as in ``build_status_snapshot``.
    """
    from autosys.db.repository import runs as run_repo
    return run_repo.latest_exit_codes(session, names)


def build_last_times_snapshot(session, names: Optional[set[str]] = None) -> dict[str, Optional[datetime]]:
    """
    Build a {job_name: last_end} snapshot for lookback predicates.

    Companion to ``build_status_snapshot()`` — pass the result as
    ``job_last_times=`` (together with ``now=``) to ``is_satisfied()`` so
    lookback predicates like ``success(job, 12.00)`` can resolve. *names*
    restricts it as in ``build_status_snapshot``.
    """
    from autosys.db.repository import jobs as job_repo
    return dict(job_repo.last_end_times(session, names))
