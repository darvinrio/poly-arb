"""Equal-quantity sizing planner and the preflight gates that guard every order."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Final

from msgspec import Struct

from script.arb.config import ResolvedPair
from script.arb_exec.config import (
    MIN_LEG_NOTIONAL_TARGET,
    ResolvedExecution,
    ResolvedPolymarketMarket,
)
from src.common.models import Venue
from src.execution.grid import GridError, ceil_to_step, coarsest_step, size_step
from src.strategies.arb.models import ArbSignal, SignalLeg

UNIT_WEIGHT: Final[Decimal] = Decimal("1")
"""The only leg weight v1 executes: one equal quantity on every leg."""


class PreflightError(Exception):
    """Raised when a fired signal must not be ordered; the report is a skip."""


class PlannedLeg(Struct, frozen=True):
    """One leg's order request, sized from the pair's single derived quantity."""

    venue: Venue
    asset_id: str
    price: Decimal
    size: Decimal
    notional: Decimal


class ExecutionPlan(Struct, frozen=True):
    """One pair's equal-quantity order set, before any venue request is built."""

    pair_id: int
    size: Decimal
    cheapest_leg_notional: Decimal
    total_notional: Decimal
    legs: list[PlannedLeg]


def _leg_key(venue: Venue, asset_id: str) -> tuple[Venue, str]:
    """Return the venue-native leg identity used to match a pair against a signal."""
    return (venue, asset_id)


def _size_step(
    venue: Venue, asset_id: str, markets: Mapping[str, ResolvedPolymarketMarket]
) -> Decimal:
    """Return the smallest size increment one venue accepts for one instrument."""
    if venue == "hyperliquid":
        return size_step("hyperliquid")
    market = markets.get(asset_id)
    if market is None:
        raise PreflightError(
            f"no fixed polymarket metadata for asset {asset_id}:"
            " the leg's size grid is unknown, refusing to size the order"
        )
    try:
        return size_step("polymarket", market.tick_size)
    except GridError as exc:
        raise PreflightError(
            f"unsupported polymarket tick size {market.tick_size} for asset {asset_id}: {exc}"
        ) from exc


def _common_size_step(
    legs: Sequence[SignalLeg], markets: Mapping[str, ResolvedPolymarketMarket]
) -> Decimal:
    """Return the coarsest size increment valid on every leg's venue."""
    return coarsest_step([_size_step(leg.venue, leg.asset_id, markets) for leg in legs])


def _ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a derived quantity up onto a venue's size grid."""
    try:
        return ceil_to_step(value, step)
    except GridError as exc:
        raise PreflightError(str(exc)) from exc


def _check_legs_match(signal: ArbSignal, pair: ResolvedPair) -> None:
    """Require the signal to price exactly the pair's configured legs, once each."""
    signalled: list[tuple[Venue, str]] = []
    for leg in signal.legs:
        key = _leg_key(leg.venue, leg.asset_id)
        if key in signalled:
            raise PreflightError(
                f"fired signal prices {leg.venue} {leg.asset_id} more than once:"
                f" pair {pair.id} configures one leg per instrument"
            )
        signalled.append(key)
    if len(signal.legs) != len(pair.legs):
        raise PreflightError(
            f"fired signal prices {len(signal.legs)} leg(s), pair {pair.id} configures"
            f" {len(pair.legs)}"
        )
    configured = {_leg_key(leg.venue, leg.asset_id) for leg in pair.legs}
    for leg in pair.legs:
        if _leg_key(leg.venue, leg.asset_id) not in signalled:
            raise PreflightError(
                f"pair {pair.id} leg {leg.venue} {leg.asset_id} is not priced by the fired signal"
            )
    for leg in signal.legs:
        if _leg_key(leg.venue, leg.asset_id) not in configured:
            raise PreflightError(
                f"fired signal prices {leg.venue} {leg.asset_id}, which pair {pair.id} does not"
                " configure as a leg"
            )


def _check_economics(signal: ArbSignal, pair: ResolvedPair, execution: ResolvedExecution) -> None:
    """Re-verify the signal's economics against the pair just before ordering."""
    cost = sum((leg.weight * leg.price for leg in signal.legs), Decimal(0))
    ceiling = pair.target - pair.edge - pair.fee_buffer
    if not cost.is_finite() or cost >= ceiling:
        raise PreflightError(
            f"pair {pair.id} signal cost {cost} is not below target {pair.target}"
            f" - edge {pair.edge} - fee_buffer {pair.fee_buffer} = {ceiling}"
        )
    if signal.target != pair.target:
        raise PreflightError(
            f"pair {pair.id} signal targets {signal.target}, config targets {pair.target}"
        )
    if signal.edge != pair.edge:
        raise PreflightError(
            f"pair {pair.id} signal edge {signal.edge} does not match config edge {pair.edge}"
        )
    if not signal.size.is_finite() or signal.size < pair.min_size:
        raise PreflightError(
            f"pair {pair.id} signal size {signal.size} is below its min_size {pair.min_size}"
        )


def _check_unit_weights(signal: ArbSignal) -> None:
    """Require every signal leg to carry weight one."""
    for leg in signal.legs:
        if leg.weight != UNIT_WEIGHT:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} has weight {leg.weight}:"
                " arb_exec executes unit weights only"
            )


def _check_target(execution: ResolvedExecution) -> None:
    """Require the notional target to sit at or above the confirmed minimum."""
    target = execution.leg_notional_target
    if target < MIN_LEG_NOTIONAL_TARGET:
        raise PreflightError(
            f"execution.leg_notional_target {target} is below the confirmed"
            f" {MIN_LEG_NOTIONAL_TARGET} USDC minimum"
        )


def _check_freshness(signal: ArbSignal, execution: ResolvedExecution, now_ms: int) -> None:
    """Require the signal and every leg to be recent enough to price an order."""
    limit = execution.max_signal_age_ms
    age_ms = now_ms - signal.detected_ts_ms
    if age_ms > limit:
        raise PreflightError(
            f"pair {signal.pair_id} signal is {age_ms}ms old, above the {limit}ms limit"
        )
    for leg in signal.legs:
        leg_age_ms = now_ms - leg.received_ts_ms
        if leg_age_ms > limit:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} book is {leg_age_ms}ms old,"
                f" above the {limit}ms limit"
            )


def _check_top_ask(leg: SignalLeg) -> None:
    """Require a leg's top ask to be a usable binary-complement price."""
    if not leg.price.is_finite() or leg.price <= 0 or leg.price > 1:
        raise PreflightError(
            f"leg {leg.venue} {leg.asset_id} has no usable top ask in (0, 1]: {leg.price}"
        )


def _check_max_size(pair: ResolvedPair, size: Decimal) -> None:
    """Refuse a derived quantity outside the operator's ``[min_size, max_size]``."""
    if size > pair.max_size:
        raise PreflightError(
            f"pair {pair.id} needs {size} per leg, above its max_size {pair.max_size}:"
            " raise max_size or lower the notional target, the order is not shrunk"
        )
    if size < pair.min_size:
        raise PreflightError(
            f"pair {pair.id} derives {size} per leg, below its min_size {pair.min_size}:"
            " raise the notional target or lower min_size, the order is not grown"
        )


def _check_top_size(signal: ArbSignal, size: Decimal) -> None:
    """Require every leg to offer the whole derived quantity at its top ask."""
    for leg in signal.legs:
        if not leg.size.is_finite() or leg.size < 0:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} has no usable top size: {leg.size}"
            )
        if leg.size < size:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} offers {leg.size} at {leg.price},"
                f" less than the required {size}"
            )


def _check_pair_notional(legs: Sequence[PlannedLeg], execution: ResolvedExecution) -> None:
    """Refuse a planned attempt whose total notional exceeds the per-pair cap."""
    total = sum((leg.notional for leg in legs), Decimal(0))
    if total <= execution.max_pair_notional:
        return
    expensive = max(legs, key=lambda leg: leg.notional)
    raise PreflightError(
        f"plan total notional {total} USDC is above execution.max_pair_notional"
        f" {execution.max_pair_notional}: expensive leg {expensive.venue}"
        f" {expensive.asset_id} contributes {expensive.notional};"
        " the attempt is skipped, not shrunk"
    )


def plan_signal(
    signal: ArbSignal,
    pair: ResolvedPair,
    execution: ResolvedExecution,
    *,
    now_ms: int,
    markets: Mapping[str, ResolvedPolymarketMarket],
) -> ExecutionPlan:
    """Plan one equal-quantity order set for a fired signal, or refuse to."""
    _check_legs_match(signal, pair)
    _check_unit_weights(signal)
    for leg in signal.legs:
        _check_top_ask(leg)
    _check_economics(signal, pair, execution)
    _check_target(execution)
    _check_freshness(signal, execution, now_ms)
    step = _common_size_step(signal.legs, markets)
    cheapest = min(signal.legs, key=lambda leg: leg.price)
    size = _ceil_to_step(execution.leg_notional_target / cheapest.price, step)
    _check_max_size(pair, size)
    _check_top_size(signal, size)
    legs = [
        PlannedLeg(leg.venue, leg.asset_id, leg.price, size, size * leg.price)
        for leg in signal.legs
    ]
    _check_pair_notional(legs, execution)
    return ExecutionPlan(
        pair_id=pair.id,
        size=size,
        cheapest_leg_notional=size * cheapest.price,
        total_notional=sum((leg.notional for leg in legs), Decimal(0)),
        legs=legs,
    )
