"""ArbExecutionService: turns each fired arb signal into one published execution report.

The service is the only subscriber of ``ArbSignal`` on the execution path and
the only publisher of ``ExecutionReport``, so every fired signal is observable
downstream (parquet, telegram) whatever happens to it next.

Every signal runs the equal-quantity planner and its preflight gates first, and
every gate failure becomes one ``skipped`` report carrying the gate's message, so
a stale signal, an unsupported weight, a thin book or a leg whose venue is not
armed stays visible without an order ever being built.

What happens next depends on the clients the service was constructed with. With
none — observation mode, the default — a planned signal becomes one ``planned``
report carrying the derived quantity and the per-leg notionals, and no order is
built. With one client per leg venue — the armed path the CLI wires behind
``--arm`` — the plan becomes a real attempt: each leg's buy is placed as an
IOC/FAK limit at the detected top ask, every leg of the pair is submitted as one
concurrent set, and each venue's own answer is captured independently into its
own ``ExecutionLegReport`` before one report for the pair is published.

Failures are reported, never managed: nothing is retried, cancelled, sold or
compensated. A leg whose submission outcome could not be established is
``unknown`` and keeps the client order id it was sent with, a leg that filled
while another did not leaves the exposure visible as a ``partial`` pair, and a
venue that answered ``resting`` or ``pending`` for an immediate-or-cancel order
is surfaced rather than quietly resolved. One attempt per pair is in flight at a
time: a signal arriving while its pair is still executing is reported as
``skipped`` instead of stacked on top of it. The service owns the clients it was
given and closes them during shutdown, after its in-flight attempts have
published their reports.
"""

import asyncio
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Final

from loguru import logger

from script.arb.config import ResolvedPair
from script.arb_exec.config import ResolvedExecution, ResolvedPolymarketMarket
from src.common.models import Venue
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.execution.client import ExecutionClient, ExecutionError
from src.execution.models import OrderResult, StandardOrder
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb_exec.models import (
    ExecutionLegReport,
    ExecutionLegStatus,
    ExecutionReport,
    ExecutionReportStatus,
)
from src.strategies.arb_exec.plan import ExecutionPlan, PlannedLeg, PreflightError, plan_signal

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the report, logs stay scannable."""

_UNKNOWN: Final[str] = "-"
"""Logged placeholder for a quantity a refused report never derived."""

_OBSERVATION_NOTE: Final[str] = " (observation mode: planned, no venue order built or sent)"
"""Trailing note on every planned report until the armed path submits orders."""

_FILLED_LEG_STATUSES: Final[frozenset[ExecutionLegStatus]] = frozenset({"filled", "partial"})
"""Leg statuses that mean the venue filled some or all of the requested quantity."""

_UNRESOLVED_LEG_STATUSES: Final[frozenset[ExecutionLegStatus]] = frozenset({"resting", "pending"})
"""Leg statuses a venue may still resolve later; an IOC/FAK order should not reach them."""


def _now_ms() -> int:
    """Return the local epoch time in milliseconds.

    Returns:
        Current epoch milliseconds, matching the detector's detection stamp.
    """
    return time.time_ns() // 1_000_000


def _text(value: Decimal | str | None) -> str:
    """Render a report value for a log line.

    Args:
        value: Value from a report, or None when the report does not know it yet.

    Returns:
        The value's text, or a dash when it is unknown.
    """
    return _UNKNOWN if value is None else str(value)


def _oid_text(oid: int | str | None) -> str | None:
    """Normalize a venue order id for the report and its parquet column.

    Hyperliquid answers with an ``int`` oid and Polymarket with a ``0x``-prefixed
    hash, so the report stores the string form of whichever the venue gave; the
    union itself never reaches the generic parquet sink.

    Args:
        oid: The venue's own order id, or None when it supplied none.

    Returns:
        The id as text, or None when the venue supplied none.
    """
    return None if oid is None else str(oid)


def _leg_status(result: OrderResult, size: Decimal) -> ExecutionLegStatus:
    """Map one venue order result onto its leg status.

    A venue ``filled`` whose own fill numbers come back short of the requested
    quantity is a ``partial`` fill: the equal-quantity contract of the pair is
    already broken by the venue, so the report must show it rather than round it
    away. Every other venue status is carried through unchanged.

    Args:
        result: The venue's per-order result.
        size: The pair's single requested quantity for this leg.

    Returns:
        The leg status to report.
    """
    if result.status == "error":
        return "error"
    if result.filled_size is not None and result.filled_size < size:
        return "partial"
    return result.status


def _attempt_status(legs: Sequence[ExecutionLegReport]) -> ExecutionReportStatus:
    """Derive the pair's outcome from its independently captured legs.

    A pair is only ``filled`` when every leg filled whole. Any fill alongside a
    non-fill is ``partial``: that is the exposure the report exists to make
    visible. With nothing filled, an unestablished leg (``unknown``, or a venue
    that answered ``resting``/``pending``) outranks a definite rejection, because
    an unestablished leg may still have filled.

    Args:
        legs: The attempt's leg reports.

    Returns:
        The pair-level status for the attempt.
    """
    statuses = {leg.status for leg in legs}
    if statuses == {"filled"}:
        return "filled"
    if statuses & _FILLED_LEG_STATUSES:
        return "partial"
    if statuses & _UNRESOLVED_LEG_STATUSES or "unknown" in statuses:
        return "unknown"
    return "error"


def _attempt_error(legs: Sequence[ExecutionLegReport]) -> str | None:
    """Collect the attempt's own error text from its legs.

    The report's ``error`` carries error text only: an attempt with no failed
    leg keeps it null, and its shape is read from ``status`` plus the per-leg
    statuses. Distinct texts are kept once, in leg order, so a rejection
    repeated across legs is reported once.

    Args:
        legs: The attempt's leg reports.

    Returns:
        The distinct leg errors joined with ``"; "``, or None when no leg failed.
    """
    return "; ".join(dict.fromkeys(leg.error for leg in legs if leg.error is not None)) or None


def _leg_report(leg: SignalLeg, size: Decimal | None) -> ExecutionLegReport:
    """Cost one signal leg as a planned leg report.

    Args:
        leg: The signal's top-of-book snapshot for one configured leg.
        size: The pair's equal quantity, or None when a gate refused the signal
            and no quantity was ever derived.

    Returns:
        A ``planned`` leg report priced at the leg's top ask, carrying the
        request quantities only when a size was derived.
    """
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=size,
        price=leg.price,
        requested_notional=None if size is None else size * leg.price,
        status="planned",
    )


def _leg_reports(signal: ArbSignal, size: Decimal | None) -> list[ExecutionLegReport]:
    """Cost every leg of a signal at the pair's one quantity.

    Args:
        signal: The fired arb signal.
        size: The derived equal quantity, or None for a refused signal.

    Returns:
        One leg report per signal leg, in signal order.
    """
    return [_leg_report(leg, size) for leg in signal.legs]


def _submitted_leg(
    leg: PlannedLeg, result: OrderResult, submitted_ms: int, resolved_ms: int
) -> ExecutionLegReport:
    """Map one venue order result onto its leg report.

    Args:
        leg: The placed leg request: the pair's quantity at the detected top ask.
        result: The venue's per-order result, carrying its own oid, cloid, fill
            numbers and rejection text.
        submitted_ms: Local epoch milliseconds the submission was made at.
        resolved_ms: Local epoch milliseconds the venue answered at.

    Returns:
        The leg's report: the venue's own status, normalized order id, echoed
        client order id and fill numbers, kept exactly as the venue reported them.
    """
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=leg.size,
        price=leg.price,
        requested_notional=leg.notional,
        status=_leg_status(result, leg.size),
        oid_text=_oid_text(result.oid),
        client_order_id=result.client_order_id,
        filled_size=result.filled_size,
        avg_price=result.avg_price,
        error=result.error,
        submitted_ts_ms=submitted_ms,
        resolved_ts_ms=resolved_ms,
    )


def _ambiguous_leg(
    leg: PlannedLeg, exc: Exception, submitted_ms: int, resolved_ms: int
) -> ExecutionLegReport:
    """Report a leg whose submission outcome could not be established.

    Any failure raised after the submission went out — a transport timeout, a
    non-200, a rejected payload, or a bug in a client — leaves the order's fate
    unknown rather than unplaced, so the leg is reported ``unknown`` with the
    venue's error text and the client order id it was sent with, when the failure
    carries one. That id is what makes the order reconcilable later; nothing is
    retried, cancelled or hedged here.

    Args:
        leg: The leg request whose submission raised.
        exc: The failure raised by the venue client.
        submitted_ms: Local epoch milliseconds the submission was made at.
        resolved_ms: Local epoch milliseconds the failure surfaced at.

    Returns:
        The leg's report, marked ``unknown`` with the failure text and cloid.
    """
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=leg.size,
        price=leg.price,
        requested_notional=leg.notional,
        status="unknown",
        client_order_id=exc.client_order_id if isinstance(exc, ExecutionError) else None,
        error=str(exc),
        submitted_ts_ms=submitted_ms,
        resolved_ts_ms=resolved_ms,
    )


def _log_report(report: ExecutionReport, note: str = "") -> None:
    """Log one published report with its size, notionals, legs, oids and error.

    Args:
        report: The report being published: planned, skipped or attempted.
        note: Optional trailing note, e.g. the observation-mode caveat.
    """
    legs_log = ", ".join(
        f"{leg.venue}:{leg.asset_id[:_ID_PREVIEW_CHARS]} ask={leg.price} size="
        f"{_text(leg.requested_size)} notional={_text(leg.requested_notional)} {leg.status}"
        f" oid={_text(leg.oid_text)} filled={_text(leg.filled_size)}"
        f"@{_text(leg.avg_price)}"
        for leg in report.legs
    )
    error_log = "" if report.error is None else f" error={report.error}"
    logger.info(
        "execution_report pair_id={} status={} size={} cheapest={} total={} detected_ts={}"
        " legs=[{}]{}{}",
        report.pair_id,
        report.status,
        _text(report.requested_size),
        _text(report.cheapest_leg_notional),
        _text(report.total_notional),
        report.detected_ts_ms,
        legs_log,
        error_log,
        note,
    )


class ArbExecutionService(Publisher, Subscriber):
    """Consumes ``ArbSignal`` events and publishes one ``ExecutionReport`` per signal.

    The service holds no venue state beyond its config: the resolved pairs for
    each pair's ``max_size`` and legs, the execution limits, and the fixed
    Polymarket metadata that gives a Polymarket leg its size grid. It is
    constructed without clients for observation mode, or with one
    :class:`~src.execution.client.ExecutionClient` per leg venue to place the
    planned orders; it closes the clients it owns when it shuts down.
    """

    SUBSCRIBES_TO: ServiceMessages = (ArbSignal,)

    PUBLISHES: ServiceMessages = (ExecutionReport,)

    def __init__(
        self,
        bus: EventBus,
        pairs: Sequence[ResolvedPair],
        execution: ResolvedExecution,
        polymarket_metadata: Mapping[str, ResolvedPolymarketMarket],
        clients: Mapping[Venue, ExecutionClient] | None = None,
    ) -> None:
        """Index the pairs by id and keep the execution limits and clients for planning.

        Args:
            bus: Event bus carrying ``ArbSignal`` events; this service
                subscribes to them and publishes ``ExecutionReport`` back.
            pairs: Resolved pairs from the validated arb-exec config, in config
                order; each pair's ``max_size`` bounds its own planned quantity.
            execution: Validated notional target and signal-age limit.
            polymarket_metadata: Fixed per-asset Polymarket metadata used to
                derive a Polymarket leg's size grid.
            clients: One execution client per leg venue, to place planned orders
                with; ``None`` for observation mode, where reports stay planned
                and no order is built. The service owns and closes whatever it
                is given.
        """
        self._pairs: dict[int, ResolvedPair] = {pair.id: pair for pair in pairs}
        self._execution = execution
        self._metadata = dict(polymarket_metadata)
        self._clients: dict[Venue, ExecutionClient] | None = (
            None if clients is None else dict(clients)
        )
        super().__init__(bus)
        self._queue: asyncio.Queue[ArbSignal] = self.subscribe({ArbSignal})
        self._inflight: dict[int, asyncio.Task[None]] = {}

    async def run(self) -> None:
        """Pump fired signals from the bus into one attempt each until cancelled.

        The queue is type-filtered to ``ArbSignal``, so no other bus traffic
        reaches the execution service. Each signal is dispatched to its own task,
        so a pair waiting on a venue round trip never delays another pair's
        signal — and never pushes it past its own freshness gate.
        """
        while True:
            self._dispatch(await self._queue.get())

    async def shutdown(self) -> None:
        """Await every in-flight attempt, then close the clients this service owns.

        Attempts are awaited rather than cancelled so a submission whose outcome
        is still unknown at shutdown still publishes its report, and because the
        runner shuts services down in reverse composition order this completes
        before the sinks flush. Client close failures are logged, never raised:
        shutdown must not lose the reports it is flushing.
        """
        pending = [task for task in self._inflight.values() if not task.done()]
        if pending:
            logger.info("execution service: awaiting {} in-flight attempt(s)", len(pending))
            for result in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(result, Exception):
                    logger.warning("in-flight execution attempt failed: {!r}", result)
        self._inflight.clear()
        for venue, client in (self._clients or {}).items():
            try:
                await client.aclose()
            except Exception as exc:
                logger.warning("closing the {} execution client failed: {!r}", venue, exc)
        if self._clients:
            logger.info(
                "execution service: closed {} venue execution client(s)", len(self._clients)
            )

    def _dispatch(self, signal: ArbSignal) -> None:
        """Start the one attempt a pair may have in flight, or report the pair busy.

        Args:
            signal: The fired arb signal to act on.
        """
        task = self._inflight.get(signal.pair_id)
        if task is not None and not task.done():
            self._publish(
                self._skipped(
                    signal, _now_ms(), f"pair {signal.pair_id} already has an execution in flight"
                )
            )
            return
        self._inflight[signal.pair_id] = asyncio.create_task(
            self._execute(signal), name=f"arb-exec:pair{signal.pair_id}"
        )

    async def _execute(self, signal: ArbSignal) -> None:
        """Plan one fired signal and publish its single report for the attempt.

        Args:
            signal: The fired arb signal to act on.
        """
        started_ms = _now_ms()
        try:
            plan = self._plan(signal, started_ms)
        except PreflightError as exc:
            self._publish(self._skipped(signal, started_ms, str(exc)))
            return
        clients = self._clients
        if clients is None:
            self._publish(self._planned(signal, plan, started_ms))
            return
        self._publish(await self._attempt(signal, plan, started_ms))

    def _plan(self, signal: ArbSignal, now_ms: int) -> ExecutionPlan:
        """Run the equal-quantity planner and its preflight gates for one signal.

        When the service is armed, every leg's venue must also have a client:
        that check is a gate too, so a partially armed run is reported instead of
        placing a one-legged attempt.

        Args:
            signal: The fired arb signal.
            now_ms: Local epoch milliseconds the plan is being made at.

        Returns:
            The plan for the signal's pair.

        Raises:
            PreflightError: If the signal names a pair this service does not
                configure, a leg's venue has no armed client, or any preflight
                gate rejects the signal.
        """
        pair = self._pairs.get(signal.pair_id)
        if pair is None:
            raise PreflightError(f"pair {signal.pair_id} fired but is not configured for execution")
        if self._clients is not None:
            for leg in signal.legs:
                self._client(leg.venue)
        return plan_signal(signal, pair, self._execution, now_ms=now_ms, markets=self._metadata)

    def _client(self, venue: Venue) -> ExecutionClient:
        """Return the armed client for one leg's venue.

        Args:
            venue: The leg's venue.

        Returns:
            The client that places orders for that venue.

        Raises:
            PreflightError: If the run holds no client for the venue, i.e. it is
                not armed to trade that leg.
        """
        clients = self._clients
        client = None if clients is None else clients.get(venue)
        if client is None:
            raise PreflightError(
                f"no armed execution client for venue {venue}:"
                " the run is not live for that venue, no order was built"
            )
        return client

    async def _attempt(
        self,
        signal: ArbSignal,
        plan: ExecutionPlan,
        started_ms: int,
    ) -> ExecutionReport:
        """Place every planned leg as one IOC/FAK buy set and report each outcome.

        The legs are submitted concurrently rather than one after another: the
        pair is only profitable while both fills are still available, so a leg
        deliberately left unsubmitted while another waits would buy into a book
        that has already moved. Concurrency does not make the attempt atomic —
        a leg can still fill while another rejects — which is exactly why every
        leg's own answer is captured separately and the exposure is reported
        instead of managed.

        Args:
            signal: The fired arb signal being executed.
            plan: The plan whose single quantity every leg trades; its leg venues
                were checked against the armed clients by :meth:`_plan`.
            started_ms: Local epoch milliseconds the attempt began at.

        Returns:
            The attempt's report: one leg report per planned leg, in plan order,
            plus the pair-level status and error derived from them.
        """
        legs = await asyncio.gather(
            *(self._submit(leg, self._client(leg.venue)) for leg in plan.legs)
        )
        return ExecutionReport(
            pair_id=plan.pair_id,
            status=_attempt_status(legs),
            detected_ts_ms=signal.detected_ts_ms,
            started_ts_ms=started_ms,
            completed_ts_ms=_now_ms(),
            requested_size=plan.size,
            cheapest_leg_notional=plan.cheapest_leg_notional,
            total_notional=plan.total_notional,
            legs=list(legs),
            error=_attempt_error(legs),
        )

    async def _submit(self, leg: PlannedLeg, client: ExecutionClient) -> ExecutionLegReport:
        """Place one leg's buy IOC/FAK order and capture its outcome on its own.

        The common order shape is the whole strategy: a buy limit at the
        detected top ask for the pair's single equal quantity, with ``tif`` left
        to the venue adapter (``Ioc`` on Hyperliquid, ``FAK`` on Polymarket).
        The client generates the client order id when the venue supports one, and
        there is no application-side retry, cancel or compensating order: the
        venue's own immediate-or-cancel semantics decide what happens to
        quantity it did not fill.

        Args:
            leg: The planned leg request: the pair's quantity at the top ask.
            client: The armed client for the leg's venue.

        Returns:
            The leg's report from the venue's own result, or an ``unknown`` report
            when the submission's outcome could not be established.
        """
        order = StandardOrder(
            venue=leg.venue,
            asset_id=leg.asset_id,
            direction="buy",
            size=leg.size,
            price=leg.price,
            order_type="limit",
            tif="ioc",
        )
        submitted_ms = _now_ms()
        try:
            result = await client.place_order(order)
        except Exception as exc:
            logger.warning(
                "execution submission is ambiguous for {} {}: {!r}",
                leg.venue,
                leg.asset_id,
                exc,
            )
            return _ambiguous_leg(leg, exc, submitted_ms, _now_ms())
        return _submitted_leg(leg, result, submitted_ms, _now_ms())

    def _skipped(self, signal: ArbSignal, now_ms: int, message: str) -> ExecutionReport:
        """Build the report for a signal that produced no order at all.

        Args:
            signal: The fired arb signal that was refused.
            now_ms: Local epoch milliseconds the refusal was published at.
            message: The gate's reason, carried verbatim into the report.

        Returns:
            A ``skipped`` report with no derived quantity and every leg still
            costed at the signal's own top ask.
        """
        return ExecutionReport(
            pair_id=signal.pair_id,
            status="skipped",
            detected_ts_ms=signal.detected_ts_ms,
            started_ts_ms=now_ms,
            completed_ts_ms=now_ms,
            requested_size=None,
            cheapest_leg_notional=None,
            total_notional=None,
            legs=_leg_reports(signal, None),
            error=message,
        )

    def _planned(self, signal: ArbSignal, plan: ExecutionPlan, now_ms: int) -> ExecutionReport:
        """Build the observation-mode report for a planned signal.

        Args:
            signal: The fired arb signal that was planned.
            plan: The plan the quantity and notionals come from.
            now_ms: Local epoch milliseconds the plan was made at.

        Returns:
            A ``planned`` report carrying the derived quantity, the notionals and
            one costed leg per configured leg, with no order id or fill number.
        """
        return ExecutionReport(
            pair_id=plan.pair_id,
            status="planned",
            detected_ts_ms=signal.detected_ts_ms,
            started_ts_ms=now_ms,
            completed_ts_ms=now_ms,
            requested_size=plan.size,
            cheapest_leg_notional=plan.cheapest_leg_notional,
            total_notional=plan.total_notional,
            legs=_leg_reports(signal, plan.size),
        )

    def _publish(self, report: ExecutionReport) -> None:
        """Publish one report on the bus and log its human-readable summary.

        Args:
            report: The planned, skipped or attempted report for one fired signal.
        """
        self.publish(report)
        _log_report(report, _OBSERVATION_NOTE if report.status == "planned" else "")
