"""Venue-agnostic execution lifecycle events: an audit stream of transitions."""

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Final, Literal

from loguru import logger
from msgspec import Struct

from src.common.models import Venue
from src.execution.models import Direction
from src.strategies.arb_exec.models import ExecutionLegStatus, ExecutionReportStatus

LegPhase = Literal[
    "submitted",
    "resolve.read",
    "resolve.unavailable",
    "absent.observed",
    "absent.refused",
    "absent.cleared",
    "cancel.requested",
    "cancel.settled",
    "exit.submitted",
]
"""What happened to one leg; names the transition, never a venue.

``submitted``/``exit.submitted`` mark a submission the service attempted, so the
paired ``evidence`` says whether the venue accepted it, refused it before
transmission, or left the outcome unknown. The phase alone never claims an order
reached a venue.
"""

PairPhase = Literal[
    "detected",
    "skipped",
    "planned",
    "placed",
    "latched",
    "halted",
    "repair.pass",
    "repair.completed",
    "repair.unwound",
    "repair.exhausted",
    "watching",
    "flat",
]
"""What happened to one pair attempt episode."""

LegEvidence = Literal[
    "none",
    "age_under_grace",
    "no_submission_stamp",
    "position_read_failed",
    "position_unreported",
    "position_nonzero",
    "record_absent",
    "cancel_accepted",
    "cancel_refused",
    "venue_rejected",
    "transport_unknown",
]
"""Closed, venue-neutral reason an outcome happened.

The foldable vocabulary is ``phase`` + ``evidence``: a venue's own status text
is carried separately in ``venue_phase`` and is never matched against.
"""

_FLAT_PHASES: Final[frozenset[str]] = frozenset({"flat", "repair.completed", "repair.unwound"})
"""Pair phases that end an episode, so its ``pair_id -> attempt_id`` mapping drops."""


def _now_ms() -> int:
    """Return the local epoch time in milliseconds."""
    return time.time_ns() // 1_000_000


class LegLifecycleEvent(Struct, frozen=True):
    """One leg transition, flat and self-describing."""

    attempt_id: str
    pair_id: int
    venue: Venue
    asset_id: str
    direction: Direction
    phase: LegPhase
    ts_ms: int
    seq: int
    status: ExecutionLegStatus | None = None
    oid_text: str | None = None
    client_order_id: str | None = None
    requested_size: Decimal | None = None
    price: Decimal | None = None
    filled_size: Decimal | None = None
    avg_price: Decimal | None = None
    rung: int | None = None
    age_ms: int | None = None
    evidence: LegEvidence = "none"
    venue_phase: str | None = None
    detail: str | None = None
    error: str | None = None


class PairLifecycleEvent(Struct, frozen=True):
    """One pair transition, flat and correlated to its triggering signal."""

    attempt_id: str
    pair_id: int
    phase: PairPhase
    ts_ms: int
    seq: int
    detected_ts_ms: int
    report_status: ExecutionReportStatus | None = None
    exposure_before: Decimal | None = None
    exposure_after: Decimal | None = None
    rung: int | None = None
    rung_count: int | None = None
    ceiling: Decimal | None = None
    evidence: LegEvidence = "none"
    detail: str | None = None
    error: str | None = None


class LifecycleLog:
    """Write-only emitter for the two lifecycle event models."""

    def __init__(self, publish: Callable[[object], None] | None) -> None:
        """Keep the bus publish callable, or ``None`` when the audit is disabled."""
        self._publish = publish
        self._seq: int = 0
        self._episodes: dict[int, str] = {}
        self._next_attempt: int = 0

    @property
    def enabled(self) -> bool:
        """Whether events are built and published at all."""
        return self._publish is not None

    def begin(self, pair_id: int) -> str:
        """Return the pair's episode id, allocating one only when it has none."""
        existing = self._episodes.get(pair_id)
        if existing is not None:
            return existing
        self._next_attempt += 1
        attempt_id = f"{pair_id}-{self._next_attempt}"
        self._episodes[pair_id] = attempt_id
        return attempt_id

    def emit_leg(
        self,
        *,
        pair_id: int,
        venue: Venue,
        asset_id: str,
        direction: Direction,
        phase: LegPhase,
        status: ExecutionLegStatus | None = None,
        oid_text: str | None = None,
        client_order_id: str | None = None,
        requested_size: Decimal | None = None,
        price: Decimal | None = None,
        filled_size: Decimal | None = None,
        avg_price: Decimal | None = None,
        rung: int | None = None,
        age_ms: int | None = None,
        evidence: LegEvidence = "none",
        venue_phase: str | None = None,
        detail: str | None = None,
        error: str | None = None,
    ) -> None:
        """Publish one leg transition, isolated from the caller's failure path."""
        if self._publish is None:
            return
        try:
            event = LegLifecycleEvent(
                attempt_id=self.begin(pair_id),
                pair_id=pair_id,
                venue=venue,
                asset_id=asset_id,
                direction=direction,
                phase=phase,
                ts_ms=_now_ms(),
                seq=self._next_seq(),
                status=status,
                oid_text=oid_text,
                client_order_id=client_order_id,
                requested_size=requested_size,
                price=price,
                filled_size=filled_size,
                avg_price=avg_price,
                rung=rung,
                age_ms=age_ms,
                evidence=evidence,
                venue_phase=venue_phase,
                detail=detail,
                error=error,
            )
            self._publish(event)
        except Exception as exc:
            logger.warning(
                "leg lifecycle event {} for pair {} not emitted: {!r}", phase, pair_id, exc
            )

    def emit_pair(
        self,
        *,
        pair_id: int,
        phase: PairPhase,
        detected_ts_ms: int,
        report_status: ExecutionReportStatus | None = None,
        exposure_before: Decimal | None = None,
        exposure_after: Decimal | None = None,
        rung: int | None = None,
        rung_count: int | None = None,
        ceiling: Decimal | None = None,
        evidence: LegEvidence = "none",
        detail: str | None = None,
        error: str | None = None,
    ) -> None:
        """Publish one pair transition, isolated from the caller's failure path."""
        if self._publish is None:
            return
        try:
            event = PairLifecycleEvent(
                attempt_id=self.begin(pair_id),
                pair_id=pair_id,
                phase=phase,
                ts_ms=_now_ms(),
                seq=self._next_seq(),
                detected_ts_ms=detected_ts_ms,
                report_status=report_status,
                exposure_before=exposure_before,
                exposure_after=exposure_after,
                rung=rung,
                rung_count=rung_count,
                ceiling=ceiling,
                evidence=evidence,
                detail=detail,
                error=error,
            )
            self._publish(event)
            if phase in _FLAT_PHASES:
                self._episodes.pop(pair_id, None)
        except Exception as exc:
            logger.warning(
                "pair lifecycle event {} for pair {} not emitted: {!r}", phase, pair_id, exc
            )

    def _next_seq(self) -> int:
        """Advance and return the process-wide emission sequence."""
        self._seq += 1
        return self._seq
