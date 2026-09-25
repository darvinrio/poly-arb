"""ArbExecutionService: turns each fired arb signal into one published execution report.

The service is the only subscriber of ``ArbSignal`` on the execution path and
the only publisher of ``ExecutionReport``, so every fired signal is observable
downstream (parquet, telegram) whatever happens to it next. In this first
staged composition it runs in observation mode: it costs each leg at the
signal's top ask, submits nothing and constructs no venue client, publishing
one ``planned`` report per signal. The sizing planner, the preflight gates and
the venue submission are added by the later staged tasks, on top of this
service, without changing what it publishes.
"""

import asyncio
import time
from typing import Final

from loguru import logger

from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb_exec.models import ExecutionLegReport, ExecutionReport

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the report, logs stay scannable."""


def _now_ms() -> int:
    """Return the local epoch time in milliseconds.

    Returns:
        Current epoch milliseconds, matching the detector's detection stamp.
    """
    return time.time_ns() // 1_000_000


def _planned_leg(leg: SignalLeg) -> ExecutionLegReport:
    """Cost one signal leg as a planned leg report with no order request.

    Args:
        leg: The signal's top-of-book snapshot for one configured leg.

    Returns:
        A ``planned`` leg report priced at the leg's top ask, with the request
        quantities left null for the planner to fill in.
    """
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=None,
        price=leg.price,
        requested_notional=None,
        status="planned",
    )


class ArbExecutionService(Publisher, Subscriber):
    """Consumes ``ArbSignal`` events and publishes one ``ExecutionReport`` per signal."""

    SUBSCRIBES_TO: ServiceMessages = (ArbSignal,)

    PUBLISHES: ServiceMessages = (ExecutionReport,)

    def __init__(self, bus: EventBus) -> None:
        """Subscribe to fired arb signals on the bus.

        Args:
            bus: Event bus carrying ``ArbSignal`` events; this service
                subscribes to them and publishes ``ExecutionReport`` back.
        """
        super().__init__(bus)
        self._queue: asyncio.Queue[ArbSignal] = self.subscribe({ArbSignal})

    async def run(self) -> None:
        """Pump fired signals from the bus into planned reports until cancelled.

        The queue is type-filtered to ``ArbSignal``, so no other bus traffic
        reaches the execution service.
        """
        while True:
            self._handle_signal(await self._queue.get())

    def _handle_signal(self, signal: ArbSignal) -> None:
        """Publish one planned report for a fired signal; no order is built or sent.

        Args:
            signal: The fired arb signal to report on.
        """
        now_ms = _now_ms()
        report = ExecutionReport(
            pair_id=signal.pair_id,
            status="planned",
            detected_ts_ms=signal.detected_ts_ms,
            started_ts_ms=now_ms,
            completed_ts_ms=now_ms,
            requested_size=None,
            cheapest_leg_notional=None,
            total_notional=None,
            legs=[_planned_leg(leg) for leg in signal.legs],
        )
        self.publish(report)
        legs_log = ", ".join(
            f"{leg.venue}:{leg.asset_id[:_ID_PREVIEW_CHARS]} ask={leg.price} {leg.status}"
            for leg in report.legs
        )
        logger.info(
            "execution_report pair_id={} status={} detected_ts={} legs=[{}]"
            " (observation mode: no venue order, no size derived)",
            report.pair_id,
            report.status,
            report.detected_ts_ms,
            legs_log,
        )
