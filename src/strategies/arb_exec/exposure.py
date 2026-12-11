"""Pure exposure accounting for the arb execution service."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Final

from script.arb.config import ResolvedLeg, ResolvedPair
from src.common.models import Venue
from src.strategies.arb_exec.models import ExecutionLegReport, ExecutionReport

type PositionKey = tuple[int, str]
"""Ledger identity: one pair's quantity of one venue-native instrument."""

FILLED_LEG_STATUSES: Final[frozenset[str]] = frozenset({"filled", "partial"})
"""Leg statuses whose venue-reported filled size the confirmed ledger adopts.

A leg in one of these statuses contributes only when it carries a non-None
``filled_size``; a ``filled`` answer without a size is unproven, never a fill.
"""

UNPROVEN_LEG_STATUSES: Final[frozenset[str]] = frozenset({"resting", "pending", "unknown"})
"""Leg statuses whose quantity is held conservatively at the requested size.

An unproven buy adds exposure and is cleared only by a terminal venue answer; it
never reduces the confirmed ledger.
"""

ZERO: Final[Decimal] = Decimal(0)
"""Decimal zero used so ledger arithmetic never falls back to ``int``."""


def _buy_quantity_and_cost(leg: ExecutionLegReport) -> tuple[Decimal, Decimal] | None:
    """Return the quantity and cash a confirmed buy contributes to ``held``."""
    if leg.status not in FILLED_LEG_STATUSES:
        return None
    size = leg.filled_size
    if size is None or size <= 0:
        return None
    if leg.avg_price is not None:
        cost = size * leg.avg_price
    elif leg.price is not None:
        cost = size * leg.price
    else:
        cost = leg.requested_notional if leg.requested_notional is not None else ZERO
    return size, cost


def unproven_hold(leg: ExecutionLegReport) -> tuple[Decimal, Decimal] | None:
    """Return the quantity and cash an unsettled buy holds as unproven."""
    if leg.direction != "buy" or leg.status not in UNPROVEN_LEG_STATUSES:
        return None
    size = leg.requested_size
    if size is None or size <= 0:
        return None
    if leg.price is not None:
        cost = size * leg.price
    else:
        cost = leg.requested_notional if leg.requested_notional is not None else ZERO
    return size, cost


def _apply_buy(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    key: PositionKey,
    leg: ExecutionLegReport,
) -> None:
    """Accumulate one confirmed buy into the ledger."""
    contribution = _buy_quantity_and_cost(leg)
    if contribution is None:
        return
    size, cost = contribution
    held[key] = held.get(key, ZERO) + size
    cost_basis[key] = cost_basis.get(key, ZERO) + cost


def _apply_sell(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    key: PositionKey,
    leg: ExecutionLegReport,
) -> None:
    """Reduce the ledger by one confirmed sell at the pre-sell average price."""
    if leg.status not in FILLED_LEG_STATUSES:
        return
    size = leg.filled_size
    current = held.get(key, ZERO)
    if size is None or size <= 0 or current <= 0:
        return
    sold = min(current, size)
    basis = cost_basis.get(key, ZERO)
    entry = basis / current if current > 0 else ZERO
    remaining = current - sold
    if remaining <= 0:
        held.pop(key, None)
        cost_basis.pop(key, None)
        return
    held[key] = remaining
    cost_basis[key] = basis - sold * entry


def apply_legs(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    pair_id: int,
    legs: Iterable[ExecutionLegReport],
) -> None:
    """Apply confirmed legs to one pair's confirmed ledger."""
    for leg in legs:
        key = (pair_id, leg.asset_id)
        if leg.direction == "sell":
            _apply_sell(held, cost_basis, key, leg)
        else:
            _apply_buy(held, cost_basis, key, leg)


def apply_legs_split(
    held: dict[PositionKey, Decimal],
    unproven: dict[PositionKey, tuple[Decimal, Decimal]],
    cost_basis: dict[PositionKey, Decimal],
    pair_id: int,
    legs: Iterable[ExecutionLegReport],
) -> None:
    """Apply legs to the confirmed and unproven ledgers without mixing them."""
    for leg in legs:
        key = (pair_id, leg.asset_id)
        if leg.direction == "sell":
            _apply_sell(held, cost_basis, key, leg)
            continue
        hold = unproven_hold(leg)
        if hold is not None:
            quantity, cost = hold
            current_quantity, current_cost = unproven.get(key, (ZERO, ZERO))
            unproven[key] = (current_quantity + quantity, current_cost + cost)
            continue
        _apply_buy(held, cost_basis, key, leg)


def apply_report(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    report: ExecutionReport | None,
) -> None:
    """Apply every confirmed leg of one settled attempt to the ledger."""
    if report is None:
        return
    apply_legs(held, cost_basis, report.pair_id, report.legs)


def pair_quantities(pair: ResolvedPair, held: Mapping[PositionKey, Decimal]) -> list[Decimal]:
    """Return each of the pair's leg quantities in configured leg order."""
    return [held.get((pair.id, leg.asset_id), ZERO) for leg in pair.legs]


def pair_residuals(pair: ResolvedPair, held: Mapping[PositionKey, Decimal]) -> list[Decimal]:
    """Return each leg's unmatched quantity above the pair's smallest leg."""
    quantities = pair_quantities(pair, held)
    floor = min(quantities) if quantities else ZERO
    return [max(ZERO, quantity - floor) for quantity in quantities]


def pair_is_flat(
    pair: ResolvedPair,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal] | None = None,
    tolerance: Decimal = ZERO,
    *,
    unproven: Mapping[PositionKey, tuple[Decimal, Decimal]] | None = None,
) -> bool:
    """Report whether the pair's confirmed residual is flat, or only dust."""
    if unproven is not None:
        for leg in pair.legs:
            entry = unproven.get((pair.id, leg.asset_id))
            if entry is not None and entry[0] > 0:
                return False
    residuals = pair_residuals(pair, held)
    if all(residual == 0 for residual in residuals):
        return True
    if tolerance <= 0:
        return False
    total = ZERO
    for leg, residual in zip(pair.legs, residuals, strict=True):
        if residual == 0:
            continue
        key = (pair.id, leg.asset_id)
        quantity = held.get(key, ZERO)
        basis = ZERO if cost_basis is None else cost_basis.get(key, ZERO)
        if quantity <= 0 or basis <= 0:
            return False
        total += residual * (basis / quantity)
        if total > tolerance:
            return False
    return True


def missing_quantities(
    pair: ResolvedPair, held: Mapping[PositionKey, Decimal]
) -> list[tuple[ResolvedLeg, Decimal]]:
    """Return each under-held leg and the quantity that would level the pair."""
    quantities = pair_quantities(pair, held)
    if not quantities:
        return []
    largest = max(quantities)
    return [
        (leg, largest - quantity)
        for leg, quantity in zip(pair.legs, quantities, strict=True)
        if largest - quantity > 0
    ]


def completion_cost(
    pair: ResolvedPair,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    asks: Mapping[str, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> Decimal | None:
    """Return the per-contract cost of levelling the pair at the live asks."""
    quantities = pair_quantities(pair, held)
    largest = max(quantities) if quantities else ZERO
    if largest <= 0:
        return None
    total = ZERO
    for leg, quantity in zip(pair.legs, quantities, strict=True):
        if quantity > 0:
            fallback = None if fallback_prices is None else fallback_prices.get(leg.asset_id)
            total += quantity * entry_price(pair.id, leg.asset_id, held, cost_basis, fallback)
        missing = largest - quantity
        if missing > 0:
            ask = asks.get(leg.asset_id)
            if ask is None:
                return None
            total += missing * ask
    return total / largest


def entry_price(
    pair_id: int,
    asset_id: str,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback: Decimal | None,
) -> Decimal:
    """Return one leg's average entry price from the ledger."""
    key = (pair_id, asset_id)
    quantity = held.get(key, ZERO)
    if quantity > 0:
        return cost_basis.get(key, ZERO) / quantity
    return ZERO if fallback is None else fallback


def leg_exposures(
    pair: ResolvedPair,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> dict[tuple[Venue, str], Decimal]:
    """Value each over-held leg of one pair at its entry price."""
    residuals = pair_residuals(pair, held)
    values: dict[tuple[Venue, str], Decimal] = {}
    for leg, residual in zip(pair.legs, residuals, strict=True):
        if residual == 0:
            continue
        fallback = None if fallback_prices is None else fallback_prices.get(leg.asset_id)
        price = entry_price(pair.id, leg.asset_id, held, cost_basis, fallback)
        values[(leg.venue, leg.asset_id)] = residual * price
    return values


def pair_exposure(
    pair: ResolvedPair,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Value one pair's unmatched exposure in USDC."""
    return sum(
        leg_exposures(pair, held, cost_basis, fallback_prices).values(),
        ZERO,
    )


def unproven_value(
    pair: ResolvedPair, unproven: Mapping[PositionKey, tuple[Decimal, Decimal]]
) -> Decimal:
    """Value one pair's unproven buys at their conservative cost."""
    total = ZERO
    for leg in pair.legs:
        entry = unproven.get((pair.id, leg.asset_id))
        if entry is not None:
            total += entry[1]
    return total


def aggregate_exposure(
    pairs: Iterable[ResolvedPair],
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Value the run's unmatched exposure by instrument, by summing."""
    per_key: dict[tuple[Venue, str], Decimal] = {}
    for pair in pairs:
        for key, value in leg_exposures(pair, held, cost_basis, fallback_prices).items():
            per_key[key] = per_key.get(key, ZERO) + value
    return sum(per_key.values(), ZERO)


def exposure_owner(
    pair: ResolvedPair,
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> tuple[Venue, str, Decimal] | None:
    """Return the first over-held leg that keeps a pair latched."""
    values = leg_exposures(pair, held, cost_basis, fallback_prices)
    for leg in pair.legs:
        key = (leg.venue, leg.asset_id)
        exposure = values.get(key)
        if exposure is not None and exposure > 0:
            return leg.venue, leg.asset_id, exposure
    return None
