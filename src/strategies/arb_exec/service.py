"""ArbExecutionService: turns each fired arb signal into one published execution report."""

import asyncio
import json
import os
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

from loguru import logger
from msgspec import Struct, structs

from script.arb.config import ResolvedLeg, ResolvedPair
from script.arb_exec.config import (
    DEFAULT_MAX_UNMATCHED_USDC,
    ResolvedExecution,
    ResolvedPolymarketMarket,
    ResolvedRisk,
)
from src.common.models import Book, Venue
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.execution.client import (
    AccountPositions,
    ExecutionClient,
    ExecutionError,
    ExecutionRejection,
    OrderResolvable,
)
from src.execution.grid import (
    GridError,
    coarsest_step,
    quantize_buy,
    quantize_sell,
    size_step,
)
from src.execution.models import Direction, OrderResult, StandardOrder
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb_exec.exposure import (
    UNPROVEN_LEG_STATUSES,
    PositionKey,
    apply_legs,
    apply_legs_split,
    completion_cost,
    entry_price,
    exposure_owner,
    leg_exposures,
    missing_quantities,
    pair_exposure,
    pair_is_flat,
    pair_residuals,
    unproven_hold,
    unproven_value,
)
from src.strategies.arb_exec.lifecycle import LegEvidence, LegPhase, LifecycleLog
from src.strategies.arb_exec.models import (
    ExecutionLegReport,
    ExecutionLegStatus,
    ExecutionReport,
    ExecutionReportStatus,
    ExposureAction,
    ExposureReport,
    ExposureStatus,
)
from src.strategies.arb_exec.plan import ExecutionPlan, PlannedLeg, PreflightError, plan_signal
from src.venues.hyperliquid.execution import MIN_NOTIONAL as HL_MIN_NOTIONAL
from src.venues.hyperliquid.feed import normalize_coin

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the report, logs stay scannable."""

STATUS_PATH: Final[Path] = Path("data/runtime/status.json")
"""Atomic run-state snapshot read by ``script.info.status``; never authoritative."""

_UNKNOWN: Final[str] = "-"
"""Logged placeholder for a quantity a refused report never derived."""

_OBSERVATION_NOTE: Final[str] = " (observation mode: planned, no venue order built or sent)"
"""Trailing note on every planned report until the armed path submits orders."""

_FILLED_LEG_STATUSES: Final[frozenset[ExecutionLegStatus]] = frozenset({"filled", "partial"})
"""Leg statuses that mean the venue filled some or all of the requested quantity."""

_UNRESOLVED_LEG_STATUSES: Final[frozenset[ExecutionLegStatus]] = frozenset({"resting", "pending"})
"""Leg statuses a venue may still resolve later; an IOC/FAK order should not reach them.

``unknown`` is unproven too, but it carries no order id to resolve, so it is not
in this set: only a venue position read or a fresh answer can clear it.
"""

_REPORT_QUANTUM: Final[Decimal] = Decimal("0.000001")
"""Report precision: the parquet sink's six-decimal scale, applied before publishing."""

_REPORT_DECIMALS: Final = 6
"""Decimal places of the sink's scale; a shorter value is published as it stands."""

_TERMINAL_RESOLVE_STATUSES: Final[frozenset[str]] = frozenset({"filled", "error"})
"""Order-status read answers that end resolution polling for one leg."""

_UNVERIFIED_BASIS_ERROR: Final[str] = "completion basis included an unverified leg"
"""Report note on a completion levelled against a leg that was once unresolved."""

_INSUFFICIENT_BALANCE_MARKERS: Final[tuple[str, ...]] = (
    "insufficient margin",
    "not enough balance",
    "insufficient balance",
)
"""Case-insensitive leg error fragments that prove a venue could not cover its leg."""


class BalanceSeedError(RuntimeError):
    """Raised when an armed run cannot seed its ledger from a venue's balance."""


class ExposureSeedError(RuntimeError):
    """Raised when an armed run cannot read a venue's held positions."""


class ExposureNotFlatError(RuntimeError):
    """Raised when an armed run finds a venue already holding inventory."""


class _LedgerBalance(Struct, frozen=True):
    """One venue's known account-level USDC balance in the execution ledger."""

    balance: Decimal
    version: int = 0


def _now_ms() -> int:
    """Return the local epoch time in milliseconds."""
    return time.time_ns() // 1_000_000


def _text(value: Decimal | str | None) -> str:
    """Render a report value for a log line."""
    return _UNKNOWN if value is None else str(value)


def _report_value(value: Decimal | None) -> Decimal | None:
    """Shorten one report value to the sink's scale."""
    if value is None:
        return None
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent >= -_REPORT_DECIMALS:
        return value
    try:
        return value.quantize(_REPORT_QUANTUM)
    except InvalidOperation:
        logger.warning(
            "report value {} cannot be quantized to {} decimals; publishing it unchanged",
            value,
            _REPORT_DECIMALS,
        )
        return value


def _oid_text(oid: int | str | None) -> str | None:
    """Normalize a venue order id for the report and its parquet column."""
    return None if oid is None else str(oid)


def _instrument_key(venue: Venue, asset_id: str) -> str:
    """Return the comparison form of one venue-native instrument id."""
    if venue == "hyperliquid":
        try:
            return normalize_coin(asset_id)
        except ValueError as exc:
            raise ExecutionError(f"unusable hyperliquid outcome id {asset_id!r}: {exc}") from None
    return asset_id.strip()


def _leg_status(result: OrderResult, size: Decimal) -> ExecutionLegStatus:
    """Map one venue order result onto its leg status."""
    if result.status == "error":
        return "error"
    if result.status == "filled":
        if result.filled_size is None:
            return "unknown"
        if result.filled_size < size:
            return "partial"
    return result.status


def _attempt_status(legs: Sequence[ExecutionLegReport]) -> ExecutionReportStatus:
    """Derive the pair's outcome from its independently captured legs."""
    statuses = {leg.status for leg in legs}
    if statuses == {"filled"}:
        return "filled"
    if statuses & _FILLED_LEG_STATUSES:
        return "partial"
    if statuses & _UNRESOLVED_LEG_STATUSES or "unknown" in statuses:
        return "unknown"
    return "error"


def _attempt_error(legs: Sequence[ExecutionLegReport]) -> str | None:
    """Collect the attempt's own error text from its legs."""
    return "; ".join(dict.fromkeys(leg.error for leg in legs if leg.error is not None)) or None


def _leg_report(leg: SignalLeg, size: Decimal | None) -> ExecutionLegReport:
    """Cost one signal leg as a planned leg report."""
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=size,
        price=leg.price,
        requested_notional=None if size is None else size * leg.price,
        status="planned",
    )


def _leg_reports(signal: ArbSignal, size: Decimal | None) -> list[ExecutionLegReport]:
    """Cost every leg of a signal at the pair's one quantity."""
    return [_leg_report(leg, size) for leg in signal.legs]


def _submitted_leg(
    leg: PlannedLeg,
    result: OrderResult,
    submitted_ms: int,
    resolved_ms: int,
    direction: Direction = "buy",
) -> ExecutionLegReport:
    """Map one venue order result onto its leg report."""
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=leg.size,
        price=leg.price,
        requested_notional=leg.notional,
        status=_leg_status(result, leg.size),
        direction=direction,
        oid_text=_oid_text(result.oid),
        client_order_id=result.client_order_id,
        filled_size=result.filled_size,
        avg_price=result.avg_price,
        error=result.error,
        submitted_ts_ms=submitted_ms,
        resolved_ts_ms=resolved_ms,
    )


def _ambiguous_leg(
    leg: PlannedLeg,
    exc: Exception,
    submitted_ms: int,
    resolved_ms: int,
    direction: Direction = "buy",
) -> ExecutionLegReport:
    """Report a leg whose submission outcome could not be established."""
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=leg.size,
        price=leg.price,
        requested_notional=leg.notional,
        status="unknown",
        direction=direction,
        client_order_id=exc.client_order_id if isinstance(exc, ExecutionError) else None,
        error=str(exc),
        submitted_ts_ms=submitted_ms,
        resolved_ts_ms=resolved_ms,
    )


def _rejected_leg(
    leg: PlannedLeg,
    exc: ExecutionRejection,
    submitted_ms: int,
    resolved_ms: int,
    direction: Direction = "buy",
) -> ExecutionLegReport:
    """Report a leg a client refused before anything reached the venue."""
    return ExecutionLegReport(
        venue=leg.venue,
        asset_id=leg.asset_id,
        requested_size=leg.size,
        price=leg.price,
        requested_notional=leg.notional,
        status="error",
        direction=direction,
        error=str(exc),
        submitted_ts_ms=submitted_ms,
        resolved_ts_ms=resolved_ms,
    )


def _leg_cash_flow(leg: ExecutionLegReport) -> Decimal:
    """Estimate the USDC one settled leg moved relative to its venue."""
    notional = leg.requested_notional if leg.requested_notional is not None else Decimal(0)
    if leg.status in _FILLED_LEG_STATUSES:
        value = (
            leg.filled_size * leg.avg_price
            if leg.filled_size is not None and leg.avg_price is not None
            else notional
        )
        return -value if leg.direction == "sell" else value
    if leg.direction == "buy" and (
        leg.status in _UNRESOLVED_LEG_STATUSES or leg.status == "unknown"
    ):
        return notional
    return Decimal(0)


def _insufficient_evidence(leg: ExecutionLegReport) -> bool:
    """Report whether a leg's error text names insufficient funds as the cause."""
    if leg.error is None:
        return False
    text = leg.error.lower()
    return any(marker in text for marker in _INSUFFICIENT_BALANCE_MARKERS)


def _log_report(report: ExecutionReport, note: str = "") -> None:
    """Log one published report with its size, notionals, legs, ids and error."""
    legs_log = ", ".join(
        f"{leg.venue}:{leg.asset_id[:_ID_PREVIEW_CHARS]} ask={leg.price} size="
        f"{_text(leg.requested_size)} notional={_text(leg.requested_notional)} {leg.status}"
        f" oid={_text(leg.oid_text)} cloid={_text(leg.client_order_id)}"
        f" filled={_text(leg.filled_size)}"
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


def _exposure_status(report_status: ExecutionReportStatus) -> ExposureStatus:
    """Map an attempt's outcome onto the exposure report's status."""
    return "unknown" if report_status == "unknown" else "partial"


def _log_exposure(report: ExposureReport) -> None:
    """Log one exposure report with its action, values, ids and exit legs."""
    legs_log = ", ".join(
        f"{leg.venue}:{leg.asset_id[:_ID_PREVIEW_CHARS]} {leg.direction}"
        f" size={_text(leg.requested_size)} filled={_text(leg.filled_size)}"
        f"@{_text(leg.avg_price)} status={leg.status}"
        f" oid={_text(leg.oid_text)} cloid={_text(leg.client_order_id)}"
        for leg in report.legs
    )
    error_log = "" if report.error is None else f" error={report.error}"
    logger.info(
        "exposure_report pair_id={} action={} status={} before={} after={} detected_ts={}"
        " legs=[{}]{}",
        report.pair_id,
        report.action,
        report.status,
        report.exposure_before,
        report.exposure_after,
        report.trigger_detected_ts_ms,
        legs_log,
        error_log,
    )


class ArbExecutionService(Publisher, Subscriber):
    """Consumes ``ArbSignal`` events and publishes one ``ExecutionReport`` per signal."""

    SUBSCRIBES_TO: ServiceMessages = (ArbSignal, Book)

    PUBLISHES: ServiceMessages = (ExecutionReport, ExposureReport)

    def __init__(
        self,
        bus: EventBus,
        pairs: Sequence[ResolvedPair],
        execution: ResolvedExecution,
        polymarket_metadata: Mapping[str, ResolvedPolymarketMarket],
        clients: Mapping[Venue, ExecutionClient] | None = None,
        polymarket_assets: Sequence[str] = (),
        hyperliquid_coins: Sequence[str] = (),
        risk: ResolvedRisk | None = None,
    ) -> None:
        """Index the pairs by id and keep the execution limits and clients for planning."""
        self._pairs: dict[int, ResolvedPair] = {pair.id: pair for pair in pairs}
        self._execution = execution
        self._risk = (
            ResolvedRisk(max_unmatched_usdc=Decimal(DEFAULT_MAX_UNMATCHED_USDC))
            if risk is None
            else risk
        )
        self._metadata = dict(polymarket_metadata)
        self._clients: dict[Venue, ExecutionClient] | None = (
            None if clients is None else dict(clients)
        )
        self._configured_assets: dict[Venue, tuple[str, ...]] = {
            "polymarket": tuple(polymarket_assets),
            "hyperliquid": tuple(hyperliquid_coins),
        }
        self._ledger: dict[Venue, _LedgerBalance] = {}
        self._ledger_lock: asyncio.Lock = asyncio.Lock()
        self._attempt_seq: int = 0
        self._admitted_notional: Decimal = Decimal(0)
        self._reservations: dict[int, dict[Venue, Decimal]] = {}
        self._held: dict[PositionKey, Decimal] = {}
        self._unproven: dict[PositionKey, tuple[Decimal, Decimal]] = {}
        self._cost_basis: dict[PositionKey, Decimal] = {}
        self._pair_exposure: dict[int, Decimal] = {}
        self._breaker_tripped: bool = False
        self._breaker_total: Decimal | None = None
        self._breaker_tripped_ts_ms: int | None = None
        self._books: dict[tuple[Venue, str], Book] = {}
        self._exit_fence: dict[int, ExecutionLegReport] = {}
        self._cancelled: set[tuple[Venue, str]] = set()
        self._repair_attempts: dict[int, int] = {}
        self._latched_trigger: dict[int, ExecutionReport] = {}
        self._watching: set[int] = set()
        self._repairing: set[int] = set()
        self._resolve_unavailable: set[tuple[str, Venue, str, str | None]] = set()
        super().__init__(bus)
        self._lifecycle: LifecycleLog = LifecycleLog(
            self.publish if execution.lifecycle_events else None
        )
        self._queue: asyncio.Queue[ArbSignal] = self.subscribe({ArbSignal})
        self._book_queue: asyncio.Queue[Book] = self.subscribe({Book})
        self._inflight: dict[int, asyncio.Task[None]] = {}

    async def run(self) -> None:
        """Seed the armed ledger, require a flat account, then pump events."""
        await self._seed_ledger()
        await self._seed_positions()
        self._write_status()
        maintenance = self._start_maintenance()
        repairs = self._start_repair_loop()
        books = asyncio.create_task(self._book_loop(), name="arb-exec:books")
        try:
            while True:
                self._dispatch(await self._queue.get())
        finally:
            books.cancel()
            await asyncio.gather(books, return_exceptions=True)
            if repairs is not None:
                await self._stop_loop(repairs)
            if maintenance is not None:
                await self._stop_loop(maintenance)

    async def _book_loop(self) -> None:
        """Keep the latest book per ``(venue, asset)`` for exit pricing."""
        while True:
            book = await self._book_queue.get()
            if self._clients is None:
                continue
            self._books[(book.venue, book.asset_id)] = book

    async def _seed_ledger(self) -> None:
        """Seed the ledger from every armed client's own balance answer."""
        if self._clients is None:
            return
        ledger: dict[Venue, _LedgerBalance] = {}
        for venue, client in self._clients.items():
            try:
                balance = await client.available_balance()
            except Exception as exc:
                raise BalanceSeedError(f"{venue} balance seed failed: {exc}") from None
            ledger[venue] = _LedgerBalance(balance=balance, version=0)
            logger.info("armed {}: seeded USDC balance {}", venue, balance)
        self._ledger = ledger

    def _venue_assets(self, venue: Venue) -> tuple[str, ...]:
        """Return the instruments this run configures on one venue."""
        configured = self._configured_assets.get(venue, ())
        if configured:
            return configured
        seen: dict[str, None] = {}
        for pair in self._pairs.values():
            for leg in pair.legs:
                if leg.venue == venue:
                    seen[leg.asset_id] = None
        return tuple(seen)

    async def _seed_positions(self) -> None:
        """Read the account's held inventory and require this run's instruments flat."""
        if self._clients is None:
            return
        for venue, client in self._clients.items():
            configured = self._venue_assets(venue)
            watched = {_instrument_key(venue, asset) for asset in configured}
            held: tuple[str, Decimal] | None = None
            if isinstance(client, AccountPositions):
                try:
                    account = await client.all_positions()
                except Exception as exc:
                    raise ExposureSeedError(f"{venue} position seed failed: {exc}") from None
                for asset, quantity in account.items():
                    if quantity == 0:
                        continue
                    logger.info("armed {}: position {} = {}", venue, asset, quantity)
                    if _instrument_key(venue, asset) in watched and held is None:
                        held = (asset, quantity)
            else:
                if not configured:
                    continue
                try:
                    positions = await client.open_positions(configured)
                except Exception as exc:
                    raise ExposureSeedError(f"{venue} position seed failed: {exc}") from None
                for asset in configured:
                    quantity = positions.get(asset)
                    if quantity is None:
                        raise ExposureSeedError(
                            f"{venue} position seed failed: no quantity returned for {asset}"
                        )
                    logger.info("armed {}: position {} = {}", venue, asset, quantity)
                    if quantity != 0 and held is None:
                        held = (asset, quantity)
            if held is not None:
                asset, quantity = held
                raise ExposureNotFlatError(
                    f"{venue} holds {quantity} of {asset}: flatten before arming"
                )

    async def shutdown(self) -> None:
        """Await every in-flight attempt, then close the clients this service owns."""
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
        """Start the one attempt a pair may have in flight, or report the pair busy."""
        self._lifecycle.begin(signal.pair_id)
        task = self._inflight.get(signal.pair_id)
        if task is not None and not task.done():
            reason = f"pair {signal.pair_id} already has an execution in flight"
            self._publish(self._skipped(signal, _now_ms(), reason))
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="skipped",
                detected_ts_ms=signal.detected_ts_ms,
                detail=reason,
            )
            return
        self._inflight[signal.pair_id] = asyncio.create_task(
            self._execute(signal), name=f"arb-exec:pair{signal.pair_id}"
        )

    async def _execute(self, signal: ArbSignal) -> None:
        """Run one attempt and publish an ``unknown`` report if it crashes."""
        try:
            await self._execute_guarded(signal)
        except Exception as exc:
            logger.exception("execution attempt for pair {} failed", signal.pair_id)
            now_ms = _now_ms()
            self._publish(
                ExecutionReport(
                    pair_id=signal.pair_id,
                    status="unknown",
                    detected_ts_ms=signal.detected_ts_ms,
                    started_ts_ms=now_ms,
                    completed_ts_ms=now_ms,
                    requested_size=None,
                    cheapest_leg_notional=None,
                    total_notional=None,
                    legs=_leg_reports(signal, None),
                    error=f"execution task failed: {exc!r}",
                )
            )

    async def _execute_guarded(self, signal: ArbSignal) -> None:
        """Plan one fired signal and publish its single report for the attempt."""
        started_ms = _now_ms()
        self._lifecycle.emit_pair(
            pair_id=signal.pair_id,
            phase="detected",
            detected_ts_ms=signal.detected_ts_ms,
        )
        blocked = self._blocked_reason(signal.pair_id)
        if blocked is not None:
            self._publish(self._skipped(signal, started_ms, blocked))
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="skipped",
                detected_ts_ms=signal.detected_ts_ms,
                detail=blocked,
            )
            return
        try:
            plan = self._plan(signal, started_ms)
        except PreflightError as exc:
            self._publish(self._skipped(signal, started_ms, str(exc)))
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="skipped",
                detected_ts_ms=signal.detected_ts_ms,
                detail=str(exc),
            )
            return
        if self._clients is None:
            report = self._planned(signal, plan, started_ms)
            self._publish(report)
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="planned",
                detected_ts_ms=signal.detected_ts_ms,
                report_status=report.status,
            )
            return
        ledger = self._ledger
        reservation: int | None = None
        try:
            reservation = await self._balance_gate(ledger, plan)
        except PreflightError as exc:
            self._publish(self._skipped(signal, started_ms, str(exc)))
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="skipped",
                detected_ts_ms=signal.detected_ts_ms,
                detail=str(exc),
            )
            return
        admitted = self._admitted_notional + plan.total_notional
        if admitted > self._execution.max_run_notional:
            self._release_reservation(reservation)
            reason = (
                f"run notional {admitted} would exceed execution.max_run_notional"
                f" {self._execution.max_run_notional}: attempt skipped"
            )
            self._publish(self._skipped(signal, started_ms, reason))
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="skipped",
                detected_ts_ms=signal.detected_ts_ms,
                detail=reason,
            )
            return
        self._admitted_notional = admitted
        report: ExecutionReport | None = None
        detected: ExposureReport | None = None
        try:
            report = await self._attempt(signal, plan, started_ms)
            self._lifecycle.emit_pair(
                pair_id=signal.pair_id,
                phase="placed",
                detected_ts_ms=signal.detected_ts_ms,
                report_status=report.status,
            )
            report = await self._resolve_report(report)
            detected = self._detect_exposure(report)
            self._publish(report)
            if detected is not None:
                self._publish_exposure(detected)
                self._lifecycle.emit_pair(
                    pair_id=signal.pair_id,
                    phase="latched",
                    detected_ts_ms=signal.detected_ts_ms,
                    report_status=report.status,
                    exposure_before=detected.exposure_before,
                    exposure_after=detected.exposure_after,
                )
                halted = self._trip_breaker(signal, detected)
                if halted is not None:
                    self._publish_exposure(halted)
                    self._lifecycle.emit_pair(
                        pair_id=signal.pair_id,
                        phase="halted",
                        detected_ts_ms=signal.detected_ts_ms,
                        report_status=report.status,
                        exposure_before=halted.exposure_before,
                        exposure_after=halted.exposure_after,
                        error=halted.error,
                    )
        finally:
            if reservation is not None:
                await self._settle(ledger, report, reservation)
            self._write_status()
        if report is not None and detected is not None:
            self._latched_trigger[report.pair_id] = report
            self._repair_attempts[report.pair_id] = 1
            await self._repair(report, attempt=1)

    def _write_status(self) -> None:
        """Write the current run state to an atomically replaced status file."""
        now_ms = _now_ms()
        pairs: list[dict[str, object]] = []
        for pair in self._pairs.values():
            pairs.append(
                {
                    "pair_id": pair.id,
                    "exposure": str(_report_value(self._pair_exposure_value(pair))),
                    "unproven": self._has_unproven(pair.id),
                    "exit_fence": self._exit_fence[pair.id].status
                    if pair.id in self._exit_fence
                    else None,
                    "watching": pair.id in self._watching,
                    "repair_attempt": self._repair_attempts.get(pair.id),
                }
            )
        books = [
            {
                "venue": venue,
                "asset_id": asset_id,
                "age_ms": max(0, now_ms - book.received_ts_ms),
            }
            for (venue, asset_id), book in self._books.items()
        ]
        payload: dict[str, object] = {
            "ts_ms": now_ms,
            "breaker_tripped": self._breaker_tripped,
            "breaker_total": None
            if self._breaker_total is None
            else str(_report_value(self._breaker_total)),
            "aggregate_exposure": str(_report_value(self._aggregate_exposure())),
            "inflight_pairs": sorted(
                pair_id for pair_id, task in self._inflight.items() if not task.done()
            ),
            "pairs": pairs,
            "books": books,
        }
        try:
            STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATUS_PATH.with_name(".status.json.tmp")
            tmp.write_text(json.dumps(payload, sort_keys=True))
            os.replace(tmp, STATUS_PATH)
        except OSError as exc:
            logger.warning("status snapshot write failed: {!r}", exc)

    def _aggregate_exposure(self) -> Decimal:
        """Value the run's unmatched exposure by instrument, confirmed plus unproven."""
        per_key: dict[tuple[Venue, str], Decimal] = {}
        for pair in self._pairs.values():
            if self._pair_is_flat(pair):
                continue
            for key, value in leg_exposures(pair, self._held, self._cost_basis).items():
                per_key[key] = per_key.get(key, Decimal(0)) + value
        unowned = Decimal(0)
        for (pair_id, asset), (_quantity, cost) in self._unproven.items():
            pair = self._pairs.get(pair_id)
            venue = (
                None
                if pair is None
                else next((leg.venue for leg in pair.legs if leg.asset_id == asset), None)
            )
            if venue is None:
                logger.warning(
                    "aggregate exposure: unproven cost {} on pair {} asset {} has no"
                    " configured leg; counted without an instrument",
                    cost,
                    pair_id,
                    asset,
                )
                unowned += cost
                continue
            key = (venue, asset)
            per_key[key] = per_key.get(key, Decimal(0)) + cost
        return sum(per_key.values(), Decimal(0)) + unowned

    def _breaker_reason(self, total: Decimal) -> str:
        """Render the circuit breaker's refusal text."""
        tripped_total = total if self._breaker_total is None else self._breaker_total
        tripped_at = (
            "an unknown time"
            if self._breaker_tripped_ts_ms is None
            else time.strftime("%H:%M:%S", time.localtime(self._breaker_tripped_ts_ms / 1000))
        )
        return (
            f"circuit breaker: tripped at {_report_value(tripped_total)} USDC at {tripped_at}"
            f" (current {_report_value(total)}) against threshold"
            f" {self._risk.max_unmatched_usdc} USDC across pairs:"
            " trading halted until the venues confirm flat"
        )

    def _pair_latch_reason(self, pair: ResolvedPair) -> str:
        """Render the latch refusal text for one pair holding exposure."""
        exposure = self._pair_exposure_value(pair)
        owner = exposure_owner(pair, self._held, self._cost_basis)
        if owner is None:
            return (
                f"pair {pair.id} holds unmatched exposure {_report_value(exposure)} USDC:"
                " attempt skipped until the pair is flat"
            )
        venue, asset, _ = owner
        return (
            f"pair {pair.id} holds unmatched exposure {_report_value(exposure)}"
            f" USDC on {venue} {asset}: attempt skipped until the pair is flat"
        )

    def _blocked_reason(self, pair_id: int) -> str | None:
        """Return why an armed attempt must be skipped before any order."""
        if self._clients is None:
            return None
        if self._breaker_tripped:
            return self._breaker_reason(self._aggregate_exposure())
        if pair_id in self._repairing:
            return f"pair {pair_id} repair pass in flight"
        pair = self._pairs.get(pair_id)
        if pair is None or self._pair_is_flat(pair):
            return None
        return self._pair_latch_reason(pair)

    async def _resolve_report(self, report: ExecutionReport) -> ExecutionReport:
        """Replace every unresolved leg that has an order id with the venue's answer."""
        if self._clients is None:
            return report
        legs: list[ExecutionLegReport] = []
        changed = False
        for leg in report.legs:
            resolved = await self._resolve_leg(leg, report.pair_id)
            legs.append(resolved)
            changed = changed or resolved is not leg
        if not changed:
            return report
        return structs.replace(report, legs=legs)

    async def _resolve_leg(self, leg: ExecutionLegReport, pair_id: int) -> ExecutionLegReport:
        """Ask the venue what became of one unresolved leg."""
        if leg.status not in _UNRESOLVED_LEG_STATUSES or leg.oid_text is None:
            return leg
        client = None if self._clients is None else self._clients.get(leg.venue)
        if not isinstance(client, OrderResolvable):
            self._emit_resolve_unavailable(pair_id, leg)
            return leg
        result = await self._read_order(client, pair_id, leg)
        if result is None:
            return leg
        if result.absent:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.observed",
                evidence="record_absent",
                status=leg.status,
                venue_phase=result.venue_phase,
                age_ms=self._submission_age_ms(leg),
                error=result.error,
            )
            return await self._absent_leg(leg, client, result, pair_id)
        requested = leg.requested_size if leg.requested_size is not None else Decimal(0)
        status = _leg_status(result, requested)
        error = result.error
        if status == "resting":
            cancel_note = await self._cancel_stuck_fak(leg, pair_id)
            if cancel_note is not None:
                error = f"{error}; {cancel_note}" if error else cancel_note
        logger.info(
            "resolve {} {} oid={}: venue status={} leg status={} size={} avg_px={}",
            leg.venue,
            leg.asset_id,
            leg.oid_text,
            result.status,
            status,
            _text(result.filled_size),
            _text(_report_value(result.avg_price)),
        )
        return structs.replace(
            leg,
            status=status,
            filled_size=result.filled_size,
            avg_price=result.avg_price,
            error=error,
            resolved_ts_ms=_now_ms(),
        )

    async def _cancel_stuck_fak(self, leg: ExecutionLegReport, pair_id: int) -> str | None:
        """Cancel an order the venue reports as still working despite its FAK."""
        if not self._risk.cancel_stuck_fak or self._clients is None:
            return None
        if leg.submitted_ts_ms is None or leg.oid_text is None:
            return None
        age_ms = _now_ms() - leg.submitted_ts_ms
        if age_ms < self._risk.unresolved_grace_ms:
            return None
        key = (leg.venue, leg.asset_id)
        if key in self._cancelled:
            return None
        client = self._clients.get(leg.venue)
        if client is None:
            return None
        self._cancelled.add(key)
        self._emit_leg_state(
            pair_id,
            leg,
            phase="cancel.requested",
            age_ms=age_ms,
            detail=f"venue still reports the FAK working after {age_ms}ms",
        )
        try:
            cancelled = await client.cancel(leg.venue, leg.asset_id, leg.oid_text)
        except ExecutionRejection as exc:
            self._cancelled.discard(key)
            self._emit_leg_state(
                pair_id,
                leg,
                phase="cancel.settled",
                evidence="cancel_refused",
                age_ms=age_ms,
                detail="cancel refused before transmission; the one-cancel claim was released",
                error=str(exc),
            )
            logger.warning(
                "stuck FAK {} {} oid={}: cancel refused before transmission: {}",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                exc,
            )
            return f"stuck FAK cancel refused before transmission: {exc}"
        except Exception as exc:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="cancel.settled",
                evidence="transport_unknown",
                age_ms=age_ms,
                detail="cancel transport failed; the cancel outcome is unconfirmed",
                error=repr(exc),
            )
            logger.warning(
                "stuck FAK {} {} oid={}: cancel after {}ms failed: {!r}",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                age_ms,
                exc,
            )
            return f"stuck FAK cancel after {age_ms}ms failed: {exc!r}"
        held = "unread"
        try:
            positions = await client.open_positions([leg.asset_id])
        except Exception as exc:
            logger.warning(
                "stuck FAK {} {} oid={}: position read after cancel failed: {!r}",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                exc,
            )
        else:
            held = _text(positions.get(leg.asset_id))
        self._emit_leg_state(
            pair_id,
            leg,
            phase="cancel.settled",
            evidence="cancel_accepted",
            age_ms=age_ms,
            detail=f"{cancelled.status}, holding {held}",
            error=cancelled.error,
        )
        logger.info(
            "stuck FAK {} {} oid={}: LIVE after {}ms; cancel {} ({}), holding {}",
            leg.venue,
            leg.asset_id,
            leg.oid_text,
            age_ms,
            cancelled.status,
            cancelled.error or "no error",
            held,
        )
        return f"stuck FAK cancelled after {age_ms}ms: {cancelled.status}, holding {held}"

    def _cancel_witnesses(self, trigger: ExecutionReport) -> list[ExecutionLegReport]:
        """Collect the unresolved legs this run cancelled, for a latched report."""
        return [
            leg
            for leg in trigger.legs
            if leg.status in _UNRESOLVED_LEG_STATUSES
            and (leg.venue, leg.asset_id) in self._cancelled
        ]

    async def _absent_leg(
        self,
        leg: ExecutionLegReport,
        client: ExecutionClient,
        result: OrderResult,
        pair_id: int,
    ) -> ExecutionLegReport:
        """Clear an unproven hold only when absence is old enough and corroborated."""
        if leg.submitted_ts_ms is None:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.refused",
                evidence="no_submission_stamp",
                status=leg.status,
                age_ms=None,
                detail="leg has no submission stamp, so its age cannot be proven",
            )
            logger.info(
                "absent {} {} oid={}: no submission stamp, leg stays unresolved",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
            )
            return leg
        age_ms = _now_ms() - leg.submitted_ts_ms
        if age_ms < self._risk.unresolved_grace_ms:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.refused",
                evidence="age_under_grace",
                status=leg.status,
                age_ms=age_ms,
                detail=f"{age_ms}ms old < grace {self._risk.unresolved_grace_ms}ms",
            )
            logger.info(
                "absent {} {} oid={}: {}ms old < grace {}ms, leg stays unresolved",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                age_ms,
                self._risk.unresolved_grace_ms,
            )
            return leg
        try:
            positions = await client.open_positions([leg.asset_id])
        except Exception as exc:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.refused",
                evidence="position_read_failed",
                status=leg.status,
                age_ms=age_ms,
                detail="position read failed, so absence is uncorroborated",
                error=repr(exc),
            )
            logger.warning(
                "absent {} {} oid={}: position read failed: {!r}; leg stays unresolved",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                exc,
            )
            return leg
        held = positions.get(leg.asset_id)
        if held is None:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.refused",
                evidence="position_unreported",
                status=leg.status,
                age_ms=age_ms,
                detail="position read returned no holding for the instrument",
            )
            logger.warning(
                "absent {} {} oid={}: no holding returned; leg stays unresolved",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
            )
            return leg
        if held != 0:
            self._emit_leg_state(
                pair_id,
                leg,
                phase="absent.refused",
                evidence="position_nonzero",
                status=leg.status,
                age_ms=age_ms,
                detail=f"venue reports {held} held, so the order did fill or is filling",
            )
            logger.info(
                "absent {} {} oid={}: venue reports {} held, so the order did fill or is"
                " filling; leg stays unresolved and the pair latched",
                leg.venue,
                leg.asset_id,
                leg.oid_text,
                held,
            )
            return leg
        error = (
            f"{result.error or 'order record not found'}; {leg.venue} holding 0 after {age_ms}ms"
        )
        self._emit_leg_state(
            pair_id,
            leg,
            phase="absent.cleared",
            evidence="none",
            status="error",
            venue_phase=result.venue_phase,
            age_ms=age_ms,
            detail="no order record and the venue reports holding 0",
            error=error,
        )
        logger.info(
            "absent {} {} oid={}: no order record and {} holding 0 after {}ms;"
            " clearing the unproven hold",
            leg.venue,
            leg.asset_id,
            leg.oid_text,
            leg.venue,
            age_ms,
        )
        return structs.replace(
            leg,
            status="error",
            filled_size=None,
            avg_price=None,
            error=error,
            resolved_ts_ms=_now_ms(),
        )

    async def _read_order(
        self, client: OrderResolvable, pair_id: int, leg: ExecutionLegReport
    ) -> OrderResult | None:
        """Poll one order's status a bounded number of times."""
        oid = leg.oid_text
        if oid is None:
            return None
        attempts = max(1, self._risk.pending_resolve_attempts)
        interval_s = self._risk.pending_resolve_interval_ms / 1000
        result: OrderResult | None = None
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(interval_s)
            try:
                result = await client.resolve_order(oid)
            except Exception as exc:
                logger.warning(
                    "resolve oid={} read {}/{} failed: {!r}; leaving the leg unresolved",
                    oid,
                    attempt + 1,
                    attempts,
                    exc,
                )
                self._emit_leg_state(
                    pair_id,
                    leg,
                    phase="resolve.read",
                    evidence="transport_unknown",
                    age_ms=self._submission_age_ms(leg),
                    detail="the status read failed, so the leg stays unresolved",
                    error=repr(exc),
                )
                return None
            if result.status in _TERMINAL_RESOLVE_STATUSES:
                break
        if result is not None:
            requested = leg.requested_size if leg.requested_size is not None else Decimal(0)
            self._emit_leg_state(
                pair_id,
                leg,
                phase="resolve.read",
                evidence="record_absent" if result.absent else "none",
                status=None if result.absent else _leg_status(result, requested),
                filled_size=result.filled_size,
                avg_price=result.avg_price,
                venue_phase=result.venue_phase,
                age_ms=self._submission_age_ms(leg),
                error=result.error,
            )
        return result

    def _record_unproven(self, pair_id: int, legs: Sequence[ExecutionLegReport]) -> None:
        """Log the unproven hold each leg left in the split ledger."""
        for leg in legs:
            hold = unproven_hold(leg)
            if hold is None:
                continue
            quantity, cost = hold
            logger.debug(
                "pair {} {} {}: unproven hold {} at cost {} (status {})",
                pair_id,
                leg.venue,
                leg.asset_id,
                quantity,
                cost,
                leg.status,
            )

    def _consume_unproven(self, pair_id: int, legs: Sequence[ExecutionLegReport]) -> None:
        """Move a terminal leg's unproven hold into the confirmed ledger."""
        for leg in legs:
            if leg.status in UNPROVEN_LEG_STATUSES:
                continue
            key = (pair_id, leg.asset_id)
            entry = self._unproven.pop(key, None)
            if entry is None:
                continue
            quantity, _cost = entry
            logger.debug(
                "pair {} {} {}: cleared unproven hold {} after terminal {}",
                pair_id,
                leg.venue,
                leg.asset_id,
                quantity,
                leg.status,
            )
            apply_legs(self._held, self._cost_basis, pair_id, [leg])

    def _drop_unproven(self, pair_id: int) -> None:
        """Forget every unproven entry for a pair that is flat and settled."""
        for key in [key for key in self._unproven if key[0] == pair_id]:
            quantity, cost = self._unproven.pop(key, (Decimal(0), Decimal(0)))
            logger.debug(
                "pair {} {}: dropping unproven hold {} at cost {} after a flat pass",
                pair_id,
                key[1],
                quantity,
                cost,
            )

    def _has_unproven(self, pair_id: int) -> bool:
        """Report whether one pair holds any unsettled buy quantity."""
        return any(
            quantity > 0 and owner == pair_id
            for (owner, _asset), (quantity, _cost) in self._unproven.items()
        )

    def _pair_exposure_value(self, pair: ResolvedPair) -> Decimal:
        """Value one pair's confirmed residual plus its unproven cost."""
        return pair_exposure(pair, self._held, self._cost_basis) + unproven_value(
            pair, self._unproven
        )

    def _apply_legs(self, pair_id: int, legs: Sequence[ExecutionLegReport]) -> None:
        """Apply one leg set through the confirmed/unproven split."""
        apply_legs_split(self._held, self._unproven, self._cost_basis, pair_id, legs)
        self._record_unproven(pair_id, legs)

    async def _resolve_exit_fence(self, pair_id: int) -> None:
        """Resolve a stored exit submission and settle it into its ledger."""
        fence = self._exit_fence.get(pair_id)
        if fence is None:
            return
        resolved = await self._resolve_leg(fence, pair_id)
        if resolved.status in UNPROVEN_LEG_STATUSES:
            self._exit_fence[pair_id] = resolved
            return
        if resolved.status in _FILLED_LEG_STATUSES:
            self._apply_legs(pair_id, [resolved])
            await self._apply_cash(self._ledger, pair_id, [resolved])
        self._exit_fence.pop(pair_id, None)
        logger.info(
            "pair {} exit {} {} oid={} resolved terminal {}: fence released",
            pair_id,
            resolved.venue,
            resolved.asset_id,
            _text(resolved.oid_text),
            resolved.status,
        )

    def _unproven_reasons(self, pair: ResolvedPair) -> list[str]:
        """Render why each unproven instrument keeps a pair latched."""
        reasons: list[str] = []
        for leg in pair.legs:
            entry = self._unproven.get((pair.id, leg.asset_id))
            if entry is None or entry[0] <= 0:
                continue
            reasons.append(
                f"{pair.id} {leg.venue} {leg.asset_id}: {entry[0]} unproven,"
                " no completion or exit built"
            )
        if not reasons:
            reasons.append(f"pair {pair.id}: unproven quantity keeps the pair latched")
        return reasons

    def _detect_exposure(self, report: ExecutionReport) -> ExposureReport | None:
        """Apply a settled attempt to the split ledger; report exposure. Synchronous on resolve."""
        pair = self._pairs.get(report.pair_id)
        if pair is None:
            return None
        before = self._pair_exposure.get(pair.id, Decimal(0))
        self._apply_legs(report.pair_id, report.legs)
        after = self._pair_exposure_value(pair)
        self._pair_exposure[pair.id] = after
        has_unproven = self._has_unproven(pair.id)
        if pair_is_flat(
            pair,
            self._held,
            self._cost_basis,
            self._risk.max_unmatched_dust_usdc,
            unproven=self._unproven,
        ):
            return None
        now_ms = _now_ms()
        return ExposureReport(
            pair_id=report.pair_id,
            trigger_detected_ts_ms=report.detected_ts_ms,
            action="detected",
            status="unknown" if has_unproven else _exposure_status(report.status),
            exposure_before=before,
            exposure_after=after,
            started_ts_ms=now_ms,
            completed_ts_ms=now_ms,
            legs=[],
        )

    def _trip_breaker(self, signal: ArbSignal, detected: ExposureReport) -> ExposureReport | None:
        """Trip the global breaker once aggregate exposure crosses its threshold."""
        if self._breaker_tripped:
            return None
        total = self._aggregate_exposure()
        if total < self._risk.max_unmatched_usdc:
            return None
        self._breaker_tripped = True
        self._breaker_total = total
        self._breaker_tripped_ts_ms = _now_ms()
        reason = self._breaker_reason(total)
        logger.error(reason)
        now_ms = self._breaker_tripped_ts_ms
        return ExposureReport(
            pair_id=detected.pair_id,
            trigger_detected_ts_ms=signal.detected_ts_ms,
            action="halted",
            status=detected.status,
            exposure_before=total,
            exposure_after=total,
            started_ts_ms=now_ms,
            completed_ts_ms=now_ms,
            legs=[],
            error=reason,
        )

    def _fresh_book(self, venue: Venue, asset_id: str) -> Book | None:
        """Return the cached book for one instrument when it is fresh enough."""
        book = self._books.get((venue, asset_id))
        if book is None:
            return None
        if _now_ms() - book.received_ts_ms > self._risk.exit_book_max_age_ms:
            return None
        return book

    def _exit_status(
        self, trigger: ExecutionReport, legs: Sequence[ExecutionLegReport]
    ) -> ExposureStatus:
        """Derive the exposure report's status from the attempt and its exits."""
        unestablished = trigger.status == "unknown" or any(
            leg.status in UNPROVEN_LEG_STATUSES for leg in trigger.legs
        )
        if unestablished or any(leg.status in UNPROVEN_LEG_STATUSES for leg in legs):
            return "unknown"
        return "partial"

    async def _repair(self, trigger: ExecutionReport, attempt: int) -> None:
        """Run one graded repair pass over a latched pair and report if it matters."""
        pair = self._pairs.get(trigger.pair_id)
        if pair is None:
            return
        total = len(self._risk.repair_costs)
        ceiling = self._risk.repair_costs[min(attempt, total) - 1]
        self._repair_attempts[pair.id] = attempt
        self._lifecycle.emit_pair(
            pair_id=pair.id,
            phase="repair.pass",
            detected_ts_ms=trigger.detected_ts_ms,
            rung=attempt,
            rung_count=total,
            ceiling=ceiling,
        )
        unverified_basis = any(leg.status in UNPROVEN_LEG_STATUSES for leg in trigger.legs)
        trigger = await self._resolve_report(trigger)
        self._latched_trigger[pair.id] = trigger
        await self._resolve_exit_fence(pair.id)
        self._consume_unproven(trigger.pair_id, trigger.legs)
        started_ms = _now_ms()
        before = self._pair_exposure_value(pair)
        if self._has_unproven(pair.id):
            after = self._pair_exposure_value(pair)
            self._pair_exposure[pair.id] = after
            reasons = self._unproven_reasons(pair)
            exhausted_unproven = attempt >= total
            proven_held = any(
                leg.status in _FILLED_LEG_STATUSES
                and leg.filled_size is not None
                and leg.filled_size > 0
                for leg in trigger.legs
            )
            error = (
                self._exhaustion_error(pair, attempt, reasons, proven=proven_held)
                if exhausted_unproven
                else "; ".join(reasons)
            )
            self._publish_exposure(
                ExposureReport(
                    pair_id=pair.id,
                    trigger_detected_ts_ms=trigger.detected_ts_ms,
                    action="failed" if exhausted_unproven else "detected",
                    status="unknown",
                    exposure_before=before,
                    exposure_after=after,
                    started_ts_ms=started_ms,
                    completed_ts_ms=_now_ms(),
                    legs=self._cancel_witnesses(trigger),
                    error=error,
                )
            )
            if exhausted_unproven:
                self._repair_attempts.pop(pair.id, None)
                self._watching.add(pair.id)
                self._lifecycle.emit_pair(
                    pair_id=pair.id,
                    phase="repair.exhausted",
                    detected_ts_ms=trigger.detected_ts_ms,
                    rung=attempt,
                    rung_count=total,
                    ceiling=ceiling,
                    exposure_before=before,
                    exposure_after=after,
                    error=error,
                )
                self._lifecycle.emit_pair(
                    pair_id=pair.id,
                    phase="watching",
                    detected_ts_ms=trigger.detected_ts_ms,
                    exposure_before=before,
                    exposure_after=after,
                    detail="unproven quantity keeps the pair latched",
                )
                logger.info(
                    "pair {} exhausted its ladder with unproven quantity; watching its"
                    " order ids without trading",
                    pair.id,
                )
            return
        trigger_legs = {leg.asset_id: leg for leg in trigger.legs}
        reasons: list[str] = []
        repairs: list[ExecutionLegReport] = []
        proven: set[str] = set()
        completion_legs: list[ExecutionLegReport] = []
        if self._risk.exit_mode == "complete_else_unwind":
            if pair.id in self._exit_fence:
                reasons.append(
                    f"pair {pair.id}: an exit is not terminal"
                    f" ({self._exit_fence[pair.id].status}); completion refused"
                )
            else:
                requests, refusals = self._completion_candidates(pair, trigger_legs, ceiling)
                reasons.extend(refusals)
                if requests:
                    legs, refusal = await self._complete(pair, requests, attempt)
                    completion_legs = legs
                    repairs.extend(legs)
                    self._apply_legs(pair.id, legs)
                    if refusal is not None:
                        reasons.append(refusal)
                    elif not self._pair_is_flat(pair):
                        reasons.append(
                            f"pair {pair.id} completion left residual"
                            f" {_report_value(self._pair_exposure_value(pair))} USDC latched"
                        )
        exits: list[ExecutionLegReport] = []
        if not self._pair_is_flat(pair):
            exits = await self._unwind(pair, trigger_legs, reasons, proven, attempt)
            repairs.extend(exits)
            self._apply_legs(pair.id, exits)
        after = self._pair_exposure_value(pair)
        self._pair_exposure[pair.id] = after
        dust = self._dust_write_off(pair, after)
        flat = dust is not None or self._pair_is_flat(pair)
        if not flat and not reasons:
            reasons.append(f"residual {_report_value(after)} USDC left latched")
        if not flat:
            repairs.extend(self._cancel_witnesses(trigger))
        blocked = self._has_unproven(pair.id) or pair.id in self._exit_fence
        exhausted = not flat and attempt >= total
        if flat or exhausted or blocked:
            if flat:
                action: ExposureAction = "unwound" if exits else "completed"
            elif exhausted:
                action = "failed"
            else:
                action = "detected"
            if flat:
                error = _UNVERIFIED_BASIS_ERROR if unverified_basis and completion_legs else None
            elif exhausted:
                error = self._exhaustion_error(pair, attempt, reasons, proven=bool(proven))
            else:
                error = "; ".join(reasons) or "unproven quantity keeps the pair latched"
            status = "flat" if flat else self._exit_status(trigger, repairs)
            if not flat and blocked:
                status = "unknown"
            self._publish_exposure(
                ExposureReport(
                    pair_id=pair.id,
                    trigger_detected_ts_ms=trigger.detected_ts_ms,
                    action=action,
                    status=status,
                    exposure_before=before,
                    exposure_after=after,
                    started_ts_ms=started_ms,
                    completed_ts_ms=_now_ms(),
                    legs=repairs,
                    error=error,
                )
            )
            if flat:
                self._lifecycle.emit_pair(
                    pair_id=pair.id,
                    phase="repair.unwound" if action == "unwound" else "repair.completed",
                    detected_ts_ms=trigger.detected_ts_ms,
                    exposure_before=before,
                    exposure_after=after,
                    rung=attempt,
                    rung_count=total,
                    ceiling=ceiling,
                    detail=error,
                )
            elif exhausted:
                self._lifecycle.emit_pair(
                    pair_id=pair.id,
                    phase="repair.exhausted",
                    detected_ts_ms=trigger.detected_ts_ms,
                    exposure_before=before,
                    exposure_after=after,
                    rung=attempt,
                    rung_count=total,
                    ceiling=ceiling,
                    error=error,
                )
        else:
            logger.info(
                "repair attempt {}/{} ceiling {}: {}",
                attempt,
                total,
                ceiling,
                "; ".join(reasons) or "nothing to do",
            )
        if exits:
            await self._apply_cash(self._ledger, pair.id, exits)
        if flat or exhausted:
            self._repair_attempts.pop(pair.id, None)
            if flat:
                if dust is not None:
                    self._log_dust_write_off(pair, dust)
                self._watching.discard(pair.id)
                self._latched_trigger.pop(pair.id, None)
                self._pair_exposure.pop(pair.id, None)
                self._drop_unproven(pair.id)
            else:
                self._watching.add(pair.id)
                self._lifecycle.emit_pair(
                    pair_id=pair.id,
                    phase="watching",
                    detected_ts_ms=trigger.detected_ts_ms,
                    exposure_before=before,
                    exposure_after=after,
                    detail="ladder exhausted while still latched",
                )
                logger.info(
                    "pair {} exhausted its ladder while still {} USDC latched; watching"
                    " its order ids without trading",
                    pair.id,
                    _report_value(after),
                )

    async def _watch(self, trigger: ExecutionReport) -> None:
        """Re-resolve a spent pair's legs without ever trading it again."""
        pair = self._pairs.get(trigger.pair_id)
        if pair is None:
            self._watching.discard(trigger.pair_id)
            self._latched_trigger.pop(trigger.pair_id, None)
            return
        before = self._pair_exposure_value(pair)
        fenced_before = pair.id in self._exit_fence
        resolved = await self._resolve_report(trigger)
        self._latched_trigger[pair.id] = resolved
        await self._resolve_exit_fence(pair.id)
        changed = resolved is not trigger or fenced_before != (pair.id in self._exit_fence)
        self._consume_unproven(pair.id, resolved.legs)
        after = self._pair_exposure_value(pair)
        self._pair_exposure[pair.id] = after
        if self._has_unproven(pair.id) or pair.id in self._exit_fence:
            message = "watch pair {}: still {} USDC latched with an unresolved quantity"
            latched = _report_value(after)
            if changed:
                logger.info(message, pair.id, latched)
            else:
                logger.debug(message, pair.id, latched)
            return
        dust = self._dust_write_off(pair, after)
        if dust is None and not self._pair_is_flat(pair):
            message = "watch pair {}: still {} USDC latched after resolution"
            latched = _report_value(after)
            if changed:
                logger.info(message, pair.id, latched)
            else:
                logger.debug(message, pair.id, latched)
            return
        if dust is not None:
            self._log_dust_write_off(pair, dust)
        self._watching.discard(pair.id)
        self._repair_attempts.pop(pair.id, None)
        self._latched_trigger.pop(pair.id, None)
        self._pair_exposure.pop(pair.id, None)
        self._drop_unproven(pair.id)
        now_ms = _now_ms()
        self._publish_exposure(
            ExposureReport(
                pair_id=pair.id,
                trigger_detected_ts_ms=resolved.detected_ts_ms,
                action="completed",
                status="flat",
                exposure_before=before,
                exposure_after=after,
                started_ts_ms=now_ms,
                completed_ts_ms=now_ms,
                legs=[],
                error=None,
            )
        )
        self._lifecycle.emit_pair(
            pair_id=pair.id,
            phase="flat",
            detected_ts_ms=resolved.detected_ts_ms,
            exposure_before=before,
            exposure_after=after,
            detail="watch resolution left the pair flat",
        )

    def _confirmed_owner(self, pair: ResolvedPair) -> tuple[Venue, str, Decimal] | None:
        """Return the first confirmed holding that keeps a pair latched."""
        residuals = pair_residuals(pair, self._held)
        for leg, residual in zip(pair.legs, residuals, strict=True):
            if residual > 0:
                return leg.venue, leg.asset_id, residual
        for leg in pair.legs:
            quantity = self._held.get((pair.id, leg.asset_id), Decimal(0))
            if quantity > 0:
                return leg.venue, leg.asset_id, quantity
        return None

    def _exhaustion_error(
        self,
        pair: ResolvedPair,
        attempt: int,
        reasons: Sequence[str],
        *,
        proven: bool,
    ) -> str:
        """Render the terminal repair report's error, naming the spent budget."""
        total = len(self._risk.repair_costs)
        used = min(attempt, total)
        detail = "; ".join(reasons) or "unknown refusal"
        if proven:
            owner = self._confirmed_owner(pair)
            if owner is None:
                tail = f"operator action required: flatten pair {pair.id} at the venue"
            else:
                venue, asset, quantity = owner
                tail = (
                    f"operator action required: flatten {_report_value(quantity)} of"
                    f" {asset} on {venue} (pair {pair.id}) at the venue"
                )
        else:
            tail = "nothing is proven held; no venue action: waiting for the order-status answer"
        return f"repair attempts exhausted ({used}/{total}): {tail}; {detail}"

    def _pair_size_step(self, pair: ResolvedPair) -> Decimal:
        """Return the coarsest size increment every leg of a pair accepts."""
        steps: list[Decimal] = []
        for leg in pair.legs:
            tick_size = None
            if leg.venue == "polymarket":
                market = self._metadata.get(leg.asset_id)
                tick_size = None if market is None else market.tick_size
            steps.append(size_step(leg.venue, tick_size))
        return coarsest_step(steps)

    def _pair_is_flat(self, pair: ResolvedPair) -> bool:
        """Report whether a pair is flat, exactly or within the dust tolerance."""
        if pair.id in self._exit_fence:
            return False
        return pair_is_flat(
            pair,
            self._held,
            self._cost_basis,
            self._risk.max_unmatched_dust_usdc,
            unproven=self._unproven,
        )

    def _dust_write_off(self, pair: ResolvedPair, exposure: Decimal) -> Decimal | None:
        """Return the confirmed residual a dust write-off accepts, if this pass is one."""
        if self._has_unproven(pair.id) or pair.id in self._exit_fence:
            return None
        if exposure <= 0 or exposure > self._risk.max_unmatched_dust_usdc:
            return None
        if pair_is_flat(pair, self._held, unproven=self._unproven) or not self._pair_is_flat(pair):
            return None
        return exposure

    def _log_dust_write_off(self, pair: ResolvedPair, value: Decimal) -> None:
        """Log the one residual a dust-flat pass writes off and leaves at the venue."""
        owner = exposure_owner(pair, self._held, self._cost_basis)
        venue, asset, exposure = owner if owner is not None else (None, None, value)
        logger.warning(
            "pair {} flat within dust tolerance {} USDC: writing off {} USDC on {} {}"
            " (pair residual {} USDC); the residual is left at the venue",
            pair.id,
            self._risk.max_unmatched_dust_usdc,
            _report_value(exposure),
            venue,
            asset,
            _report_value(value),
        )

    def _completion_candidates(
        self,
        pair: ResolvedPair,
        trigger_legs: Mapping[str, ExecutionLegReport],
        ceiling: Decimal,
    ) -> tuple[list[PlannedLeg], list[str]]:
        """Return the buy requests that would level a pair, or why none are built."""
        if self._has_unproven(pair.id):
            return [], self._unproven_reasons(pair)
        fence = self._exit_fence.get(pair.id)
        if fence is not None:
            return [], [
                f"pair {pair.id}: an exit is not terminal ({fence.status}), completion refused"
            ]
        missing = missing_quantities(pair, self._held)
        if not missing:
            return [], []
        try:
            step = self._pair_size_step(pair)
        except GridError as exc:
            return [], [f"pair {pair.id}: a leg's size grid is unknown ({exc}), completion refused"]
        sized = [(leg, quantize_buy(quantity, step)) for leg, quantity in missing]
        dust = [
            f"{pair.id} {leg.venue} {leg.asset_id}: missing {_report_value(quantity)}"
            f" is below one {step} size step, dust left latched and no order built"
            for (leg, quantity), (_, quantized) in zip(missing, sized, strict=True)
            if quantized == 0
        ]
        requests_missing = [(leg, quantized) for leg, quantized in sized if quantized > 0]
        if not requests_missing:
            return [], dust
        unestablished = [
            leg for leg in trigger_legs.values() if leg.status in UNPROVEN_LEG_STATUSES
        ]
        if unestablished:
            return [], [
                f"{pair.id} {leg.venue} {leg.asset_id}: leg outcome is not established"
                f" ({leg.status}), pair left latched"
                for leg in unestablished
            ]
        asks: dict[str, Decimal] = {}
        fallbacks: dict[str, Decimal] = {}
        reasons: list[str] = list(dust)
        for leg, quantity in requests_missing:
            source = trigger_legs.get(leg.asset_id)
            if source is None or source.status in UNPROVEN_LEG_STATUSES:
                reasons.append(
                    f"{pair.id} {leg.venue} {leg.asset_id}: missing leg has no established"
                    f" outcome, {_report_value(quantity)} left uncompleted"
                )
                return [], reasons
            book = self._fresh_book(leg.venue, leg.asset_id)
            if book is None or not book.asks:
                reasons.append(
                    f"{pair.id} {leg.venue} {leg.asset_id}: no fresh ask to complete"
                    f" against, {_report_value(quantity)} left latched"
                )
                return [], reasons
            asks[leg.asset_id] = book.asks[0].price
            fallback = source.avg_price if source.avg_price is not None else source.price
            if fallback is not None:
                fallbacks[leg.asset_id] = fallback
        cost = completion_cost(pair, self._held, self._cost_basis, asks, fallbacks)
        if cost is None or cost >= ceiling:
            reasons.append(
                f"pair {pair.id} completion cost {_text(_report_value(cost))} is not below"
                f" ceiling {ceiling}: unwinding the over-held leg instead"
            )
            return [], reasons
        return [
            PlannedLeg(
                venue=leg.venue,
                asset_id=leg.asset_id,
                price=asks[leg.asset_id],
                size=quantity,
                notional=quantity * asks[leg.asset_id],
            )
            for leg, quantity in requests_missing
        ], dust

    async def _complete(
        self, pair: ResolvedPair, requests: Sequence[PlannedLeg], attempt: int
    ) -> tuple[list[ExecutionLegReport], str | None]:
        """Submit one IOC buy per missing leg through the balance gate."""
        notionals = [request.notional for request in requests]
        plan = ExecutionPlan(
            pair_id=pair.id,
            size=max((request.size for request in requests), default=Decimal(0)),
            cheapest_leg_notional=min(notionals, default=Decimal(0)),
            total_notional=sum(notionals, Decimal(0)),
            legs=list(requests),
        )
        admitted = self._admitted_notional + plan.total_notional
        if admitted > self._execution.max_run_notional:
            return [], (
                f"pair {pair.id} completion notional {plan.total_notional} would take the"
                f" run to {admitted}, above execution.max_run_notional"
                f" {self._execution.max_run_notional}: completion refused"
            )
        try:
            reservation = await self._balance_gate(self._ledger, plan)
        except PreflightError as exc:
            return [], f"pair {pair.id} completion unfunded: {exc}"
        self._admitted_notional = admitted
        try:
            placed_pairs = [(request, self._client(request.venue)) for request in requests]
        except PreflightError as exc:
            self._release_reservation(reservation)
            return [], f"pair {pair.id} completion refused: {exc}"
        try:
            placed = await asyncio.gather(
                *(
                    self._place(
                        request,
                        client,
                        pair_id=pair.id,
                        direction="buy",
                        reduce_only=False,
                        rung=attempt,
                    )
                    for request, client in placed_pairs
                )
            )
        finally:
            self._release_reservation(reservation)
        legs = [report for report, _transmitted in placed]
        await self._apply_cash(self._ledger, pair.id, legs)
        return legs, None

    async def _unwind(
        self,
        pair: ResolvedPair,
        trigger_legs: Mapping[str, ExecutionLegReport],
        reasons: list[str],
        proven: set[str],
        attempt: int,
    ) -> list[ExecutionLegReport]:
        """Sell over-held confirmed legs the venue proves it holds. Never while unproven."""
        if self._has_unproven(pair.id):
            reasons.extend(self._unproven_reasons(pair))
            return []
        fence = self._exit_fence.get(pair.id)
        if fence is not None:
            reasons.append(
                f"pair {pair.id}: an exit is not terminal ({fence.status}), no second exit built"
            )
            return []
        exits: list[ExecutionLegReport] = []
        try:
            step = self._pair_size_step(pair)
        except GridError as exc:
            reasons.append(f"pair {pair.id}: a leg's size grid is unknown ({exc}), no exit built")
            return []
        for leg, residual in zip(pair.legs, pair_residuals(pair, self._held), strict=True):
            if residual <= 0:
                continue
            source = trigger_legs.get(leg.asset_id)
            reason = await self._exit_refusal(pair, leg, residual, source, proven)
            if reason is not None:
                reasons.append(reason)
                continue
            size = quantize_sell(residual, step)
            if size == 0:
                reasons.append(
                    f"{leg.venue} {leg.asset_id}: residual {residual} is below one {step}"
                    " size step, dust left latched and no exit built"
                )
                continue
            held = self._held.get((pair.id, leg.asset_id), Decimal(0))
            size = min(size, held)
            book = self._fresh_book(leg.venue, leg.asset_id)
            client = None if self._clients is None else self._clients.get(leg.venue)
            if source is None or book is None or client is None:
                reasons.append(
                    f"{leg.venue} {leg.asset_id}: no confirmed fill or fresh book,"
                    f" residual {residual} left latched"
                )
                continue
            bid = book.bids[0].price
            fallback = source.avg_price if source.avg_price is not None else source.price
            entry = entry_price(pair.id, leg.asset_id, self._held, self._cost_basis, fallback)
            marginal = entry if source.avg_price is None else max(entry, source.avg_price)
            floor = marginal - self._risk.max_exit_slippage
            if bid < floor:
                reasons.append(
                    f"{leg.venue} {leg.asset_id}: bid {bid} below marginal entry floor"
                    f" {floor}, residual {_report_value(residual)} left latched"
                )
                continue
            notional = size * bid
            if leg.venue == "hyperliquid" and notional < HL_MIN_NOTIONAL:
                reasons.append(
                    f"{leg.venue} {leg.asset_id}: residual notional"
                    f" {_report_value(notional)} below {HL_MIN_NOTIONAL} USDC minimum,"
                    f" residual {_report_value(residual)} left latched"
                )
                continue
            request = PlannedLeg(
                venue=leg.venue,
                asset_id=leg.asset_id,
                price=bid,
                size=size,
                notional=notional,
            )
            exit_leg, transmitted = await self._place(
                request,
                client,
                pair_id=pair.id,
                direction="sell",
                reduce_only=leg.venue == "hyperliquid",
                rung=attempt,
            )
            if transmitted and exit_leg.status in UNPROVEN_LEG_STATUSES:
                self._exit_fence[pair.id] = exit_leg
                logger.info(
                    "pair {} {} {}: exit {} oid={} is not terminal; fencing further"
                    " completion and exits until the venue answers",
                    pair.id,
                    leg.venue,
                    leg.asset_id,
                    exit_leg.status,
                    _text(exit_leg.oid_text),
                )
                exits.append(exit_leg)
                break
            if not transmitted:
                reasons.append(
                    f"{leg.venue} {leg.asset_id}: exit refused before transmission"
                    f" ({exit_leg.error}), residual {residual} left latched"
                )
            exits.append(exit_leg)
        return exits

    async def _exit_refusal(
        self,
        pair: ResolvedPair,
        leg: ResolvedLeg,
        residual: Decimal,
        source: ExecutionLegReport | None,
        proven: set[str],
    ) -> str | None:
        """Return why one over-held leg must not be sold, or None when it may be."""
        if source is not None and await self._holding_proven(source, residual):
            proven.add(leg.asset_id)
        else:
            return (
                f"{pair.id} {leg.venue} {leg.asset_id}: no confirmed fill,"
                f" residual {residual} left latched"
            )
        book = self._fresh_book(leg.venue, leg.asset_id)
        if book is None:
            return (
                f"{pair.id} {leg.venue} {leg.asset_id}: no fresh book,"
                f" residual {residual} left latched"
            )
        if not book.bids:
            return (
                f"{pair.id} {leg.venue} {leg.asset_id}: no bid to sell into,"
                f" residual {residual} left latched"
            )
        return None

    async def _holding_proven(self, leg: ExecutionLegReport, residual: Decimal) -> bool:
        """Report whether the venue itself proves this leg holds the residual."""
        if leg.status in _FILLED_LEG_STATUSES:
            return True
        if leg.status not in _UNRESOLVED_LEG_STATUSES:
            return False
        client = None if self._clients is None else self._clients.get(leg.venue)
        if client is None:
            return False
        try:
            positions = await client.open_positions([leg.asset_id])
        except Exception as exc:
            logger.warning(
                "reconcile {} {}: position read failed: {!r}; residual left latched",
                leg.venue,
                leg.asset_id,
                exc,
            )
            return False
        held = positions.get(leg.asset_id)
        if held is None or held < residual:
            logger.info(
                "reconcile {} {}: venue reports {} held against residual {}; residual left latched",
                leg.venue,
                leg.asset_id,
                _text(held),
                _report_value(residual),
            )
            return False
        logger.info(
            "reconcile {} {}: venue reports {} held against residual {}; sellable",
            leg.venue,
            leg.asset_id,
            held,
            _report_value(residual),
        )
        return True

    def _publish_exposure(self, report: ExposureReport) -> None:
        """Publish one exposure report on the bus and log its summary."""
        report = structs.replace(
            report,
            exposure_before=_report_value(report.exposure_before),
            exposure_after=_report_value(report.exposure_after),
            legs=[self._report_leg(leg) for leg in report.legs],
        )
        self.publish(report)
        _log_exposure(report)

    def _report_leg(self, leg: ExecutionLegReport) -> ExecutionLegReport:
        """Quantize one leg report for publication without touching the ledger."""
        return structs.replace(
            leg,
            requested_size=_report_value(leg.requested_size),
            price=_report_value(leg.price),
            requested_notional=_report_value(leg.requested_notional),
            filled_size=_report_value(leg.filled_size),
            avg_price=self._report_avg_price(leg),
        )

    def _report_avg_price(self, leg: ExecutionLegReport) -> Decimal | None:
        """Publish one fill's average price at the sink's six-decimal scale."""
        return _report_value(leg.avg_price)

    def _plan(self, signal: ArbSignal, now_ms: int) -> ExecutionPlan:
        """Run the equal-quantity planner and its preflight gates for one signal."""
        pair = self._pairs.get(signal.pair_id)
        if pair is None:
            raise PreflightError(f"pair {signal.pair_id} fired but is not configured for execution")
        if self._clients is not None:
            for leg in signal.legs:
                self._client(leg.venue)
        return plan_signal(signal, pair, self._execution, now_ms=now_ms, markets=self._metadata)

    def _client(self, venue: Venue) -> ExecutionClient:
        """Return the armed client for one leg's venue."""
        clients = self._clients
        client = None if clients is None else clients.get(venue)
        if client is None:
            raise PreflightError(
                f"no armed execution client for venue {venue}:"
                " the run is not live for that venue, no order was built"
            )
        return client

    def _venue_requirements(self, plan: ExecutionPlan) -> dict[Venue, Decimal]:
        """Sum the plan's required notional per venue it touches."""
        required: dict[Venue, Decimal] = {}
        for leg in plan.legs:
            required[leg.venue] = required.get(leg.venue, Decimal(0)) + leg.notional
        return required

    def _reserved(self, venue: Venue) -> Decimal:
        """Sum the notional every in-flight attempt reserved on one venue."""
        return sum(
            (reservation.get(venue, Decimal(0)) for reservation in self._reservations.values()),
            Decimal(0),
        )

    async def _balance_gate(self, ledger: dict[Venue, _LedgerBalance], plan: ExecutionPlan) -> int:
        """Require each venue's balance to cover its legs. Atomic under lock; no await."""
        required = self._venue_requirements(plan)
        async with self._ledger_lock:
            for venue, need in required.items():
                entry = ledger.get(venue)
                if entry is None:
                    raise PreflightError(
                        f"no known balance for venue {venue}:"
                        " the run cannot verify the venue can cover its legs,"
                        " no order was built"
                    )
                available = entry.balance - self._reserved(venue)
                if available < need:
                    raise PreflightError(
                        f"{venue} balance {available} < required {need} for its legs:"
                        " attempt skipped until the venue can cover the order"
                    )
            self._attempt_seq += 1
            self._reservations[self._attempt_seq] = dict(required)
            return self._attempt_seq

    def _release_reservation(self, seq: int) -> None:
        """Release one settled attempt's reservation from the ledger."""
        self._reservations.pop(seq, None)

    async def _refresh_venue(
        self, ledger: dict[Venue, _LedgerBalance], venue: Venue, context: str
    ) -> None:
        """Re-read one venue's balance and adopt the venue's own answer."""
        client = None if self._clients is None else self._clients.get(venue)
        if client is None:
            logger.warning(
                "{}: {} balance refresh skipped, no armed client for the venue;"
                " keeping the ledger estimate",
                context,
                venue,
            )
            return
        entry = ledger.get(venue)
        version = None if entry is None else entry.version
        try:
            value = await client.available_balance()
        except Exception as exc:
            logger.warning(
                "{}: {} balance refresh failed: {!r}; keeping the ledger estimate",
                context,
                venue,
                exc,
            )
            return
        current = ledger.get(venue)
        current_version = None if current is None else current.version
        if current_version != version:
            logger.info(
                "{}: discarded stale {} balance {} (ledger version {} changed during the"
                " read); keeping the adjusted estimate {}",
                context,
                venue,
                value,
                version,
                None if current is None else current.balance,
            )
            return
        ledger[venue] = _LedgerBalance(
            balance=value, version=0 if current is None else current.version
        )
        logger.info("{}: adopted {} balance {}", context, venue, value)

    async def _settle(
        self,
        ledger: dict[Venue, _LedgerBalance],
        report: ExecutionReport | None,
        reservation: int,
    ) -> None:
        """Settle one finished attempt against the ledger, then re-adopt the venues."""
        self._release_reservation(reservation)
        if report is None:
            return
        await self._apply_cash(ledger, report.pair_id, report.legs)

    async def _apply_cash(
        self,
        ledger: dict[Venue, _LedgerBalance],
        pair_id: int,
        legs: Sequence[ExecutionLegReport],
    ) -> None:
        """Apply one set of settled legs' signed cash flow, then refresh its venues."""
        flows: dict[Venue, Decimal] = {}
        evidence: list[Venue] = []
        for leg in legs:
            if _insufficient_evidence(leg) and leg.venue not in evidence:
                evidence.append(leg.venue)
            flow = _leg_cash_flow(leg)
            if flow != 0:
                flows[leg.venue] = flows.get(leg.venue, Decimal(0)) + flow
        for venue, flow in flows.items():
            entry = ledger.get(venue)
            if entry is None:
                logger.warning(
                    "ledger: pair {} moved {} on unseeded venue {}", pair_id, flow, venue
                )
                continue
            adjusted = entry.balance - flow
            ledger[venue] = _LedgerBalance(balance=adjusted, version=entry.version + 1)
            logger.info(
                "ledger: pair {} moved {} on {}, estimated balance {} until the venue answers",
                pair_id,
                flow,
                venue,
                adjusted,
            )
        refreshed: list[Venue] = []
        for venue in (*flows, *evidence):
            if venue not in refreshed:
                refreshed.append(venue)
        for venue in refreshed:
            await self._refresh_venue(ledger, venue, f"pair {pair_id} settle")

    def _start_repair_loop(self) -> asyncio.Task[None] | None:
        """Start the persistent repair loop for an armed run."""
        if not self._clients:
            return None
        logger.info(
            "repair: sweeping latched pairs every {}ms over {} rung(s) of {}",
            self._risk.repair_interval_ms,
            len(self._risk.repair_costs),
            ", ".join(_text(cost) for cost in self._risk.repair_costs),
        )
        return asyncio.create_task(self._repair_loop(), name="arb-exec:repair")

    async def _repair_loop(self) -> None:
        """Re-evaluate every latched pair once per repair interval, forever."""
        interval_s = self._risk.repair_interval_ms / 1000
        while True:
            await asyncio.sleep(interval_s)
            for pair_id in tuple(self._latched_trigger):
                task = self._inflight.get(pair_id)
                if task is not None and not task.done():
                    continue
                if pair_id in self._repairing:
                    continue
                trigger = self._latched_trigger.get(pair_id)
                if trigger is None:
                    continue
                self._repairing.add(pair_id)
                attempt = 0
                try:
                    if pair_id in self._watching:
                        await self._watch(trigger)
                        continue
                    attempt = self._repair_attempts.get(pair_id, 0) + 1
                    await self._repair(trigger, attempt=attempt)
                except Exception as exc:
                    logger.warning(
                        "repair pair {} pass failed after attempt {}: {!r}",
                        pair_id,
                        attempt,
                        exc,
                    )
                finally:
                    self._repairing.discard(pair_id)
                    self._write_status()

    def _start_maintenance(self) -> asyncio.Task[None] | None:
        """Start the ledger's TTL maintenance loop for an armed, seeded run."""
        if not self._clients:
            return None
        ledger = self._ledger
        interval_s = self._execution.balance_refresh_ms / 1000
        logger.info(
            "ledger: refreshing {} venue balance(s) every {}ms",
            len(ledger),
            self._execution.balance_refresh_ms,
        )
        return asyncio.create_task(
            self._maintenance_loop(ledger, interval_s), name="arb-exec:balance-refresh"
        )

    async def _stop_loop(self, task: asyncio.Task[None]) -> None:
        """Cancel one maintenance loop and wait for it to finish."""
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _maintenance_loop(
        self, ledger: dict[Venue, _LedgerBalance], interval_s: float
    ) -> None:
        """Re-adopt every armed venue's balance on the configured TTL, forever."""
        while True:
            await asyncio.sleep(interval_s)
            for venue in tuple(ledger):
                await self._refresh_venue(ledger, venue, "balance ttl")

    async def _attempt(
        self,
        signal: ArbSignal,
        plan: ExecutionPlan,
        started_ms: int,
    ) -> ExecutionReport:
        """Place every planned leg as one IOC/FAK buy set and report each outcome."""
        legs = await asyncio.gather(
            *(self._submit(leg, self._client(leg.venue), plan.pair_id) for leg in plan.legs)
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

    async def _submit(
        self, leg: PlannedLeg, client: ExecutionClient, pair_id: int
    ) -> ExecutionLegReport:
        """Place one leg's buy IOC/FAK order and capture its outcome on its own."""
        report, _transmitted = await self._place(
            leg, client, pair_id=pair_id, direction="buy", reduce_only=False
        )
        return report

    async def _place(
        self,
        leg: PlannedLeg,
        client: ExecutionClient,
        *,
        pair_id: int,
        direction: Direction,
        reduce_only: bool,
        rung: int | None = None,
    ) -> tuple[ExecutionLegReport, bool]:
        """Submit one IOC order once; a pre-send rejection latches nothing."""
        if direction == "buy" and self._breaker_tripped:
            refused_ms = _now_ms()
            report = _rejected_leg(
                leg,
                ExecutionRejection(
                    "circuit breaker tripped before submission:"
                    f" {self._breaker_reason(self._aggregate_exposure())}"
                ),
                refused_ms,
                refused_ms,
                direction,
            )
            self._emit_leg_submission(pair_id, report, rung=rung, evidence="venue_rejected")
            return report, False
        order = StandardOrder(
            venue=leg.venue,
            asset_id=leg.asset_id,
            direction=direction,
            size=leg.size,
            price=leg.price,
            order_type="limit",
            tif="ioc",
            reduce_only=reduce_only,
        )
        submitted_ms = _now_ms()
        try:
            result = await client.place_order(order)
        except ExecutionRejection as exc:
            logger.warning(
                "execution request rejected before transmission for {} {} {}: {}",
                direction,
                leg.venue,
                leg.asset_id,
                exc,
            )
            report = _rejected_leg(leg, exc, submitted_ms, _now_ms(), direction)
            self._emit_leg_submission(pair_id, report, rung=rung, evidence="venue_rejected")
            return report, False
        except Exception as exc:
            logger.warning(
                "execution submission is ambiguous for {} {} {}: {!r}",
                direction,
                leg.venue,
                leg.asset_id,
                exc,
            )
            report = _ambiguous_leg(leg, exc, submitted_ms, _now_ms(), direction)
            self._emit_leg_submission(pair_id, report, rung=rung, evidence="transport_unknown")
            return report, True
        report = _submitted_leg(leg, result, submitted_ms, _now_ms(), direction)
        self._emit_leg_submission(
            pair_id, report, rung=rung, evidence="none", venue_phase=result.venue_phase
        )
        return report, True

    def _emit_leg_submission(
        self,
        pair_id: int,
        report: ExecutionLegReport,
        *,
        rung: int | None,
        evidence: LegEvidence,
        venue_phase: str | None = None,
    ) -> None:
        """Record one submission attempt and the venue answer it drew."""
        self._lifecycle.emit_leg(
            pair_id=pair_id,
            venue=report.venue,
            asset_id=report.asset_id,
            direction=report.direction,
            phase="exit.submitted" if report.direction == "sell" else "submitted",
            status=report.status,
            oid_text=report.oid_text,
            client_order_id=report.client_order_id,
            requested_size=report.requested_size,
            price=report.price,
            filled_size=report.filled_size,
            avg_price=report.avg_price,
            rung=rung,
            evidence=evidence,
            venue_phase=venue_phase,
            error=report.error,
        )

    def _submission_age_ms(self, leg: ExecutionLegReport) -> int | None:
        """Measure how old a leg's submission is, for a resolve or absence event."""
        if leg.submitted_ts_ms is None:
            return None
        return _now_ms() - leg.submitted_ts_ms

    def _emit_leg_state(
        self,
        pair_id: int,
        leg: ExecutionLegReport,
        *,
        phase: LegPhase,
        evidence: LegEvidence = "none",
        status: ExecutionLegStatus | None = None,
        filled_size: Decimal | None = None,
        avg_price: Decimal | None = None,
        venue_phase: str | None = None,
        age_ms: int | None = None,
        detail: str | None = None,
        error: str | None = None,
    ) -> None:
        """Record one leg state change that is not a fresh submission."""
        self._lifecycle.emit_leg(
            pair_id=pair_id,
            venue=leg.venue,
            asset_id=leg.asset_id,
            direction=leg.direction,
            phase=phase,
            status=status,
            oid_text=leg.oid_text,
            client_order_id=leg.client_order_id,
            requested_size=leg.requested_size,
            price=leg.price,
            filled_size=filled_size,
            avg_price=avg_price,
            age_ms=age_ms,
            evidence=evidence,
            venue_phase=venue_phase,
            detail=detail,
            error=error,
        )

    def _emit_resolve_unavailable(self, pair_id: int, leg: ExecutionLegReport) -> None:
        """Record that a leg's venue offers no way to read its order back."""
        if not self._lifecycle.enabled:
            return
        key = (self._lifecycle.begin(pair_id), leg.venue, leg.asset_id, leg.oid_text)
        if key in self._resolve_unavailable:
            return
        self._resolve_unavailable.add(key)
        self._emit_leg_state(
            pair_id,
            leg,
            phase="resolve.unavailable",
            age_ms=self._submission_age_ms(leg),
            detail="venue has no order-resolving client, so the leg cannot be read back",
        )

    def _skipped(self, signal: ArbSignal, now_ms: int, message: str) -> ExecutionReport:
        """Build the report for a signal that produced no order at all."""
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
        """Build the observation-mode report for a planned signal."""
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
        """Publish one report on the bus and log its human-readable summary."""
        report = structs.replace(
            report,
            requested_size=_report_value(report.requested_size),
            cheapest_leg_notional=_report_value(report.cheapest_leg_notional),
            total_notional=_report_value(report.total_notional),
            legs=[self._report_leg(leg) for leg in report.legs],
        )
        self.publish(report)
        _log_report(report, _OBSERVATION_NOTE if report.status == "planned" else "")
