"""
AI-delivery route effort estimate — human hours, not token usage.

Why this exists, and why it is not `complexity.py`'s `EFFORT_HOURS`
--------------------------------------------------------------------
That model multiplies a per-tier hour range by raw job count: every L job
costs the same hours as every other L job, independently. Summed across a
4,500-job estate that reads as several developer-years, because it prices
the estate as if a person hand-wrote every DAG from nothing -- the same
"several years" problem Micheal flagged (2026-11-10): this migration is
AI-assisted (Orbiter mechanical conversion, Otto-assisted redesign), so
pricing it at hand-coding rates is not conservative, it is wrong.

This module prices by **route and pattern**, reusing `ai_token_estimate.
compute_token_budget()`'s own routing (`route_job`) and pattern clustering
(`pattern_key`) rather than re-deriving a second partition that could
drift from the token-budget numbers the report already shows elsewhere
(the project's own rule: "reuse that partition, do not invent a second
one"). A repeat of an already-seen pattern (`PATTERN_ADAPTATION`) costs
far less than the first job of that pattern (`PATTERN_DESIGN`) -- the
same amortisation the token-budget model already prices, now also priced
in human hours.

Epistemic status
-----------------
Every rate below is an **expert-judgment estimate**, not a measurement --
no pilot has run yet (`08-timing-pilot-design.md`). Same status as
`ai_token_estimate.py`'s own token bands and the old `effort_model.py`'s
per-tier ranges before it: AACE 18R-97 Class 4/5-equivalent (complete
scope definition, no design definition, no measured velocity). The
`architect_estimate` module (separate, in `autosys_report`) can apply a
small, bounded, multi-pass-judgment adjustment on top of this base; it
cannot invent a base where none exists, and this module is that base.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict

from autosys.analysis.ai_token_estimate import (
    AITokenBudgetSummary,
    AITokenEstimate,
    ROLE_PATTERN_DESIGN,
    ROUTE_ARCHITECTURE_WITH_OTTO,
    ROUTE_ORBITER_FIRST,
    ROUTE_ORBITER_WITH_OTTO_REVIEW,
    ROUTE_OTTO_ASSISTED_REDESIGN,
)

CONFIDENCE = "LOW"
CALIBRATION_STATUS = "NOT_CALIBRATED"

DISCLAIMER = (
    "Expert-judgment hours by AI-delivery route -- an AACE 18R-97 Class 4/5-equivalent "
    "planning range (complete scope definition, no design definition, no pilot-measured "
    "velocity yet), not a quote or a contractual commitment. Replace with observed hours "
    "once a real pilot has run (see the timing pilot design)."
)


@dataclass(frozen=True)
class HourBand:
    min_hours: float
    max_hours: float

    def __add__(self, other: "HourBand") -> "HourBand":
        return HourBand(self.min_hours + other.min_hours, self.max_hours + other.max_hours)

    def __mul__(self, n: float) -> "HourBand":
        return HourBand(self.min_hours * n, self.max_hours * n)


# ---------------------------------------------------------------------------
# Route/role hour bands. Every route here is strictly cheaper per job than
# the next, by construction (the route-rate-sanity guard below checks this
# holds, not just asserts it) -- a mechanical review is minutes, a from-
# scratch architecture redesign is days, and nothing in between is priced
# as if it were either end.
# ---------------------------------------------------------------------------

# Orbiter converts the job mechanically; a human reviews and accepts.
# "Minutes per job, not hours" -- the plan's own framing for this route.
REVIEW_ONLY_BAND = HourBand(0.1, 0.25)
# An M-tier job Orbiter could not convert alone (the ~30% documented
# review-needed share -- see ai_token_estimate.ORBITER_REVIEW_FRACTION):
# review plus a targeted correction, not a redesign.
OTTO_REVIEWED_BAND = HourBand(0.5, 1.5)

# First-of-pattern: human-led design, Otto-accelerated drafting.
PATTERN_DESIGN_HOURS: Dict[str, HourBand] = {
    ROUTE_OTTO_ASSISTED_REDESIGN: HourBand(8, 20),
    ROUTE_ARCHITECTURE_WITH_OTTO: HourBand(20, 50),
}
# Repeat of an already-designed pattern: adapt, don't redesign.
PATTERN_ADAPTATION_HOURS: Dict[str, HourBand] = {
    ROUTE_OTTO_ASSISTED_REDESIGN: HourBand(2, 4),
    ROUTE_ARCHITECTURE_WITH_OTTO: HourBand(4, 10),
}

# Route-rate-sanity guard (plan SS6): every design-tier rate must be
# strictly higher than every review-tier rate, and no band may be zero --
# a rate table edit that breaks either invariant is a real bug, caught at
# import time rather than in a report render months later.
assert REVIEW_ONLY_BAND.max_hours < OTTO_REVIEWED_BAND.min_hours, "review band must stay below Otto-reviewed band"
assert OTTO_REVIEWED_BAND.max_hours < min(b.min_hours for b in PATTERN_ADAPTATION_HOURS.values()), \
    "Otto-reviewed band must stay below every pattern-adaptation band"
assert all(b.min_hours < PATTERN_DESIGN_HOURS[r].min_hours for r, b in PATTERN_ADAPTATION_HOURS.items()), \
    "adaptation band must stay below its own route's design band"
assert all(b.min_hours > 0 for b in (
    REVIEW_ONLY_BAND, OTTO_REVIEWED_BAND, *PATTERN_DESIGN_HOURS.values(), *PATTERN_ADAPTATION_HOURS.values(),
)), "no route/role band may be zero -- every route costs real review time"


@dataclass
class RouteEffortSummary:
    min_hours: float
    max_hours: float
    confidence: str = CONFIDENCE
    calibration_status: str = CALIBRATION_STATUS
    by_route: Dict[str, Dict[str, float]] = field(default_factory=dict)
    disclaimer: str = DISCLAIMER


def _hours_for(est: AITokenEstimate) -> HourBand:
    """The same route+role this job already got from `compute_token_budget`
    (not re-derived), mapped to an hour band instead of a token band.
    `est.max_tokens > 0` on the Otto-review route is compute_token_budget's
    own signal that this particular M-tier job was one of the ~30% sampled
    for Otto review, rather than Orbiter-converted outright -- the same
    test that function uses to pick a token band, reused here so the two
    models can never disagree about which jobs got reviewed."""
    if est.route in (ROUTE_ORBITER_FIRST, ROUTE_ORBITER_WITH_OTTO_REVIEW):
        if est.route == ROUTE_ORBITER_WITH_OTTO_REVIEW and est.max_tokens > 0:
            return OTTO_REVIEWED_BAND
        return REVIEW_ONLY_BAND
    table = PATTERN_DESIGN_HOURS if est.role == ROLE_PATTERN_DESIGN else PATTERN_ADAPTATION_HOURS
    return table[est.route]


def compute_effort_by_route(token_budget: AITokenBudgetSummary) -> RouteEffortSummary:
    """Human-hour planning range by AI-delivery route, built on the exact
    per-job route/role `compute_token_budget()` already assigned -- this
    function prices those same assignments in hours, it does not
    reclassify a single job. Conversion/review work only: testing,
    decisions, platform build, cutover and remediation are a separate,
    non-AI-discounted floor (see `autosys_report`'s effort-chapter
    builder, which adds them from facts this module has no reach to --
    `risk.*`/`size.*` are report-side facts, not estate-analysis ones).
    """
    by_route: Dict[str, Dict[str, float]] = {}
    total_min = total_max = 0.0

    for est in token_budget.by_job.values():
        band = _hours_for(est)
        total_min += band.min_hours
        total_max += band.max_hours
        r = by_route.setdefault(est.route, {"jobs": 0, "min_hours": 0.0, "max_hours": 0.0})
        r["jobs"] += 1
        r["min_hours"] += band.min_hours
        r["max_hours"] += band.max_hours

    return RouteEffortSummary(min_hours=total_min, max_hours=total_max, by_route=by_route)
