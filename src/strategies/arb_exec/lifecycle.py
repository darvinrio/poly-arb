"""Venue-agnostic execution lifecycle events: an audit stream of transitions.

The execution service's authority stays in memory — the latch, the unproven
hold, the repair rung, the exit fence and the cancel set are unchanged. This
module only records what the service already did, as flat facts on the bus, so a
transition can be queried, counted and replayed by ``(seq)`` instead of being
reconstructed from log lines.

Venue-agnosticism is structural: ``venue`` is the only venue-typed field, every
phase and evidence code is a venue-neutral literal, and the venue's own status
text travels as opaque ``venue_phase`` data that is never branched on. Adding a
venue therefore needs no edit here — only that venue's adapter.

Nothing in the event model is folded back: ``LifecycleLog`` is a thin writer
holding an episode map and a sequence counter. It gates no decision, reads no
venue and is never consulted by the attempt or repair path.
"""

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
    """Return the local epoch time in milliseconds.

    Returns:
        Current epoch milliseconds, matching the service's own stamp.
    """
    return time.time_ns() // 1_000_000


class LegLifecycleEvent(Struct, frozen=True):
    """One leg transition, flat and self-describing.

    ``attempt_id`` correlates every event of one incident; ``phase`` names the
    transition and ``evidence`` why it happened, while ``status`` is the
    resulting leg status when one exists. ``venue_phase`` is the venue's own raw
    status text, carried unmapped for forensics only; ``detail`` is free prose
    and ``error`` the venue rejection or transport text.
    """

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
    """One pair transition, flat and correlated to its triggering signal.

    ``detected_ts_ms`` is the stamp of the signal that opened the episode, so a
    pair event buckets at the same clock as the signal it describes;
    ``exposure_before``/``exposure_after`` bracket the action when it has a
    valued exposure. ``rung``/``rung_count``/``ceiling`` describe a repair pass.
    """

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
    """Write-only emitter for the two lifecycle event models.

    It owns the process-wide emission sequence, the ``pair_id -> attempt_id``
    episode map and nothing else. Constructed with ``None`` — the disabled mode
    behind ``execution.lifecycle_events = false`` — it builds no event and emits
    nothing. Every emission is isolated: a failure is logged at warning and never
    propagates into an attempt or a repair pass.
    """

    def __init__(self, publish: Callable[[object], None] | None) -> None:
        """Keep the bus publish callable, or ``None`` when the audit is disabled.

        Args:
            publish: Callable taking one event, usually the service's own
                ``publish``; ``None`` builds no event at all.
        """
        self._publish = publish
        self._seq: int = 0
        self._episodes: dict[int, str] = {}
        self._next_attempt: int = 0

    @property
    def enabled(self) -> bool:
        """Whether events are built and published at all.

        Returns:
            True when a publish callable was given.
        """
        return self._publish is not None

    def begin(self, pair_id: int) -> str:
        """Return the pair's episode id, allocating one only when it has none.

        A latched or repairing pair keeps one id across its repair passes, its
        watch sweep and any signals it receives while it is busy; a pair that
        went flat had its mapping dropped, so its next incident gets a new id.

        Args:
            pair_id: Pair whose episode is starting or continuing.

        Returns:
            The episode's ``attempt_id``.
        """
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
        """Publish one leg transition, isolated from the caller's failure path.

        Args:
            pair_id: Pair the leg belongs to; its episode id is stamped on the event.
            venue: The leg's venue, carried as data.
            asset_id: The venue-native instrument id.
            direction: Buy for an entry or completion, sell for an exit.
            phase: The leg transition being recorded.
            status: Resulting leg status, when one exists.
            oid_text: Normalized venue order id.
            client_order_id: Cloid the submission carried.
            requested_size: Requested quantity.
            price: Request limit price.
            filled_size: Venue-reported fill size.
            avg_price: Venue-reported average fill price.
            rung: Repair rung that submitted the leg.
            age_ms: Submission age at a resolve or absence event.
            evidence: Neutral reason the transition happened.
            venue_phase: The venue's own raw status text, unmapped.
            detail: Free prose for forensics.
            error: Venue rejection or transport failure text.
        """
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
        """Publish one pair transition, isolated from the caller's failure path.

        A flat-completing phase drops the episode mapping, so the pair's next
        incident starts a fresh ``attempt_id`` instead of inheriting this one.

        Args:
            pair_id: Pair the transition belongs to.
            phase: The pair transition being recorded.
            detected_ts_ms: The triggering signal's detection stamp.
            report_status: Attempt status when the phase follows an attempt.
            exposure_before: Pair exposure before the action, when valued.
            exposure_after: Pair exposure after the action, when valued.
            rung: Repair rung of a repair pass.
            rung_count: Number of configured rungs.
            ceiling: The pass's repair cost ceiling.
            evidence: Neutral reason the transition happened.
            detail: Refusal or skip reason.
            error: Terminal error text.
        """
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
        """Advance and return the process-wide emission sequence.

        Returns:
            The next monotonic ``seq`` value, starting at one.
        """
        self._seq += 1
        return self._seq
