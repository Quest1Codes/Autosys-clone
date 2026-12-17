"""
Canonical alarm names, shared by the simulator and the alarm-history import.

One alarm gets one name. The simulator (autosys/models/enums.py ``AlarmType``)
writes ``ALARM_IF_FAIL``, ``MAX_RUN_ALARM`` and ``MIN_RUN_ALARM``; AutoSys
itself calls the same alarms ``JOBFAILURE``, ``MAXRUNALARM`` and
``MINRUNALARM``. Without a mapping the dashboard and any per-type logic would
see two different alarms for one event. The simulator's names are canonical
because they are what the rest of this code base already stores and matches.

Source of the code table: Broadcom, "Alarms", AutoSys Workload Automation 12.0
reference (techdocs.broadcom.com, .../12-0/reference/ae-system-states/
alarms.html, last updated 2024-07-18). A client on another AutoSys version may
number or name things differently; their ``ujo_intcodes`` export, passed to
``canonical_alarm_type`` as ``names``, takes precedence over this table.
"""
from __future__ import annotations

from typing import Mapping, Optional

# AutoSys alarm number -> AutoSys alarm name.
BROADCOM_ALARM_CODES: dict[int, str] = {
    501: "FORKFAIL", 502: "MINRUNALARM", 503: "JOBFAILURE", 505: "MAX_RETRYS",
    506: "STARTJOBFAIL", 507: "EVENT_HDLR_ERROR", 508: "EVENT_QUE_ERROR",
    509: "JOBNOT_ONICEHOLD", 510: "MAXRUNALARM", 512: "RESOURCE",
    513: "MISSING_HEARTBEAT", 514: "CHASE", 516: "DATABASE_COMM",
    518: "VERSION_MISMATCH", 519: "DB_ROLLOVER", 520: "EP_ROLLOVER",
    521: "EP_SHUTDOWN", 522: "EP_HIGH_AVAIL", 523: "DB_PROBLEM",
    524: "DUPLICATE_EVENT", 525: "INSTANCE_UNAVAILABLE", 526: "AUTO_PING",
    529: "EXTERN_DEPS_ERROR", 532: "MACHINE_UNAVAILABLE",
    533: "SERVICEDESK_FAILURE", 534: "UNINOTIFY_FAILURE",
    535: "CPI_JOBNAME_INVALID", 536: "CPI_UNAVAILABLE", 537: "MUST_START_ALARM",
    538: "MUST_COMPLETE_ALARM", 539: "WAIT_REPLY_ALARM", 540: "KILLJOBFAIL",
    541: "SENDSIGFAIL", 542: "REPLY_RESPONSE_FAIL", 543: "RETURN_RESOURCE_FAIL",
    544: "RESTARTJOBFAIL", 545: "APP_SERVER_SHUTDOWN", 546: "JOBNOT_ONNOEXEC",
    547: "QUEUEDJOB_STARTFAIL", 548: "DBMAINT_FAILURE",
    549: "MACHINE_DISKTHRESHOLD", 550: "SUSPENDJOBFAIL", 551: "RESUMEJOBFAIL",
    552: "JOBTERMINATED", 553: "TELEMETRY_FAILURE",
}

# AutoSys name -> the simulator's name for the same alarm. Every AutoSys name
# not listed here is kept as is.
_TO_SIMULATOR: dict[str, str] = {
    "JOBFAILURE":    "ALARM_IF_FAIL",
    "MAXRUNALARM":   "MAX_RUN_ALARM",
    "MINRUNALARM":   "MIN_RUN_ALARM",
    "JOBTERMINATED": "ALARM_IF_TERMINATED",
}

_FROM_SIMULATOR: dict[str, str] = {v: k for k, v in _TO_SIMULATOR.items()}


def autosys_name(canonical: str) -> str:
    """AutoSys's own name for a canonical alarm type (``ALARM_IF_FAIL`` ->
    ``JOBFAILURE``), so a reader can map back to the client's system. Types the
    two share are returned unchanged."""
    return _FROM_SIMULATOR.get(canonical, canonical)


# Longest value AlarmRow.alarm_type holds.
MAX_LEN = 32


def canonical_alarm_type(
    raw, names: Optional[Mapping[int, str]] = None,
) -> Optional[str]:
    """Return the one canonical name for an alarm given as a number or a name.

    ``names`` is the code table to use instead of the built-in one (the
    client's ``ujo_intcodes``). A number missing from the table becomes
    ``ALARM_<n>``. Returns ``None`` for an empty value.
    """
    s = str(raw if raw is not None else "").strip()
    if not s:
        return None
    table = BROADCOM_ALARM_CODES if names is None else names
    name = table.get(int(s), f"ALARM_{int(s)}") if s.isdigit() else s
    name = name.upper()
    return _TO_SIMULATOR.get(name, name)[:MAX_LEN]
