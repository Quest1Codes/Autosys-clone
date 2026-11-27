"""
Jobs router — GET jobs, POST sendevent (STARTJOB/KILLJOB/hold/ice/...).

V1 removed sendevent outright because it was reachable by anyone with zero
login (AUTOSYS_AUTH_ENABLED defaulted false, with a well-known default
admin/admin fallback). That was the actual problem, not "a UI to run jobs
in a sandbox simulator" -- V2 fixed auth for real (see auth.py: enabled by
default, no baked-in users or JWT secret, and the real serve entrypoint
refuses to start misconfigured), so this is restored here requiring the
"operator" or "admin" role via require_role() below, same as before V1.

DELETE /{job_name} stays removed: deleting an already-imported job
definition is a different class of action from running it, and wasn't
part of what V2 was asked to bring back. JIL import
(autosys/app_server/routers/jil.py) remains the write path for adding
definitions.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from autosys.app_server.deps    import get_session, get_current_user, CurrentUser
from autosys.app_server.schemas import (
    JobResponse, JobDetailResponse,
    SendEventRequest, SendEventResponse,
)
from autosys.db.repository import jobs as job_repo, events as event_repo, runs as run_repo
from autosys.models.event  import Event
from autosys.models.job    import JobStatus

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


def _status_name(val) -> str:
    """Convert an integer or string status to its canonical string name."""
    if isinstance(val, int):
        try:
            return JobStatus(val).name
        except ValueError:
            return "INACTIVE"
    return str(val) if val else "INACTIVE"


def _row_to_response(row) -> JobResponse:
    return JobResponse(
        job_name      = row.job_name,
        job_type      = row.job_type or "CMD",
        status        = row.status if row.status is not None else JobStatus.INACTIVE.value,
        machine       = row.machine,
        box_name      = row.box_name,
        condition     = row.condition,
        owner         = row.owner,
        command       = row.command,
        alarm_if_fail = bool(row.alarm_if_fail),
        last_start    = row.last_start,
        last_end      = row.last_end,
        last_run_date = row.last_run_date,
    )


def _row_to_detail(row) -> JobDetailResponse:
    import json as _json
    def _load_list(v):
        if not v:
            return []
        try:
            return _json.loads(v)
        except Exception:
            return [x.strip() for x in v.split(",") if x.strip()]

    return JobDetailResponse(
        job_name           = row.job_name,
        job_type           = row.job_type or "CMD",
        status             = row.status if row.status is not None else JobStatus.INACTIVE.value,
        machine            = row.machine,
        box_name           = row.box_name,
        condition          = row.condition,
        owner              = row.owner,
        command            = row.command,
        alarm_if_fail      = bool(row.alarm_if_fail),
        last_start         = row.last_start,
        last_end           = row.last_end,
        last_run_date      = row.last_run_date,
        start_times        = _load_list(row.start_times),
        days_of_week       = _load_list(row.days_of_week),
        run_calendar       = row.run_calendar,
        exclude_calendar   = row.exclude_calendar,
        n_retrys           = row.n_retrys or 0,
        max_run_alarm      = row.max_run_alarm or 0,
        min_run_alarm      = row.min_run_alarm or 0,
        term_run_time      = row.term_run_time or 0,
        alarm_if_terminated= bool(row.alarm_if_terminated),
        description        = row.description,
        std_out_file       = row.std_out_file,
        std_err_file       = row.std_err_file,
    )


@router.get("", response_model=list[JobResponse])
def list_jobs(
    status:  Optional[str] = Query(None, description="Filter by status e.g. RUNNING"),
    box:     Optional[str] = Query(None, description="Filter to children of this BOX"),
    pattern: Optional[str] = Query(None, description="Glob pattern e.g. etl_%"),
    session: Session       = Depends(get_session),
    _user:   CurrentUser   = Depends(get_current_user),
):
    """List all jobs, with optional filters."""
    if pattern:
        rows = job_repo.search(session, pattern)
    elif box:
        rows = job_repo.get_children(session, box)
    else:
        rows = job_repo.list_all(session)

    if status:
        try:
            status_int = JobStatus[status.upper()].value
        except KeyError:
            status_int = int(status)
        rows = [r for r in rows if (r.status or JobStatus.INACTIVE.value) == status_int]

    return [_row_to_response(r) for r in rows]


@router.get("/{job_name}", response_model=JobDetailResponse)
def get_job(
    job_name: str,
    session:  Session     = Depends(get_session),
    _user:    CurrentUser = Depends(get_current_user),
):
    """Get full detail for a single job."""
    row = job_repo.get_row(session, job_name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_name}' not found")
    return _row_to_detail(row)


#: Events that make a job run, and so write a run row in dry-run mode.
RUN_STARTING_EVENTS = {"STARTJOB", "FORCE_STARTJOB"}


@router.post("/{job_name}/sendevent", response_model=SendEventResponse,
             status_code=status.HTTP_202_ACCEPTED)
def sendevent(
    job_name: str,
    body:     SendEventRequest,
    request:  Request,
    session:  Session     = Depends(get_session),
    user:     CurrentUser = Depends(get_current_user),
):
    """
    Enqueue an event for a job.

    Examples: STARTJOB, KILLJOB, FORCE_STARTJOB, JOB_ON_HOLD, JOB_OFF_HOLD,
              JOB_ON_ICE, JOB_OFF_ICE, CHANGE_STATUS

    ``SET_GLOBAL`` is not accepted here — it targets a global variable, not
    a job, and doesn't fit this job-scoped URL; use ``PUT /globals/{name}``
    instead.

    For ``CHANGE_STATUS``, ``body.attribute`` carries the new status name
    (e.g. ``"SUCCESS"``).
    """
    user.require_role("operator", "admin")

    allowed = {
        "STARTJOB", "FORCE_STARTJOB", "KILLJOB",
        "JOB_ON_HOLD", "HOLD_JOB", "JOB_OFF_HOLD", "JOB_ON_ICE", "JOB_OFF_ICE",
        "CHANGE_STATUS", "CHECK_HEARTBEAT",
    }
    if body.event_type.upper() not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown event type '{body.event_type}'. Allowed: {sorted(allowed)}",
        )

    row = job_repo.get_row(session, job_name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_name}' not found")

    event_type = body.event_type.upper()

    # Real run history and simulated runs are kept apart (see the matching
    # check in routers/history.py, which refuses an import once simulated rows
    # exist). In dry-run mode STARTJOB / FORCE_STARTJOB complete instantly and
    # are recorded as simulated runs, which would mix generated data into an
    # estate whose risk numbers now rest on real history. Refused here, not
    # only greyed out in the UI, so the API and CLI-driven clients get the same
    # answer. Not applied to real-execution mode, where runs are genuine.
    if (
        event_type in RUN_STARTING_EVENTS
        and getattr(request.app.state, "dry_run", True)
        and run_repo.has_runs_from(session, "imported")
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Real run history has been imported for this estate, so simulated runs "
                "are disabled to avoid mixing generated data with it. Clear the estate "
                "and re-import the JIL if you need simulated data instead."
            ),
        )

    event_kwargs: dict = dict(event_type=event_type, job_name=job_name, source="api")
    if event_type == "CHANGE_STATUS":
        if not body.attribute:
            raise HTTPException(
                status_code=400,
                detail="CHANGE_STATUS requires 'attribute' to be set to the new status name.",
            )
        try:
            event_kwargs["new_status"] = JobStatus[body.attribute.upper()].value
        except KeyError:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown status {body.attribute!r}. Valid: {[s.name for s in JobStatus]}",
            )

    try:
        ev = Event(**event_kwargs)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    event_repo.enqueue(session, ev)

    return SendEventResponse(
        event_id   = ev.event_id,
        event_type = ev.event_type,
        job_name   = ev.job_name,
        queued_at  = ev.created_at,  # the event's actual (UTC) enqueue time, not a fresh local one
    )
