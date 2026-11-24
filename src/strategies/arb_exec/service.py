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

When the run is armed, the service first seeds its own balance ledger from the
clients it owns: one account-level USDC read per venue, taken before the pump
consumes a signal, and a venue whose answer cannot be read refuses the run
before any order. Every attempt is then gated on venue funds before any order
is built: a plan that requires more of a venue's USDC than is available — the
venue's last known balance minus what other in-flight attempts have already
reserved — is published as one ``skipped`` report, whole attempt or nothing.
The gate is judged per attempt and never latched: a passing attempt reserves
its required notional until it settles, and the next signal for the pair
re-evaluates from scratch. When the attempt settles, its reservation is
released, each venue it spent from has the money that actually left subtracted
from the ledger estimate, and the venue's own answer is then re-adopted; a leg
whose error text carries insufficient-balance evidence forces the same
re-adoption for its venue even when nothing was spent. A maintenance loop
re-adopts every armed venue's balance on the configured TTL, so an operator
top-up becomes visible without an attempt. Balance reads happen only on those
triggers, never on the order path.

The armed path also keeps a split exposure ledger. Confirmed quantity — the
venues' own filled sizes — is the only tradable inventory; every buy the venue
has not settled (``pending``, ``resting`` or ``unknown``) is held separately at
its whole requested size and limit price. An unproven quantity only ever adds
exposure: it can never cancel a confirmed fill. A one-leg fill, a short fill or
an unresolved submission therefore leaves a pair with an unmatched residual; the
ledger values the confirmed residual at the leg's average entry price plus the
unproven cost, latches the pair, and reports it as an ``ExposureReport`` so the
exposure reaches Telegram and parquet as well as the log. A pair's latch clears
only when its confirmed residual reaches zero, it holds no unproven quantity and
it has no non-terminal submission — never on a timer. A confirmed residual valued
at no more than ``risk.max_unmatched_dust_usdc`` is the exception, and only when
nothing about the pair is unresolved: two venue grids that never meet leave no
quantity worth trading, so such a pair is written off in one log line, unlatched
and reported flat, and the dust itself stays at the venue. Aggregate exposure
sums confirmed holdings per ``(venue, asset)`` and adds the unproven cost by the
same instrument, and once it crosses ``risk.max_unmatched_usdc`` it trips a
run-wide breaker that refuses every armed attempt until a restart whose arm read
finds every venue flat.

The service also repairs a latched pair from the cached books, persistently and
graded. Its default mode completes the missing side first, but only when every
leg of the triggering attempt has an established outcome and the pair holds no
unproven quantity: a ``pending``, ``resting`` or ``unknown`` leg leaves the
pair's true quantity on that side unknown, so buying the other side would level
a guess. Once the pair's legs are all established, completion proceeds when
every missing leg has a fresh book and the blended cost is strictly below this
attempt's rung of ``risk.repair_costs``, and one IOC buy per missing leg goes
through the same balance gate as an entry. Otherwise — or when the completion is
refused or fills short — it sells the residual of a leg whose fill the venue
confirmed at the live best bid, subject to a price floor and the venue's minimum
notional, and never sells an ``unknown`` leg it cannot prove it owns. The first
rung is the immediate pass after the attempt settles; a repair loop re-resolves
and re-prices every latched pair once per ``repair_interval_ms``, so a bounced
completion is retried at a refreshed touch under a slightly worse ceiling. The
ladder's length is the attempt budget, and when it is spent the pair is left to
the operator with one ``failed`` report naming the exhausted budget and, when a
holding is proven, the instrument that keeps it latched. Exhaustion
stops trading, not resolving: the spent pair moves to a watch set that keeps
re-reading its order ids and applying terminal answers — never pricing,
completing or unwinding — so a late venue answer can clear it and unlatch it
without a restart. An exit is fenced per pair, not per run: a sell whose venue
answer is ``pending``, ``resting`` or ``unknown`` records a per-pair exit fence
that refuses further completion and exit submissions until the venue answers,
while a confirmed fill is applied to the ledger and a confirmed non-fill
releases the fence, so a zero-fill sell no longer burns the episode's only
exit. A partial completion or sell reduces the residual and consumes its rung.
The repair legs get their own ``ExposureReport`` — when a pass leaves the pair
flat, leaves an unproven quantity, or is the terminal rung — and credit or charge
the balance ledger when the venue confirms them, including a fence fill resolved
on a later pass. Adopting an existing position remains deferred.

Failures are reported, never retried or cancelled — with one exception. A leg the
client refuses *before* transmission — an off-grid size, an unsupported
time-in-force, a malformed asset id — is reported as ``error`` and contributes
nothing to the ledger, because the venue never saw the request; only a failure
raised after submission (a transport timeout, a non-200, a venue error) is
``unknown`` and held as unproven. Every order this service submits is
immediate-or-cancel, so a venue answer that leaves
a leg ``LIVE`` (resolved to ``resting``) is an anomaly: after
``risk.unresolved_grace_ms`` the run cancels that order once per
``(venue, asset)`` per run behind ``risk.cancel_stuck_fak``, logs the result and
keeps the unproven hold, because a cancel does not prove no fill. A leg whose
submission outcome could not be established is ``unknown`` and keeps the client
order id it was sent with, and a leg that filled while another did not leaves the
exposure visible as a ``partial`` pair and latched. A venue that answered ``pending`` or
``resting`` is re-read from that venue's own order-status endpoint before the
attempt is published and again at the top of every repair pass, so a delayed leg
becomes a real holding or a proven non-fill before any repair decides; while it
stays unresolved its whole request stays in the unproven map, and only a
terminal venue answer moves it into the confirmed ledger at the venue's own
numbers. An order the venue holds no record of is an *absence* rather than a
failed read, and absence clears that unproven hold only when two witnesses
agree — the leg is older than ``risk.unresolved_grace_ms`` and the venue's own
position read reports zero — so a delayed order that is still matching is never
cleared on one negative answer. One attempt per pair is in
flight at a time: a signal arriving while its pair is still executing is
reported as ``skipped`` instead of stacked on top of it. The service owns the
clients it was given and closes them during shutdown, after its in-flight
attempts have published their reports.
"""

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
    """Raised when an armed run finds a venue already holding inventory.

    An armed run starts only from a flat account: adopting or valuing an
    existing position is deferred, so the operator flattens at the venue first.
    """


class _LedgerBalance(Struct, frozen=True):
    """One venue's known account-level USDC balance in the execution ledger.

    ``balance`` is the venue's last adopted trading balance; the in-flight
    reservations are held separately on the service, keyed by attempt.
    ``version`` is bumped by every local cash adjustment, so a balance read
    issued before an adjustment can be recognized as a possibly stale
    pre-adjustment snapshot and discarded instead of overwriting the adjusted
    estimate.
    """

    balance: Decimal
    version: int = 0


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


def _report_value(value: Decimal | None) -> Decimal | None:
    """Shorten one report value to the sink's scale.

    The parquet sink stores every Decimal at six places, so publishing a longer
    quotient means Telegram and the dataset describe the same fill with
    different numbers. Only a value finer than that scale is shortened, so a
    plan, a skip or an observation-mode line keeps the exact text it always had;
    the ledger's internal precision is untouched either way.

    Args:
        value: A report's Decimal field, or None when it is unknown.

    Returns:
        The value quantized to the sink's six decimals, or the value itself when
        it is already that coarse, cannot be quantized, or None.
    """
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


def _instrument_key(venue: Venue, asset_id: str) -> str:
    """Return the comparison form of one venue-native instrument id.

    The two sources of an id disagree only in spelling: configured Hyperliquid
    coins are canonical ``#<encoding>`` after config resolution while a venue
    holding may arrive as ``+<encoding>`` or a bare encoding, and Polymarket ids
    are decimal strings on both sides. Normalizing both sides through this key
    lets the seed gate match a holding to the instrument it configures without
    depending on which form either side happened to use.

    Args:
        venue: Venue that owns the instrument id.
        asset_id: Instrument id as the config or the venue spelled it.

    Returns:
        The canonical ``#<encoding>`` form for Hyperliquid and the stripped
        decimal form for Polymarket.

    Raises:
        ExecutionError: If a Hyperliquid id is not a usable outcome encoding.
    """
    if venue == "hyperliquid":
        try:
            return normalize_coin(asset_id)
        except ValueError as exc:
            raise ExecutionError(f"unusable hyperliquid outcome id {asset_id!r}: {exc}") from None
    return asset_id.strip()


def _leg_status(result: OrderResult, size: Decimal) -> ExecutionLegStatus:
    """Map one venue order result onto its leg status.

    A venue ``filled`` answer without a filled size is not a fill the ledger may
    adopt: the quantity is unproven, so the leg is reported ``unknown`` and held
    conservatively at its request (``P2-15``). A ``filled`` whose own fill
    numbers come back short of the requested quantity is a ``partial`` fill: the
    equal-quantity contract of the pair is already broken by the venue, so the
    report must show it rather than round it away. Every other venue status is
    carried through unchanged.

    Args:
        result: The venue's per-order result.
        size: The pair's single requested quantity for this leg.

    Returns:
        The leg status to report.
    """
    if result.status == "error":
        return "error"
    if result.status == "filled":
        if result.filled_size is None:
            return "unknown"
        if result.filled_size < size:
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
    leg: PlannedLeg,
    result: OrderResult,
    submitted_ms: int,
    resolved_ms: int,
    direction: Direction = "buy",
) -> ExecutionLegReport:
    """Map one venue order result onto its leg report.

    Args:
        leg: The placed leg request: the requested quantity at the limit price.
        result: The venue's per-order result, carrying its own oid, cloid, fill
            numbers and rejection text.
        submitted_ms: Local epoch milliseconds the submission was made at.
        resolved_ms: Local epoch milliseconds the venue answered at.
        direction: The side that was submitted, so an exit leg describes itself.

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
        direction: The side that was submitted, so an exit leg describes itself.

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
    """Report a leg a client refused before anything reached the venue.

    The refusal came from the client's own conversion, so the order was never
    signed away and no fill is possible. The leg is reported ``error`` — the
    same status a venue rejection carries — with the client's message and no
    order id: there is no order to reconcile, cancel or hold, and the ledger
    must attribute no quantity to this asset.

    Args:
        leg: The leg request the client refused.
        exc: The rejection raised by the venue client.
        submitted_ms: Local epoch milliseconds the submission was prepared at.
        resolved_ms: Local epoch milliseconds the refusal surfaced at.
        direction: The side that was submitted, so an exit leg describes itself.

    Returns:
        The leg's report, marked ``error`` with the client's message and no ids.
    """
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
    """Estimate the USDC one settled leg moved relative to its venue.

    A confirmed buy costs what the venue charged,
    ``filled_size × avg_price``; when the venue's average price is missing the
    leg's full requested notional stands in. A confirmed sell credits the same
    amount back to the venue balance. An ``unknown`` buy — and a buy the venue
    may still resolve, ``resting`` or ``pending`` — is charged its full
    requested notional, conservative because the order may still have filled; a
    sell is never credited until the venue confirms it, matching the ledger,
    which only a confirmed sell reduces. A leg the venue rejected outright moved
    nothing.

    Args:
        leg: The settled leg's report.

    Returns:
        The leg's signed USDC flow: positive when money left the venue, negative
        when a confirmed sell credited it back.
    """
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
    """Report whether a leg's error text names insufficient funds as the cause.

    Args:
        leg: The settled leg's report.

    Returns:
        True when the leg's error carries one of the venue's
        insufficient-balance markers, case-insensitively.
    """
    if leg.error is None:
        return False
    text = leg.error.lower()
    return any(marker in text for marker in _INSUFFICIENT_BALANCE_MARKERS)


def _log_report(report: ExecutionReport, note: str = "") -> None:
    """Log one published report with its size, notionals, legs, ids and error.

    Args:
        report: The report being published: planned, skipped or attempted.
        note: Optional trailing note, e.g. the observation-mode caveat.
    """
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
    """Map an attempt's outcome onto the exposure report's status.

    Args:
        report_status: The settled attempt's pair-level status.

    Returns:
        ``unknown`` when the exposure may include an unestablished fill,
        otherwise ``partial`` because some leg is still unmatched.
    """
    return "unknown" if report_status == "unknown" else "partial"


def _log_exposure(report: ExposureReport) -> None:
    """Log one exposure report with its action, values, ids and exit legs.

    Args:
        report: The exposure report being published.
    """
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
    """Consumes ``ArbSignal`` events and publishes one ``ExecutionReport`` per signal.

    The service holds the resolved pairs for each pair's ``max_size`` and legs,
    the execution limits, and the fixed Polymarket metadata that gives a
    Polymarket leg its size grid. When it is armed it also holds a per-venue
    USDC balance ledger, seeded from its own clients at the start of
    :meth:`run`: every armed attempt's plan must fit inside each venue's
    available balance — the venue's balance minus the notional other in-flight
    attempts have reserved — or the whole attempt is skipped before any order
    is built. The ledger is re-adopted off the order path: after every settled
    attempt, when a leg's rejection carries insufficient-balance evidence, and
    on a periodic maintenance loop at ``balance_refresh_ms``. It is constructed
    without clients for observation mode, or with one
    :class:`~src.execution.client.ExecutionClient` per leg venue to place the
    planned orders; it closes the clients it owns when it shuts down. An armed
    run also reads the account's holdings at start — every instrument the venue
    can report, not only the configured ones — and refuses to trade unless the
    account is flat.

    Settled attempts also update the split exposure ledger and publish an
    ``ExposureReport`` when a pair is left unmatched. Confirmed quantity is the
    only tradable inventory; an unsettled buy is held as unproven and adds
    exposure without ever levelling a confirmed leg. A latched pair refuses
    every later signal until its confirmed residual is zero or dust, it holds no
    unproven quantity and no exit is non-terminal, and the global breaker refuses
    every pair once aggregate exposure crosses its threshold.
    A latched pair is repaired from the cached books through the
    ``risk.repair_costs`` ladder: by default the missing leg is completed when
    the blended cost stays below the current rung, otherwise the confirmed
    over-held leg is sold at the live bid. The first rung runs immediately after
    the attempt settles; a repair loop re-resolves and re-prices every latched
    pair on ``repair_interval_ms`` until the ladder is spent, and the terminal
    pass publishes one ``failed`` report naming the exhausted budget. A
    non-terminal completion or exit keeps the pair latched instead of certifying
    it flat.

    When ``execution.lifecycle_events`` is on, every transition above is also
    recorded as one ``LegLifecycleEvent`` or ``PairLifecycleEvent`` on the
    write-only audit stream (:class:`~src.strategies.arb_exec.lifecycle.LifecycleLog`).
    The stream is audit only: the in-memory ledger stays authoritative and no
    decision reads, folds or replays it.
    """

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
                is given, and seeds the armed ledger from these clients when
                :meth:`run` starts.
            polymarket_assets: Every configured Polymarket asset. An armed run
                reads the whole account through a client's ``all_positions``
                when it has one, but refuses only a holding on one of these
                assets; this list is also the instruments a client without that
                seam is asked about. Empty falls back to the assets named by
                ``pairs``.
            hyperliquid_coins: Every configured Hyperliquid outcome coin, used
                as the refusal scope and per-asset fallback exactly like
                ``polymarket_assets``.
            risk: Validated exposure-safety limits; ``None`` uses the default
                breaker threshold, which keeps a directly constructed service
                (tests, prototypes) conservative without changing the TOML.
        """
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
        """Seed the armed ledger, require a flat account, then pump events.

        An armed run reads every client's account-level balance and the venue's
        whole held inventory once before any signal is consumed, so the gate can
        never judge an unseeded venue and no attempt can trade over inventory.
        A failed read refuses the run with :class:`BalanceSeedError` or
        :class:`ExposureSeedError`; a nonzero holding in an instrument this run
        configures refuses it with :class:`ExposureNotFlatError`, while inventory
        on any other instrument is only logged. The signal queue
        is type-filtered to ``ArbSignal``, so no other bus traffic reaches the
        execution pump. Each signal is dispatched to its own task, so a pair
        waiting on a venue round trip never delays another pair's signal — and
        never pushes it past its own freshness gate. A second subscription keeps
        the latest ``Book`` per instrument for exit pricing; it is drained
        alongside the signal pump and cancelled with it. An armed run also starts
        the balance maintenance loop and the repair loop, both cancelled again
        when the pump stops.

        Raises:
            BalanceSeedError: If any armed venue's balance read fails.
            ExposureSeedError: If any armed venue's position read fails.
            ExposureNotFlatError: If a configured instrument's holding is not flat.
        """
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
        """Keep the latest book per ``(venue, asset)`` for exit pricing.

        The execution service is the second subscriber of ``Book`` on this bus,
        so it receives the same feed the detector prices signals from. Only the
        armed path keeps the books; observation mode drains the queue and stores
        nothing, which keeps its behaviour unchanged.
        """
        while True:
            book = await self._book_queue.get()
            if self._clients is None:
                continue
            self._books[(book.venue, book.asset_id)] = book

    async def _seed_ledger(self) -> None:
        """Seed the ledger from every armed client's own balance answer.

        One read per client, off the order path, before the pump consumes a
        signal. A read that fails for any reason refuses the whole run: an
        armed run that cannot see what a venue can cover must not send that
        venue an order. The ledger is published only after every venue
        answered, so a refused run leaves no partial ledger behind.

        Raises:
            BalanceSeedError: If any venue's balance read fails.
        """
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
        """Return the instruments this run configures on one venue.

        The returned set is both the scope the arm gate refuses a nonzero
        holding on and the list a client without
        :class:`~src.execution.client.AccountPositions` is asked about. The
        configured subscription lists come first; when a caller did not supply
        them, the union of the eligible pairs' own legs stands in, so the scope
        still covers every instrument the run could trade.

        Args:
            venue: The venue whose configured instruments are returned.

        Returns:
            Venue-native asset ids in first-appearance order, without duplicates.
        """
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
        """Read the account's held inventory and require this run's instruments flat.

        One read per armed venue, off the order path, before the pump consumes a
        signal. A client that implements :class:`AccountPositions` answers the
        venue's whole account: every nonzero balance is logged with its venue,
        asset and quantity so the operator can confirm the venue's position form
        and scaling, but only a holding in an instrument this run configures
        refuses the arm. The same key may serve other strategies or manual
        trading, so inventory on instruments this run cannot trade must not block
        it; a leftover in an instrument it *can* trade still does, because the
        repair path reads the account position for exactly that instrument and
        would otherwise treat another holder's shares as its own hedge. A client
        without that seam falls back to the configured instrument list. A read
        that fails for any reason refuses the whole run — an armed run that
        cannot see what it holds must not trade — and a nonzero configured
        quantity refuses it until the operator flattens at the venue. USDC is the
        trading balance, not a held outcome, and the position parsers already
        exclude it. Adopting an existing position is deferred, so v1 has no seed
        valuation.

        Raises:
            ExposureSeedError: If any venue's position read fails or a fallback
                read omits a requested asset.
            ExposureNotFlatError: If a configured instrument's holding is nonzero.
        """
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

        The pair's lifecycle episode is opened here, before the busy check, so a
        signal refused because its pair is already in flight is recorded on the
        episode that pair already owns.

        Args:
            signal: The fired arb signal to act on.
        """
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
        """Run one attempt and publish an ``unknown`` report if it crashes.

        A task exception must not leave the operator with no record: the
        fail-closed wrapper turns any unexpected failure into one ``unknown``
        execution report naming the exception, so the parquet row and Telegram
        alert exist even when the attempt's own bookkeeping did not complete.

        Args:
            signal: The fired arb signal to act on.
        """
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
        """Plan one fired signal and publish its single report for the attempt.

        On the armed path the planned order set is gated on venue funds and its
        required notional reserved before any order is built; when the attempt
        settles, the reservation is released, each venue the attempt spent from
        is charged what actually left, and the venues the attempt touched are
        re-adopted from the venue's own answer. The settled attempt is applied
        to the exposure ledger before the next ``await``, so a pair left
        unmatched is latched as soon as its report is visible; a breaker trip
        publishes its one ``halted`` exposure report after the detection. Once
        the attempt has settled, a latched pair's first repair pass — rung 1 of
        ``risk.repair_costs`` — completes or sells its residual from the cached
        books, and the repair loop carries any remaining rung while the pair stays
        latched.

        Args:
            signal: The fired arb signal to act on.
        """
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
        """Write the current run state to an atomically replaced status file.

        The snapshot is advisory: it is built from the in-memory ledger and the
        cached books, and ``script.info.status`` reads it without touching a
        venue. A write failure is logged and never affects trading.
        """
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
        """Value the run's unmatched exposure by instrument, confirmed plus unproven.

        Every pair's confirmed residual is summed into its ``(venue, asset)``
        instrument, and every unproven buy's cost is added to the same
        instrument because an unsettled buy is exposure the breaker must see.
        Sibling pairs that hold the same instrument are additive: two pairs
        holding 8 each are 16, not 8. An unproven hold whose pair or leg cannot
        be resolved is still counted in the total, so no exposure is silently
        dropped. A pair already flat within the dust tolerance contributes
        nothing: its valued residual is not tradable exposure, and its unproven
        cost — which would keep it non-flat — is counted exactly once by the
        unproven loop.

        Returns:
            The summed exposure per venue-native instrument, in USDC.
        """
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
        """Render the circuit breaker's refusal text.

        The text reports the aggregate and timestamp captured when the breaker
        tripped, plus the current aggregate. It never renders a comparison of
        the current value against the threshold: a repair that reduced exposure
        after the trip must not read as ``0 >= 20``.

        Args:
            total: Current aggregate exposure in USDC, summed by instrument.

        Returns:
            The reason carried by every halted or skipped attempt.
        """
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
        """Render the latch refusal text for one pair holding exposure.

        Args:
            pair: The latched pair.

        Returns:
            The reason naming the exposure, its venue and its asset.
        """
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
        """Return why an armed attempt must be skipped before any order.

        The breaker outranks the pair latch: it halts every pair. Both are read
        synchronously from the local ledger, so an attempt that has just left
        exposure cannot be followed by a sibling signal that still trades. A pair
        whose repair pass is running is refused too: the pass applies its legs to
        the ledger before it awaits the cash settle, so a pair that looks flat
        mid-pass must not accept a new attempt that would reserve against a stale
        balance.

        Args:
            pair_id: The pair the arriving signal names.

        Returns:
            The gate's reason, or None when the attempt may proceed.
        """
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
        """Replace every unresolved leg that has an order id with the venue's answer.

        Resolution is a precondition of the repair decision, not a one-shot
        afterthought: the same routine runs before the attempt is published and at
        the top of every repair pass. A leg is a candidate by set membership plus
        the order id — ``pending`` and ``resting`` today — never by a hard-coded
        list of status names, so a status added to the unresolved set later is
        resolved rather than stranded. ``unknown`` carries a cloid and no order id,
        so there is nothing to ask the venue.

        Args:
            report: The attempt whose unresolved legs are resolved.

        Returns:
            The same report with its resolved legs in place, or the report
            unchanged when no leg could be resolved.
        """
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
        """Ask the venue what became of one unresolved leg.

        A venue that answers ``absent`` — no record of the order id at all — is
        not a read failure but a candidate for clearance, and only a candidate:
        the absence rule in :meth:`_absent_leg` decides whether the hold may be
        released, because a ``delayed`` order can legitimately have no record
        yet. A venue that keeps answering ``LIVE`` for an order submitted
        immediate-or-cancel is an anomaly, and :meth:`_cancel_stuck_fak` cancels
        it once the grace has elapsed.

        Args:
            leg: A leg report from the attempt or the stored repair trigger.
            pair_id: The pair the leg belongs to, stamped on its lifecycle event.

        Returns:
            The leg with the venue's resolved status and fill numbers, the leg
            cleared to ``error`` when absence was proven, or the leg unchanged
            when it is not unresolved, carries no order id, its venue has no
            :class:`~src.execution.client.OrderResolvable` client, or the read
            failed. A leg the venue still reports as ``LIVE`` keeps that status,
            with any stuck-FAK cancel noted in its ``error``.
        """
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
        """Cancel an order the venue reports as still working despite its FAK.

        Every buy and sell this service submits is immediate-or-cancel, so a
        ``LIVE`` answer (resolved to ``resting``) describes an order that is
        resting when it should never rest, and it could match at any time —
        including after a restart has forgotten it. Once the leg is at least
        ``risk.unresolved_grace_ms`` old the run cancels it through the venue's
        own :meth:`ExecutionClient.cancel` seam, at most once per
        ``(venue, asset)`` per run: the set is claimed before the cancel is sent,
        so a failed cancel is not retried either.

        The unproven hold is deliberately untouched. A cancel that arrives
        after the match changes nothing, so only a terminal status read or an
        absence clear may release the hold; this routine just closes the window
        in which a phantom can fill. ``risk.cancel_stuck_fak = false`` disables
        the whole recovery for an operator who would rather hold and escalate.
        The one-cancel latch is claimed when the cancel is accepted for
        transmission: a client that refuses the request locally releases the
        claim, so a malformed order id does not consume the pair's one cancel.

        Args:
            leg: The unresolved leg whose venue still reports it as working.
            pair_id: The pair the leg belongs to, stamped on its lifecycle events.

        Returns:
            One line of evidence for the leg's ``error`` text — the cancel
            result and the position read that followed it — or None when the
            switch is off, the grace has not elapsed, or the instrument was
            already cancelled this run.
        """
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
        """Collect the unresolved legs this run cancelled, for a latched report.

        A cancel is a state-changing venue call, so it is reported like one: any
        leg of the trigger whose instrument is in the cancel set and which is
        still unresolved rides along in the terminal ``failed`` report's legs.
        Its status stays unresolved — the hold is untouched — and its ``error``
        names the cancel and the position read that followed it, so the recovery
        reaches Telegram and the dataset instead of living only in the log.

        Args:
            trigger: The resolved trigger of the pass being reported.

        Returns:
            The cancelled, still-unresolved legs, in trigger order.
        """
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
        """Clear an unproven hold only when absence is old enough and corroborated.

        A venue's own "no record of this order" is a negative claim, and the run
        cannot afford to act on one unverified read: Polymarket's ``delayed``
        matching is asynchronous, so the first ``null`` may describe an order
        that is about to match. Absence therefore clears a hold only when both
        witnesses agree:

        - the leg is at least ``risk.unresolved_grace_ms`` old, so a still-matching
          ``delayed`` order has had its chance to appear, and
        - the venue's own position read **succeeded** and reports zero for the
          exact instrument.

        A failed position read proves nothing and leaves the leg unresolved,
        exactly as a failed status read does. A nonzero read is evidence the
        other way — the order did fill or is filling — so the quantity is
        logged with its size and the leg stays unresolved, leaving the pair
        latched for the operator. Neither branch ever builds an order: clearing
        only removes the unproven hold, and the resolved ``error`` leg is what
        lets the regular flat-pass rules unlatch the pair.

        Args:
            leg: The unresolved leg whose venue answered ``absent``.
            client: The armed client for that venue, used for the position read.
            result: The venue's absent answer, whose error text names the fact.
            pair_id: The pair the leg belongs to, stamped on its lifecycle events.

        Returns:
            The leg as a resolved ``error`` naming both evidence facts, or the
            leg unchanged when the grace has not elapsed, the read failed, or
            the venue still reports a holding.
        """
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
        """Poll one order's status a bounded number of times.

        The first terminal answer wins. A deadline is not a failure: the last
        answer — typically ``resting`` — is returned so the caller can hold it and
        resolve again on the next repair pass. An ``absent`` answer is terminal
        too, and returned on the read that produced it: whether it may clear a
        hold is the absence rule's decision, not this poll's. A transport failure
        is fail-closed: the leg keeps its original unresolved status and the pair
        latches exactly as it did before resolution existed.

        One ``leg.resolve.read`` is emitted per call — never one per internal
        retry — carrying the answer the caller uses, or the transport failure it
        does not.

        Args:
            client: The order-resolving client for the leg's venue.
            pair_id: The pair the leg belongs to, stamped on its lifecycle event.
            leg: The unresolved leg whose order id is read.

        Returns:
            The last order result, or None when a read failed.
        """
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
        """Log the unproven hold each leg left in the split ledger.

        The hold itself is accumulated by :func:`apply_legs_split` in the same
        synchronous step that applies the legs; this helper only makes the
        recorded quantity visible, so an operator can trace an unproven latch
        back to the leg that created it.

        Args:
            pair_id: The pair that owns the legs.
            legs: The legs just applied to the split ledger.
        """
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
        """Move a terminal leg's unproven hold into the confirmed ledger.

        Only a terminal venue answer consumes a hold: a leg that is still
        ``pending``, ``resting`` or ``unknown`` consumes nothing, so a second
        unresolved answer cannot double count. The hold is popped and the
        terminal leg is applied to ``held`` and ``cost_basis`` in the same
        synchronous step, before any ``await``. Nothing is subtracted from
        ``held``: the unproven quantity was never part of it.

        Args:
            pair_id: The pair that owns the legs.
            legs: The legs whose terminal status is being applied.
        """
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
        """Forget every unproven entry for a pair that is flat and settled.

        Args:
            pair_id: The pair whose unproven holds are dropped.
        """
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
        """Report whether one pair holds any unsettled buy quantity.

        Args:
            pair_id: The pair being checked.

        Returns:
            True when the pair has a nonzero unproven quantity.
        """
        return any(
            quantity > 0 and owner == pair_id
            for (owner, _asset), (quantity, _cost) in self._unproven.items()
        )

    def _pair_exposure_value(self, pair: ResolvedPair) -> Decimal:
        """Value one pair's confirmed residual plus its unproven cost.

        Args:
            pair: The resolved pair being valued.

        Returns:
            The pair's confirmed unmatched exposure plus every unproven buy.
        """
        return pair_exposure(pair, self._held, self._cost_basis) + unproven_value(
            pair, self._unproven
        )

    def _apply_legs(self, pair_id: int, legs: Sequence[ExecutionLegReport]) -> None:
        """Apply one leg set through the confirmed/unproven split.

        This is the split application path for every newly applied leg set: a
        confirmed fill lands in ``held``, an unsettled buy lands in ``unproven``,
        and a confirmed sell reduces ``held`` without touching either unproven
        entry.

        Args:
            pair_id: The pair that owns the legs.
            legs: The settled, repair or exit leg reports to apply.
        """
        apply_legs_split(self._held, self._unproven, self._cost_basis, pair_id, legs)
        self._record_unproven(pair_id, legs)

    async def _resolve_exit_fence(self, pair_id: int) -> None:
        """Resolve a stored exit submission and settle it into its ledger.

        The fence is released only by a terminal venue answer. A confirmed fill
        is applied to the confirmed ledger and its cash flow to the balance
        ledger in the same step, because the pass that submitted the sell
        settled it as ``unknown`` and charged nothing then. A terminal non-fill
        releases the fence and allows the next completion or rung. A leg that is
        still unresolved keeps the fence and the pair latched.

        Args:
            pair_id: The pair whose exit fence is resolved.
        """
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
        """Render why each unproven instrument keeps a pair latched.

        Args:
            pair: The latched pair being reported.

        Returns:
            One reason per instrument with a nonzero unproven quantity.
        """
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
        """Apply one settled attempt to the split ledger and report exposure.

        The ledger is updated synchronously as soon as the attempt resolves, so
        the pair is latched before any later ``await`` can dispatch a sibling
        signal. A confirmed fill accumulates in ``held``; an unsettled buy
        accumulates in ``unproven``, where it adds exposure and can never level
        the other leg. A pair with any unproven quantity stays latched and is
        reported ``unknown`` even when the trigger status is ``error``.

        Args:
            report: The settled attempt.

        Returns:
            A ``detected`` exposure report when the pair is not flat, else None.
        """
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
        """Trip the global breaker once aggregate exposure crosses its threshold.

        The trip is a latch, never a timer: it clears only on a restart whose
        arm read proves every venue flat. One ``halted`` report is published on
        the crossing, so the halt reaches Telegram and parquet rather than only
        the log.

        Args:
            signal: The signal whose attempt created the exposure.
            detected: The exposure report the same attempt just produced.

        Returns:
            The one ``halted`` report on the crossing, else None.
        """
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
        """Return the cached book for one instrument when it is fresh enough.

        Exit pricing never falls back to a blind market order: a missing book, or
        one whose last arrival is older than ``risk.exit_book_max_age_ms``, means
        there is no price to sell against.

        Args:
            venue: The instrument's venue.
            asset_id: The venue-native instrument.

        Returns:
            The fresh book, or None when it is missing or stale.
        """
        book = self._books.get((venue, asset_id))
        if book is None:
            return None
        if _now_ms() - book.received_ts_ms > self._risk.exit_book_max_age_ms:
            return None
        return book

    def _exit_status(
        self, trigger: ExecutionReport, legs: Sequence[ExecutionLegReport]
    ) -> ExposureStatus:
        """Derive the exposure report's status from the attempt and its exits.

        Args:
            trigger: The settled attempt that created the live exposure.
            legs: The exit or completion submissions made for it, possibly empty.

        Returns:
            ``unknown`` when any outcome is unestablished, else ``partial``.
        """
        unestablished = trigger.status == "unknown" or any(
            leg.status in UNPROVEN_LEG_STATUSES for leg in trigger.legs
        )
        if unestablished or any(leg.status in UNPROVEN_LEG_STATUSES for leg in legs):
            return "unknown"
        return "partial"

    async def _repair(self, trigger: ExecutionReport, attempt: int) -> None:
        """Run one graded repair pass over a latched pair and report if it matters.

        The pass first resolves uncertainty, in this order: the stored exit fence,
        if any, against its venue; the trigger's unresolved legs with an order id;
        and every terminal trigger leg's unproven hold, which moves into the
        confirmed ledger at the venue's own numbers. A fence that resolves filled
        is applied as a confirmed sell and has its cash flow settled into the
        balance ledger, because the pass that submitted it settled it as
        ``unknown``. The resolved legs replace the trigger stored for the next
        pass, so a ``resting`` order is resolved again rather than reported
        forever.

        While the pair holds any unproven quantity, or its exit fence is still
        non-terminal, no completion and no exit is built: the pass publishes one
        ``detected``/``unknown`` report with its before/after values and reasons
        and keeps the latch, or on the terminal rung publishes ``failed``/
        ``unknown`` with the exhausted budget. It never publishes flat. A flat
        pair therefore has confirmed residuals only, no unproven quantity and no
        non-terminal submission.

        The default ``complete_else_unwind`` mode tries to level the pair first:
        the triggering attempt must have established an outcome for every leg —
        an unresolved or ``unknown`` leg vetoes the whole completion — and then
        every missing leg needs a fresh book and the blended per-contract cost
        must stay strictly below this attempt's rung of ``risk.repair_costs``.
        The completion buys pass the same balance gate as an entry and reserve
        their own notional, so a repair is never exempt from funding. When
        completion is impossible, unaffordable, rejected or short, the over-held
        side is sold instead. A completion leg the venue leaves ``pending``,
        ``resting`` or ``unknown`` is unproven, so the same pass cannot declare
        the pair flat and the next pass resolves nothing it cannot see.

        Only a leg whose holding is proven is sold: a confirmed fill, or a
        ``pending``/``resting`` leg whose venue's own position read reports at
        least the residual. An ``unknown`` leg is held as unproven but never
        traded, because the service cannot prove it owns the position. Each sell
        is one IOC limit at the live best bid, floored at the marginal lot's
        entry price — the larger of the pair average and the triggering fill's
        average — minus ``risk.max_exit_slippage``, and skipped when the venue's
        minimum notional cannot be met. An exit is fenced per pair, not per run: a sell
        whose venue answer is ``pending``, ``resting`` or ``unknown`` records a
        per-pair fence that refuses further completion and exit submissions until
        the venue answers, while a confirmed fill is applied and a confirmed
        non-fill releases the fence, so a zero-fill sell no longer burns the
        episode's only exit. Confirmed repairs are applied to the ledger
        synchronously, so the pair becomes tradable again only after the venue's
        fill makes it flat.

        A pass reports only when it changes what the operator can do: leaving the
        pair flat publishes its one ``ExposureReport``, and the terminal rung
        still latched publishes one ``failed`` report. Every other latched pass is
        a log line, except a pass blocked by an unproven quantity or a
        non-terminal exit fence, which publishes ``detected``/``unknown`` so the
        unresolved exposure stays visible. That
        terminal report also carries any leg this run cancelled as a stuck FAK
        (:meth:`_cancel_witnesses`), so the cancel is a reported transaction. Its
        error text distinguishes a residual the venue vouches for — ``operator
        action required: flatten <quantity> of <asset> on <venue>`` — from one
        nothing proves held, which names no owner and no venue action, and waits
        for the order-status answer instead. A pass that levels the pair by buying
        the missing side while the
        trigger had only just resolved an unresolved leg keeps
        ``flat``/``completed`` but carries ``error`` naming that basis, so the
        dataset and Telegram cannot read it as a fully verified hedge. A pair
        that goes flat drops its ladder state and its stored trigger, so a second
        incident on the same pair starts again at rung 1. A pair that exhausts
        the ladder keeps its trigger and moves to the watch set instead: its
        remaining rungs are spent, so it is resolved but never traded again until
        it is flat.

        A confirmed residual that no venue grid can trade is not chased. When the
        pair is not exactly flat but its residual is worth no more than
        ``risk.max_unmatched_dust_usdc``, no completion or unwind is built for
        it, one log line names what is being written off and it is published as
        ``completed``/``flat`` with the real ``exposure_after``, exactly like an
        exactly-flat pass. A dust write-off requires no unproven quantity and no
        non-terminal exit, so it can never forget a live hold. The dust itself is
        left at the venue.

        Each pass is recorded on the audit stream as ``repair.pass`` with its rung,
        ladder length and ceiling, and the pass's ending as ``repair.completed``,
        ``repair.unwound``, ``repair.exhausted`` or ``watching``.

        Args:
            trigger: The settled attempt that created the live exposure, or the
                resolved copy stored by the previous pass.
            attempt: This pass's 1-based rung in the ``risk.repair_costs`` ladder.
        """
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
        """Re-resolve a spent pair's legs without ever trading it again.

        Exhaustion stops trading, not resolving. The ladder has spent its budget,
        so the pair is never priced, completed or unwound again, but its order ids
        can still turn terminal at the venue: a ``delayed`` order may later rest
        and cancel, and an absent record may become provable once the grace
        elapses. Each ``risk.repair_interval_ms`` tick therefore re-runs
        resolution — and with it the absence rule — over the stored trigger and
        the stored exit fence, and applies any terminal answer to the split
        ledger the same way a repair pass does. A confirmed fence fill is also
        settled into the balance ledger. Nothing else happens: no completion
        candidates, no unwind, so a watched pair cannot trade.

        Leaving is the only report, and it requires the same invariant a repair
        pass does: confirmed residuals flat (or dust), no unproven quantity and no
        non-terminal exit fence. Such a pair publishes one ``completed`` report
        with no legs — the same shape a phantom that never filled produces on a
        normal flat pass — and a dust residual also gets its one write-off log
        line. A pair that still holds an unproven quantity or an unresolved exit
        keeps the latch :meth:`_blocked_reason` reads, so a market that moves back
        inside the edge is still refused until the venue answers. Leaving the
        watch set flat is recorded on the audit stream as ``pair.flat``.

        Args:
            trigger: The stored trigger of the exhausted pair, as last resolved.
        """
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
        """Return the first confirmed holding that keeps a pair latched.

        The unmatched residual is preferred over a merely held leg because it is
        the quantity the operator would have to flatten; when the pair holds
        confirmed quantity with no residual — an unproven sibling leg can keep it
        latched — the first nonzero confirmed leg is named instead.

        Args:
            pair: The pair still latched after the last rung.

        Returns:
            ``(venue, asset, quantity)`` for the first over-held confirmed leg,
            else the first leg with confirmed quantity, or None when the pair
            holds nothing confirmed.
        """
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
        """Render the terminal repair report's error, naming the spent budget.

        Both numbers come from the configured ladder rather than a literal, so
        the report cannot claim a budget the config no longer grants. The tail
        depends on the evidence: when a residual is venue-backed the operator has
        something to flatten, and the text names its venue, asset and quantity;
        when no leg's holding is proven — the 2026-11-14 phantom — the text names
        no owner and no venue action, and points at the missing order-status
        answer instead, so it never reads like a position the operator must
        close.

        Args:
            pair: The pair still latched after the last rung.
            attempt: The rung that just ran; the spent budget.
            reasons: Why the pass could not leave the pair flat.
            proven: Whether any residual leg's holding the venue vouched for.

        Returns:
            The error text carried by the one ``failed`` report.
        """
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
        """Return the coarsest size increment every leg of a pair accepts.

        The entry planner sizes a pair on this same step, so a repair request
        lands on the grids the entry would have used: the coarse leg is always a
        whole number of its steps and the fine leg absorbs the difference.

        Args:
            pair: The pair whose legs are read.

        Returns:
            The coarsest step across the pair's legs.

        Raises:
            GridError: If any leg's size grid cannot be derived from its
                configured metadata.
        """
        steps: list[Decimal] = []
        for leg in pair.legs:
            tick_size = None
            if leg.venue == "polymarket":
                market = self._metadata.get(leg.asset_id)
                tick_size = None if market is None else market.tick_size
            steps.append(size_step(leg.venue, tick_size))
        return coarsest_step(steps)

    def _pair_is_flat(self, pair: ResolvedPair) -> bool:
        """Report whether a pair is flat, exactly or within the dust tolerance.

        This is the tradability test: a pair holding a confirmed residual worth
        no more than ``risk.max_unmatched_dust_usdc`` no longer blocks its own
        next signal, because no venue grid can trade the remainder away. The
        tolerance never absorbs an unproven quantity, and a non-terminal exit
        submission is not flat either: either one keeps the pair latched.

        Args:
            pair: The pair whose flatness is being judged.

        Returns:
            True when the confirmed residual is zero, or valued at entry prices
            at or below the configured dust tolerance, and the pair holds no
            unproven quantity and no non-terminal exit submission.
        """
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
        """Return the confirmed residual a dust write-off accepts, if this pass is one.

        Only a pair that is *not* exactly flat but is flat within the tolerance
        is written off; an exactly flat pair needs no line and a larger residual
        stays latched for repair. An unproven quantity or a non-terminal exit
        fence vetoes the write-off entirely: a dust line must never forget a live
        hold while its phantom quantity stays behind. The value returned is the
        same valued residual the report publishes, so the log line and the
        dataset agree.

        Args:
            pair: The pair whose residual is being judged.
            exposure: The pair's confirmed residual valued at entry prices, in
                USDC.

        Returns:
            The value to write off, or None when the residual is exact zero,
            above the configured tolerance, or the pair is still unresolved.
        """
        if self._has_unproven(pair.id) or pair.id in self._exit_fence:
            return None
        if exposure <= 0 or exposure > self._risk.max_unmatched_dust_usdc:
            return None
        if pair_is_flat(pair, self._held, unproven=self._unproven) or not self._pair_is_flat(pair):
            return None
        return exposure

    def _log_dust_write_off(self, pair: ResolvedPair, value: Decimal) -> None:
        """Log the one residual a dust-flat pass writes off and leaves at the venue.

        The line names the pair, the venue and asset that carry the residual, the
        value written off and the tolerance that admitted it, so an operator can
        see exactly what was abandoned without reading the ledger.

        Args:
            pair: The pair declared flat within tolerance.
            value: The pair's valued residual in USDC, now written off.
        """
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
        """Return the buy requests that would level a pair, or why none are built.

        Completion is a buy, never a sell, and only for a pair whose every leg
        the trigger established and which holds no unproven quantity. If **any**
        leg of the triggering attempt is ``pending``, ``resting`` or ``unknown``,
        the pair's true quantity on that side is unknown, so buying the other
        side would level a guess: the whole attempt is vetoed, refused as a
        reason and no order is built. A non-terminal exit fence vetoes it too, so
        a completion can never be stacked on an ambiguous sell. The veto is
        re-evaluated from the resolved trigger on every pass, so it lifts by
        itself the moment resolution returns a terminal answer. Every missing leg
        then needs a fresh top ask; the blended per-contract cost of held
        quantity at entry and missing quantity at the live ask must stay strictly
        below this pass's ladder ceiling.

        Every buy is quantized onto the pair's coarsest size grid before the
        request is built — nearest step, halves down — because a venue fill
        quantity is not a size any other venue can accept. A quantity below one
        step builds no order at all and is reported as dust; the residual stays
        latched for the flatness test rather than being chased by a sub-step buy.

        Args:
            pair: The latched pair being completed.
            trigger_legs: The triggering attempt's leg reports by asset id.
            ceiling: This repair attempt's maximum blended completion cost.

        Returns:
            The IOC buy requests for the missing legs and the refusal reasons.
            A request and a reason can both come back in the dust case: the
            quantized legs are ordered while the sub-step remainder is recorded
            as a written-off explanation rather than chased by another order.
        """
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
        """Submit one IOC buy per missing leg through the balance gate.

        The completion set reserves its notional like any entry attempt and is
        released as soon as the venue answers. Every leg is placed once; the
        caller applies whatever the venues confirmed and falls back to unwinding
        the over-held side if the pair is still not flat.

        Args:
            pair: The latched pair being completed.
            requests: The IOC buy requests, one per missing leg.
            attempt: The repair rung submitting the completion, recorded on each
                leg's lifecycle event.

        Returns:
            The placed legs and a refusal reason when the gate or the armed
            clients refuse the completion, else an empty reason.
        """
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
        """Sell every over-held confirmed leg that a venue can prove it holds.

        No sell is built while the pair holds an unproven quantity or already has
        a non-terminal exit fence: an ambiguous buy or sell must be resolved
        before another state-changing call, so the pair stays latched instead. A
        lockout here is a refusal reason, not a spent rung.

        A transmitted sell whose answer is ``pending``, ``resting`` or
        ``unknown`` records that leg as the pair's exit fence. The fence is
        released only by a terminal venue answer on a later pass — a confirmed
        fill is applied, a confirmed non-fill simply allows the next rung — so a
        zero-fill sell no longer burns the episode's only exit. A local rejection
        before transmission builds no fence and no quantity.

        Every sell is floored onto the pair's coarsest size grid and clamped to
        the confirmed held quantity, so a fractional over-held leg can never
        oversell into a short the ledger cannot represent. A residual below one
        step builds no order and is reported as dust. The price floor is the
        marginal lot's basis: the larger of the pair's blended entry price and
        the triggering attempt's own fill price when it has one, so the sell is
        bounded by what the quantity actually being sold cost, not only by the
        pair average that a smaller prior lot can drag down.

        Args:
            pair: The latched pair being unwound.
            trigger_legs: The triggering attempt's leg reports by asset id.
            reasons: Refusal reasons collected for the exposure report.
            proven: Accumulates the asset id of every residual leg whose holding
                the venue vouched for, so the terminal report can tell a position
                to flatten from a hold nothing proves.
            attempt: The repair rung submitting any sell, recorded on the leg's
                lifecycle event.

        Returns:
            The sell legs that were submitted, in configured leg order.
        """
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
        """Return why one over-held leg must not be sold, or None when it may be.

        The checks are the structural mitigations around the run's riskiest
        submission: only a proven holding is sold and only a fresh book can price
        it. A holding is proven by the leg's own confirmed fill, or — for a leg
        the venue answered ``pending`` or ``resting`` — by that venue's own
        position read covering at least the residual being sold. That read is
        evidence, never accounting: a short or failed read proves nothing and
        leaves the pair latched. There is no run-wide "already exited" ban any
        more: exits are serialized per pair by the exit fence, so a confirmed
        non-fill can be retried on the next rung. A proven residual is recorded
        in ``proven`` on the way, whether or not the exit itself is later
        refused, because the terminal report must name a holding the operator can
        flatten.

        Args:
            pair: The latched pair that owns the leg.
            leg: The over-held leg.
            residual: The unmatched quantity to sell.
            source: The leg's report from the triggering attempt, if present.
            proven: Accumulates the asset id of every residual whose holding the
                venue vouched for.

        Returns:
            The refusal reason carried by the exposure report, or None.
        """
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
        """Report whether the venue itself proves this leg holds the residual.

        A confirmed fill is evidence enough. A leg the venue answered ``pending``
        or ``resting`` may be sold only when that venue's own open-position read
        reports at least the residual being sold for the exact instrument. The
        read is account-wide per ``(venue, asset)`` rather than per pair, so it
        can prove *a* holding — possibly a sibling pair's; requiring it to cover
        the residual is a floor, not attribution, and the account-level work
        tightens that later. It is one-directional: coverage proves a holding,
        while a short, zero or failed read only fails to prove one — the endpoint
        applies a dust floor and drops archived markets — so anything less than
        the residual leaves the pair latched. An ``unknown`` leg is never traded.
        This is a repair-path read only: it never rewrites the ledger, because
        local accounting stays authoritative for ordinary fills and the read
        happens after the attempt settled, on a pair already proven unmatched.

        Args:
            leg: The triggering attempt's leg report for the over-held leg.
            residual: The unmatched quantity the sell would submit.

        Returns:
            True when a confirmed fill or a venue holding at least ``residual``
            vouches for the position; False when nothing does.
        """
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
        """Publish one exposure report on the bus and log its summary.

        Quantized like every other published report: the exposure values and the
        legs' money and fill prices at the sink's scale, so Telegram and the
        parquet row agree and no long quotient reaches an operator.

        Args:
            report: The detected, repaired or halted exposure report.
        """
        report = structs.replace(
            report,
            exposure_before=_report_value(report.exposure_before),
            exposure_after=_report_value(report.exposure_after),
            legs=[self._report_leg(leg) for leg in report.legs],
        )
        self.publish(report)
        _log_exposure(report)

    def _report_leg(self, leg: ExecutionLegReport) -> ExecutionLegReport:
        """Quantize one leg report for publication without touching the ledger.

        Args:
            leg: The leg report about to be published.

        Returns:
            A copy of the leg with its money and average price at the sink's
            scale.
        """
        return structs.replace(
            leg,
            requested_size=_report_value(leg.requested_size),
            price=_report_value(leg.price),
            requested_notional=_report_value(leg.requested_notional),
            filled_size=_report_value(leg.filled_size),
            avg_price=self._report_avg_price(leg),
        )

    def _report_avg_price(self, leg: ExecutionLegReport) -> Decimal | None:
        """Publish one fill's average price at the sink's six-decimal scale.

        The average is a quotient of collateral and shares, so it is not bounded
        by the market's tick. Publishing it at the market's tick would make
        Telegram and parquet describe the same fill with different numbers;
        :func:`_report_value` puts both at the sink's scale instead. The
        ledger's internal precision is untouched.

        Args:
            leg: The leg whose average price is being rendered.

        Returns:
            The average price at the sink's scale, or None when it is unknown.
        """
        return _report_value(leg.avg_price)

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

    def _venue_requirements(self, plan: ExecutionPlan) -> dict[Venue, Decimal]:
        """Sum the plan's required notional per venue it touches.

        Legs sharing a venue sum into that venue's one requirement — a pair
        with both legs on Polymarket asks one account-level number of it — so
        the gate judges the order set the venue will actually see.

        Args:
            plan: The plan whose legs' notionals are summed.

        Returns:
            Required USDC per venue, in the plan's first-appearance order.
        """
        required: dict[Venue, Decimal] = {}
        for leg in plan.legs:
            required[leg.venue] = required.get(leg.venue, Decimal(0)) + leg.notional
        return required

    def _reserved(self, venue: Venue) -> Decimal:
        """Sum the notional every in-flight attempt reserved on one venue.

        Args:
            venue: The venue whose in-flight reservations are summed.

        Returns:
            The venue's total reserved notional across unsettled attempts.
        """
        return sum(
            (reservation.get(venue, Decimal(0)) for reservation in self._reservations.values()),
            Decimal(0),
        )

    async def _balance_gate(self, ledger: dict[Venue, _LedgerBalance], plan: ExecutionPlan) -> int:
        """Require every leg venue's available balance to cover its planned legs.

        The gate reads ledger state only, per attempt and never latched:
        ``available = balance − reserved_in_flight``. A short venue skips the
        whole attempt — including legs on funded venues, since placing only
        the funded legs is the one-sided exposure the gate exists to prevent —
        and the next signal re-evaluates from scratch. A passing check and its
        reservation booking are one critical section under the ledger lock,
        held with no ``await`` inside: on the single event loop the
        check-and-reserve cannot interleave with another attempt's, and the
        lock documents that invariant for any refactor that someday adds an
        ``await``. Reserving at accept, before any order is built, is what
        prices an in-flight attempt into the next signal's gate during a
        cross-pair burst.

        Args:
            ledger: The armed run's per-venue balance ledger.
            plan: The plan whose legs were already checked against the armed
                clients.

        Returns:
            The attempt's reservation key, released by the attempt at settle.

        Raises:
            PreflightError: If a leg venue has no known balance, or its
                available balance is below the sum its planned legs require.
        """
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
        """Release one settled attempt's reservation from the ledger.

        The release runs synchronously on the owning attempt's task, so the
        single event loop cannot interleave it with another attempt's
        check-and-reserve and the exact reservation is dropped without a lock.

        Args:
            seq: The attempt's reservation key from :meth:`_balance_gate`.
        """
        self._reservations.pop(seq, None)

    async def _refresh_venue(
        self, ledger: dict[Venue, _LedgerBalance], venue: Venue, context: str
    ) -> None:
        """Re-read one venue's balance and adopt the venue's own answer.

        A refresh failure — a transport problem or a malformed body — keeps the
        last known value and logs a warning: the ledger is never moved against
        a venue it could not hear from, and a failed refresh must never fail the
        attempt that triggered it. The venue's ledger version is captured before
        the read is issued. When a local cash adjustment lands while the read is
        in flight, the answer may be a pre-adjustment snapshot, so it is
        discarded at INFO and the adjusted estimate stands. The maintenance loop
        and the settle refresh share this rule, so neither can overwrite a newer
        adjustment.

        Args:
            ledger: The armed run's per-venue balance ledger.
            venue: The venue to re-read.
            context: Short reason the refresh fired, for the log line.
        """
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
        """Settle one finished attempt against the ledger, then re-adopt the venues.

        The attempt's own reservation is dropped first so no other attempt is
        priced for money this attempt no longer holds, then the venue balances
        are adjusted by the signed cash flow of the legs that actually moved
        money and finally every touched venue is refreshed from the venue's own
        answer. The refresh is off the order path and its failure leaves the
        adjusted estimate standing.

        Args:
            ledger: The armed run's per-venue balance ledger.
            report: The attempt's report, or None when the attempt died before
                one was built; the reservation is released either way.
            reservation: The attempt's reservation key from :meth:`_balance_gate`.
        """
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
        """Apply one set of settled legs' signed cash flow, then refresh its venues.

        A confirmed buy is charged what the venue charged and a confirmed sell
        credits the same amount back before the refresh; without that credit an
        unwind would leave the ledger understating the balance until the next
        TTL sweep. An ``unknown`` buy is charged its full request, and only a
        confirmed sell is credited, matching the exposure ledger's conservative
        treatment. Every venue the legs name is an armed client the seed already
        read, so the ledger always holds its balance. Each adjusted venue's
        ledger version is bumped, which makes any balance read issued before
        that adjustment discard itself when it returns.

        Args:
            ledger: The armed run's per-venue balance ledger.
            pair_id: The pair that placed the legs, for the log line.
            legs: The settled legs from an attempt or an exit.
        """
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
        """Start the persistent repair loop for an armed run.

        Returns:
            The repair task, or None in observation mode, where there is no
            ledger to latch, no client to resolve or trade with, and no order to
            repair.
        """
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
        """Re-evaluate every latched pair once per repair interval, forever.

        The loop sleeps first, because the attempt that created the exposure runs
        its own pass — rung 1 — before it finishes. Each tick walks the pairs with
        a stored trigger and runs the next rung: a pair whose attempt is still in
        flight is skipped, and so is one whose previous pass has not finished, so
        no pair is repaired twice at once. Every pass is awaited before the tick
        moves on. A pair in the watch set has already spent its ladder, so it
        takes the resolve-only sweep instead: same tick, same resolution, but no
        rung, no completion and no unwind. A pair that goes flat removes itself
        from both the latch and the watch set inside its pass.
        """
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
        """Start the ledger's TTL maintenance loop for an armed, seeded run.

        Returns:
            The maintenance task, or None in observation mode, where there is
            no ledger and no client to refresh.
        """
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
        """Cancel one maintenance loop and wait for it to finish.

        Args:
            task: A task started by :meth:`_start_maintenance` or
                :meth:`_start_repair_loop`.
        """
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _maintenance_loop(
        self, ledger: dict[Venue, _LedgerBalance], interval_s: float
    ) -> None:
        """Re-adopt every armed venue's balance on the configured TTL, forever.

        The loop sleeps first, because the ledger was just seeded at arm time,
        then sweeps the ledger's venues once per interval. A top-up an operator
        makes between attempts therefore becomes visible within one interval
        even when no attempt settles in the meantime. Per-venue failures keep
        the last known value and are logged by :meth:`_refresh_venue`.

        Args:
            ledger: The armed run's per-venue balance ledger.
            interval_s: Seconds between refresh sweeps.
        """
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
            pair_id: The pair the leg belongs to, stamped on its lifecycle event.

        Returns:
            The leg's report from the venue's own result, an ``unknown`` report
            when the submission's outcome could not be established, or an
            ``error`` report when the client refused the request before sending
            it.
        """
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
        """Submit one IOC limit order exactly once and capture the venue's answer.

        A client rejection raised while the request is being signed is mapped to
        an ``error`` leg: the request never reached the venue, so no quantity can
        exist and the caller must not claim a latch for it. Every other failure
        is still ``unknown``, because the order may have left the process. The
        breaker is re-read synchronously here, immediately before submission: a
        buy that would add exposure after a sibling tripped it is refused as a
        local rejection, while a sell is allowed because it reduces risk.

        Every return is also recorded on the lifecycle audit stream as one
        ``submitted`` (buy) or ``exit.submitted`` (sell) leg event whose
        ``evidence`` says whether the venue accepted the order, refused it before
        transmission, or left the outcome unknown.

        Args:
            leg: The sized request: quantity, limit price and notional.
            client: The armed client for the leg's venue.
            pair_id: The pair the leg belongs to, stamped on its lifecycle event.
            direction: Buy for an entry, sell for an unwind.
            reduce_only: Whether the venue must refuse to open new exposure with
                this order; set on Hyperliquid sells.
            rung: Repair rung that submitted the leg, or None for an entry.

        Returns:
            The leg's report and whether the request was accepted for
            transmission — false only for a local rejection, which is the one
            outcome that proves nothing left the process.
        """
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
        """Record one submission attempt and the venue answer it drew.

        The event is built from the same leg report the attempt publishes, so its
        status, ids, fills and error text match the report one-to-one; only
        ``venue_phase`` is extra, carried straight from the venue's own result
        and never read back by a decision.

        Args:
            pair_id: The pair the submitted leg belongs to.
            report: The leg report the submission produced.
            rung: Repair rung that submitted the leg, or None for an entry.
            evidence: Whether the venue accepted the order, refused it before
                transmission, or left the outcome unknown.
            venue_phase: The venue's own raw status text, unmapped.
        """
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
        """Measure how old a leg's submission is, for a resolve or absence event.

        Args:
            leg: The leg being reported.

        Returns:
            Milliseconds since submission, or None when the leg was never stamped.
        """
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
        """Record one leg state change that is not a fresh submission.

        Identity and request come from the leg report the resolution path already
        holds, so a resolve, absence or cancel event matches the report it came
        from; only the venue's answer at this transition is extra data.

        Args:
            pair_id: The pair the leg belongs to.
            leg: The leg the transition is about.
            phase: The leg transition being recorded.
            evidence: Neutral reason the transition happened.
            status: Resulting leg status, when the transition settles one.
            filled_size: Venue-reported fill size, when the answer carried it.
            avg_price: Venue-reported average, when the answer carried it.
            venue_phase: The venue's own raw status text, unmapped.
            age_ms: Submission age at the transition.
            detail: Free prose for forensics.
            error: Venue rejection or transport failure text.
        """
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
        """Record that a leg's venue offers no way to read its order back.

        Emitted once per leg per episode: every later repair pass over the same
        episode would otherwise repeat the same fact, since the leg can never
        resolve on such a venue.

        Args:
            pair_id: The pair the leg belongs to.
            leg: The unresolved leg whose venue cannot resolve orders.
        """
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

        The report is quantized to the sink's scale on the way out, so the
        published event, its log line and the parquet row carry the same figures;
        every fill's average price is quantized at the sink's scale too.

        Args:
            report: The planned, skipped or attempted report for one fired signal.
        """
        report = structs.replace(
            report,
            requested_size=_report_value(report.requested_size),
            cheapest_leg_notional=_report_value(report.cheapest_leg_notional),
            total_notional=_report_value(report.total_notional),
            legs=[self._report_leg(leg) for leg in report.legs],
        )
        self.publish(report)
        _log_report(report, _OBSERVATION_NOTE if report.status == "planned" else "")
