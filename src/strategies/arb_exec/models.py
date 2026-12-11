"""Execution report event models: one report per pair attempt, one leg report per leg."""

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
    """One leg's request and its independently captured outcome."""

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
    """One pair attempt: every configured leg plus the pair-level outcome."""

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
    """One repair or halt event for a pair's unmatched exposure."""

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
