"""Execution report event models: one report per pair attempt, one leg report per leg.

An ``ExecutionReport`` is published on the bus by ``ArbExecutionService`` for
every fired ``ArbSignal`` it consumes, whatever the outcome: the planned order
set of observation mode, an attempted order set on the venues, or a preflight
skip. Every leg is snapshotted in its own ``ExecutionLegReport`` and every leg
is recorded independently, so a partial or ambiguous multi-venue attempt stays
visible as reported exposure instead of a rolled-back whole.

Identity and money fields are Parquet-friendly on purpose: venue order ids are
normalized to ``oid_text`` (never an ``int | str`` union) and every numeric field
is an optional ``Decimal`` at its natural scale — probability prices, contract
sizes and USDC notionals — so the generic parquet sink can round-trip a report
without a new storage subsystem.
"""

from decimal import Decimal
from typing import Literal

from msgspec import Struct

from src.common.models import Venue
from src.execution.models import Direction

ExecutionLegStatus = Literal[
    "planned", "filled", "partial", "resting", "pending", "error", "unknown"
]
"""Outcome of a single leg's order.

``planned`` means the leg was costed but never submitted (observation mode, or
a report published before submission); ``unknown`` means the submission's
outcome could not be established, e.g. an ambiguous transport failure.
"""

ExecutionReportStatus = Literal["planned", "filled", "partial", "error", "skipped", "unknown"]
"""Outcome of the whole pair attempt.

``skipped`` covers a report published without any order being built (a
preflight gate), ``unknown`` an attempt whose outcome could not be established.
"""

ExposureAction = Literal["detected", "completed", "unwound", "halted", "failed"]
"""What the service did about a pair's unmatched exposure.

``detected`` records the exposure a settled attempt left behind, ``completed``
and ``unwound`` the repair outcome, ``halted`` the global breaker trip, and
``failed`` a repair that could not be completed.
"""

ExposureStatus = Literal["flat", "partial", "error", "unknown"]
"""The pair's exposure state after the action.

``flat`` means every leg's residual is zero, so the pair is tradable again.
"""


class ExecutionLegReport(Struct, frozen=True):
    """One leg's request and its independently captured outcome.

    ``requested_size``/``price``/``requested_notional`` are the leg's planned
    request (``price`` is the top ask the leg was quoted at, ``requested_notional``
    is ``requested_size × price``); ``requested_size`` and ``requested_notional``
    are null while the leg is only costed, before the planner has derived a
    quantity. ``oid_text`` is the venue order id normalized to a string and
    ``client_order_id`` the cloid the submission carried, while
    ``filled_size``/``avg_price`` are the venue's own fill numbers. ``error``
    keeps the venue rejection or transport failure text.
    ``submitted_ts_ms``/``resolved_ts_ms`` bracket the leg's submission, and are
    both null for a leg that was never submitted.
    """

    venue: Venue
    asset_id: str
    requested_size: Decimal | None
    price: Decimal | None
    requested_notional: Decimal | None
    status: ExecutionLegStatus
    direction: Direction = "buy"
    oid_text: str | None = None
    client_order_id: str | None = None
    filled_size: Decimal | None = None
    avg_price: Decimal | None = None
    error: str | None = None
    submitted_ts_ms: int | None = None
    resolved_ts_ms: int | None = None


class ExecutionReport(Struct, frozen=True):
    """One pair attempt: every configured leg plus the pair-level outcome.

    ``detected_ts_ms`` is the triggering signal's detection stamp, so a report
    is partitioned and correlated by the same clock as its signal;
    ``started_ts_ms``/``completed_ts_ms`` bracket the attempt itself and are
    equal in observation mode, where the attempt is a single publish.
    ``requested_size`` is the equal quantity used on every unit-weight leg,
    ``cheapest_leg_notional`` that quantity priced at the cheapest leg's top ask
    and ``total_notional`` the sum over all legs. All three are null when no
    quantity was derived, i.e. on a preflight skip, and are otherwise the same
    numbers the planner produced. ``error`` carries the attempt-level failure
    text; ``legs`` keeps the per-leg detail, including for a skipped attempt.
    """

    pair_id: int
    status: ExecutionReportStatus
    detected_ts_ms: int
    started_ts_ms: int
    completed_ts_ms: int
    requested_size: Decimal | None
    cheapest_leg_notional: Decimal | None
    total_notional: Decimal | None
    legs: list[ExecutionLegReport]
    error: str | None = None


class ExposureReport(Struct, frozen=True):
    """One repair or halt event for a pair's unmatched exposure.

    ``trigger_detected_ts_ms`` is the signal that produced the exposure, so the
    report correlates with the ``ExecutionReport`` that made it visible.
    ``exposure_before``/``exposure_after`` are the pair's valued unmatched
    quantity (USDC) on either side of the action. ``legs`` carries the exit or
    completion submissions, each self-describing through its ``direction``;
    ``error`` keeps the reason a repair or the breaker left the pair latched.
    """

    pair_id: int
    trigger_detected_ts_ms: int
    action: ExposureAction
    status: ExposureStatus
    exposure_before: Decimal
    exposure_after: Decimal
    started_ts_ms: int
    completed_ts_ms: int
    legs: list[ExecutionLegReport]
    error: str | None = None
