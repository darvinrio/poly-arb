"""Equal-quantity sizing planner and the preflight gates that guard every order.

v1 buys one detected arb with the *same* contract quantity on every unit-weight
leg. The planner derives that single quantity from the notional target, rounds it
up onto the coarsest venue size grid the pair's legs accept, and returns the
per-leg order requests priced at the signal's top asks. It never requotes, never
walks a deeper level and never silently shrinks or grows the operator's intent.

Everything that could turn a fired signal into a wrong order is a gate, and a
gate failure raises :class:`PreflightError` instead of producing a plan: a leg
weight other than one, a target below the operator-confirmed $1 minimum, a
signal or leg stamp older than ``max_signal_age_ms``, a leg without a usable top
ask, a derived quantity above the pair's ``max_size``, or a top-of-book size that
cannot absorb the whole derived quantity at the quoted ask. The caller publishes
the failure as a ``skipped`` report, so every gate rejection stays observable and
no order is built for it.

The per-venue $1 minimum is satisfied structurally rather than by a second check:
every leg's ask is at least the cheapest leg's ask, so every leg's notional is at
least the target, and rounding the quantity up only grows it. The Hyperliquid
client still enforces its own minimum locally and reports a rejection. Rounding
up is not a free choice: it can overspend the target by a whole step and can push
the quantity past ``max_size``. That trade-off is recorded, with measured
examples, as a known execution risk in spec/012-arb-execution-demo.md.
"""

from collections.abc import Mapping, Sequence
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Final

from msgspec import Struct

from script.arb.config import ResolvedPair
from script.arb_exec.config import (
    MIN_LEG_NOTIONAL_TARGET,
    ResolvedExecution,
    ResolvedPolymarketMarket,
)
from src.common.models import Venue
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.venues.polymarket.execution import ExecutionError
from src.venues.polymarket.signing import resolve_rounding_config

HL_SIZE_DECIMALS: Final = 0
"""Hyperliquid HIP-4 outcome sizes are integral, so the size grid step is one."""

UNIT_WEIGHT: Final[Decimal] = Decimal("1")
"""The only leg weight v1 executes: one equal quantity on every leg."""


class PreflightError(Exception):
    """Raised when a fired signal must not be ordered; the report is a skip."""


class PlannedLeg(Struct, frozen=True):
    """One leg's order request, sized from the pair's single derived quantity.

    ``price`` is the signal's top ask and ``notional`` is ``size × price``, so
    the sum over the legs is the pair's total outlay at the detected prices.
    """

    venue: Venue
    asset_id: str
    price: Decimal
    size: Decimal
    notional: Decimal


class ExecutionPlan(Struct, frozen=True):
    """One pair's equal-quantity order set, before any venue request is built.

    ``size`` is the single quantity used on every leg,
    ``cheapest_leg_notional`` that quantity at the cheapest leg's ask (the value
    the notional target aims at) and ``total_notional`` the sum over all legs.
    This is an internal value, not a bus event: the report published for the
    attempt carries the same numbers.
    """

    pair_id: int
    size: Decimal
    cheapest_leg_notional: Decimal
    total_notional: Decimal
    legs: list[PlannedLeg]


def _leg_key(venue: Venue, asset_id: str) -> tuple[Venue, str]:
    """Return the venue-native leg identity used to match a pair against a signal.

    Args:
        venue: Leg's venue.
        asset_id: Leg's venue-native instrument id.

    Returns:
        The ``(venue, asset_id)`` key.
    """
    return (venue, asset_id)


def _size_step(
    venue: Venue, asset_id: str, markets: Mapping[str, ResolvedPolymarketMarket]
) -> Decimal:
    """Return the smallest size increment one venue accepts for one instrument.

    Hyperliquid HIP-4 sizes are integral, so its step is one contract. A
    Polymarket market's step is the size grid its configured tick size implies,
    which the signing module rounds share sizes onto.

    Args:
        venue: Leg's venue.
        asset_id: Leg's venue-native instrument id.
        markets: Fixed Polymarket metadata per configured asset id.

    Returns:
        The size grid step as a positive Decimal.

    Raises:
        PreflightError: If a Polymarket leg has no fixed metadata, or its tick
            size is unsupported and its size grid cannot be derived.
    """
    if venue == "hyperliquid":
        return Decimal(1).scaleb(-HL_SIZE_DECIMALS)
    market = markets.get(asset_id)
    if market is None:
        raise PreflightError(
            f"no fixed polymarket metadata for asset {asset_id}:"
            " the leg's size grid is unknown, refusing to size the order"
        )
    try:
        config = resolve_rounding_config(market.tick_size)
    except ExecutionError as exc:
        raise PreflightError(
            f"unsupported polymarket tick size {market.tick_size} for asset {asset_id}: {exc}"
        ) from exc
    return Decimal(1).scaleb(-config.size)


def _common_size_step(
    legs: Sequence[SignalLeg], markets: Mapping[str, ResolvedPolymarketMarket]
) -> Decimal:
    """Return the coarsest size increment valid on every leg's venue.

    Every venue step is a power of ten (``0.01`` for Polymarket shares, ``1`` for
    integral Hyperliquid outcomes), so a quantity lies on every leg's grid exactly
    when it is a multiple of the coarsest step. Taking the finest step instead
    would derive a Polymarket-valid fractional size that Hyperliquid rejects.

    Args:
        legs: Signal legs whose venue grids must all accept the derived quantity.
        markets: Fixed Polymarket metadata per configured asset id.

    Returns:
        The common size grid step as a positive Decimal.

    Raises:
        PreflightError: If any leg's size grid cannot be derived.
    """
    return max(_size_step(leg.venue, leg.asset_id, markets) for leg in legs)


def _ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a derived quantity up onto a venue's size grid.

    The coarsest step fixes *which* grid the quantity must land on; rounding up
    fixes which side of it. Only rounding up keeps the planned cheapest-leg
    notional at or above the operator's target and therefore at or above the
    per-venue $1 minimum. Flooring a fractional remainder instead plans an order
    the venue rejects locally before it is sent, and a raw quantity below one
    step floors to zero, which passes every gate and orders nothing.

    The quantization happens once, here, so every leg is sized from the same
    already-grid-valid value and the equal-quantity contract does not depend on
    how any venue treats an off-grid size.

    The cost of rounding up is deliberate and bounded by one step: the plan may
    overspend the target by up to a step of notional, and may push the quantity
    above the pair's ``max_size``, which is reported as a skip rather than
    shrunk. The measured worst case is a near-2x overspend; see
    spec/012-arb-execution-demo.md.

    Args:
        value: Raw quantity derived from the notional target.
        step: Smallest increment every leg's venue accepts.

    Returns:
        ``value`` rounded away from zero onto the ``step`` grid.

    Raises:
        PreflightError: If the quantity is not a positive finite decimal, or is
            too large to represent on the grid.
    """
    if not value.is_finite() or value <= 0:
        raise PreflightError(f"derived order quantity is not a positive finite number: {value}")
    try:
        return value.quantize(step, rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise PreflightError(
            f"cannot round the derived order quantity {value} onto the {step} size grid"
        ) from exc


def _check_legs_match(signal: ArbSignal, pair: ResolvedPair) -> None:
    """Require the signal to price exactly the pair's configured legs.

    Args:
        signal: The fired arb signal.
        pair: The pair's resolved config.

    Raises:
        PreflightError: If any configured leg is missing from the signal or the
            signal carries a leg the pair does not configure.
    """
    signalled = {_leg_key(leg.venue, leg.asset_id) for leg in signal.legs}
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


def _check_unit_weights(signal: ArbSignal) -> None:
    """Require every signal leg to carry weight one.

    v1 buys one equal quantity per leg, so a weighted leg has no faithful
    equal-quantity order. The detector's own weight model is untouched; only
    execution refuses to treat a weighted order as an equal-quantity one.

    Args:
        signal: The fired arb signal.

    Raises:
        PreflightError: If any leg's weight is not one.
    """
    for leg in signal.legs:
        if leg.weight != UNIT_WEIGHT:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} has weight {leg.weight}:"
                " arb_exec executes unit weights only"
            )


def _check_target(execution: ResolvedExecution) -> None:
    """Require the notional target to sit at or above the confirmed minimum.

    Args:
        execution: Validated execution settings.

    Raises:
        PreflightError: If the target is below the operator-confirmed minimum.
    """
    target = execution.leg_notional_target
    if target < MIN_LEG_NOTIONAL_TARGET:
        raise PreflightError(
            f"execution.leg_notional_target {target} is below the confirmed"
            f" {MIN_LEG_NOTIONAL_TARGET} USDC minimum"
        )


def _check_freshness(signal: ArbSignal, execution: ResolvedExecution, now_ms: int) -> None:
    """Require the signal and every leg to be recent enough to price an order.

    Age is measured per leg from its own book arrival stamp, and the pair from
    the detection stamp, against ``max_signal_age_ms``. This is a stale-signal
    gate on the input, not a deadline on the order: the venues' IOC/FAK
    semantics decide what happens to unfilled quantity.

    Args:
        signal: The fired arb signal.
        execution: Validated execution settings.
        now_ms: Local epoch milliseconds the plan is being made at.

    Raises:
        PreflightError: If the signal or any leg stamp is older than the limit.
    """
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
    """Require a leg's top ask to be a usable quote.

    Args:
        leg: The signal's snapshot of one leg's book top.

    Raises:
        PreflightError: If the ask is not a positive finite price.
    """
    if not leg.price.is_finite() or leg.price <= 0:
        raise PreflightError(f"leg {leg.venue} {leg.asset_id} has no usable top ask: {leg.price}")


def _check_max_size(pair: ResolvedPair, size: Decimal) -> None:
    """Refuse a derived quantity the operator's ``max_size`` does not allow.

    The target is the operator's instruction, so a quantity above the configured
    cap is reported rather than silently capped: a smaller order would no longer
    reach the notional the target asks for.

    Args:
        pair: The pair's resolved config.
        size: The derived per-leg quantity.

    Raises:
        PreflightError: If the quantity is above the pair's ``max_size``.
    """
    if size > pair.max_size:
        raise PreflightError(
            f"pair {pair.id} needs {size} per leg, above its max_size {pair.max_size}:"
            " raise max_size or lower the notional target, the order is not shrunk"
        )


def _check_top_size(signal: ArbSignal, size: Decimal) -> None:
    """Require every leg to offer the whole derived quantity at its top ask.

    v1 executes at the detected top of book only, so a leg that cannot absorb
    the full quantity at that price is skipped rather than partially filled or
    repriced.

    Args:
        signal: The fired arb signal.
        size: The derived per-leg quantity.

    Raises:
        PreflightError: If any leg's top-level size is below the quantity.
    """
    for leg in signal.legs:
        if leg.size < size:
            raise PreflightError(
                f"leg {leg.venue} {leg.asset_id} offers {leg.size} at {leg.price},"
                f" less than the required {size}"
            )


def plan_signal(
    signal: ArbSignal,
    pair: ResolvedPair,
    execution: ResolvedExecution,
    *,
    now_ms: int,
    markets: Mapping[str, ResolvedPolymarketMarket],
) -> ExecutionPlan:
    """Plan one equal-quantity order set for a fired signal, or refuse to.

    The quantity is ``leg_notional_target ÷ cheapest leg ask``, rounded up onto
    the coarsest grid the pair's legs accept, and used unchanged on every leg.
    Every gate runs before the quantity is applied, so a refused signal never
    produces a half-planned order set.

    Args:
        signal: The fired arb signal, priced at the top of book.
        pair: The signal's pair, resolved from the validated config.
        execution: Validated notional target and signal-age limit.
        now_ms: Local epoch milliseconds the plan is being made at, used for
            the freshness gate.
        markets: Fixed Polymarket metadata per configured asset id, used to
            derive Polymarket legs' size grid.

    Returns:
        The plan: one quantity, its per-leg requests, the cheapest leg's
        notional and the total outlay at the detected asks.

    Raises:
        PreflightError: If any preflight gate rejects the signal.
    """
    _check_legs_match(signal, pair)
    _check_unit_weights(signal)
    _check_target(execution)
    _check_freshness(signal, execution, now_ms)
    for leg in signal.legs:
        _check_top_ask(leg)
    step = _common_size_step(signal.legs, markets)
    cheapest = min(signal.legs, key=lambda leg: leg.price)
    size = _ceil_to_step(execution.leg_notional_target / cheapest.price, step)
    _check_max_size(pair, size)
    _check_top_size(signal, size)
    legs = [
        PlannedLeg(leg.venue, leg.asset_id, leg.price, size, size * leg.price)
        for leg in signal.legs
    ]
    return ExecutionPlan(
        pair_id=pair.id,
        size=size,
        cheapest_leg_notional=size * cheapest.price,
        total_notional=sum((leg.notional for leg in legs), Decimal(0)),
        legs=legs,
    )
