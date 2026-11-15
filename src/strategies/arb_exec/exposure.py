"""Pure exposure accounting for the arb execution service.

The execution ledger is split into two quantities per venue-native instrument.
``held`` is *confirmed* quantity only: a ``filled`` or ``partial`` leg carrying
the venue's own filled size. ``unproven`` is the conservative contribution of a
leg the venue has not settled — ``pending``, ``resting`` or ``unknown`` — at its
whole requested size and limit price. An unproven buy only ever adds exposure; it
never levels a confirmed leg, so a phantom can never cancel a real fill.

A pair is flat only when every confirmed leg's quantity is equal, no unproven
quantity exists for the pair, and no submission is non-terminal. The equality
test is on confirmed quantities: the unmatched quantity on one leg is that leg's
quantity above the smallest leg quantity of the same pair. That residual, valued
at the leg's average entry price, is the exposure the safety layer acts on. A
caller may also pass a tolerance, in which case a confirmed residual valued at
entry prices no larger than that tolerance counts as flat: two grids that never
meet would otherwise latch a pair on a quantity no venue can trade. The
tolerance never absorbs an unproven quantity.

The helpers are deliberately pure and synchronous: the service updates its
ledger immediately after an attempt resolves, before any further ``await``, so a
signal dispatched while a repair is running cannot slip past the latch.

A pair's own numbers are never copied onto a sibling pair that trades the same
instrument. Exposure is therefore aggregated by instrument, by summing: two
sibling pairs each holding 8 of the same naked token are 16 of that instrument's
risk, not 8, and the breaker must see the whole position.
"""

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
    """Return the quantity and cash a confirmed buy contributes to ``held``.

    Only a confirmed fill contributes: a ``filled`` or ``partial`` leg whose
    venue answer carries a filled size. The fill is valued at its average price,
    falling back to the limit price and then to the requested notional when the
    venue omitted both. A ``filled`` leg without a filled size contributes
    nothing here — the service downgrades it to ``unknown`` — so an unproven
    quantity can never be counted as confirmed.

    Args:
        leg: One leg report from a settled attempt.

    Returns:
        ``(quantity, cost)`` to add to the confirmed ledger, or None when the
        leg is not a confirmed buy.
    """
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
    """Return the quantity and cash an unsettled buy holds as unproven.

    A buy the venue answered ``pending``, ``resting`` or ``unknown`` may still
    have filled, so its whole request is held at the leg's limit price (or the
    requested notional when it has no price). The hold is recorded separately
    from the confirmed ledger: it adds exposure and is removed only by a terminal
    venue answer. Sells never create an unproven hold.

    Args:
        leg: One leg report from a settled attempt.

    Returns:
        ``(quantity, cost)`` the leg contributes to the unproven map, or None
        when the leg is not an unsettled buy.
    """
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
    """Accumulate one confirmed buy into the ledger.

    Buys add to the pair's position; they never overwrite it. A pair that
    completed an earlier attempt and then fills another leg must keep both.

    Args:
        held: Confirmed held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        key: The leg's ledger key.
        leg: The leg report being applied.
    """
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
    """Reduce the ledger by one confirmed sell at the pre-sell average price.

    Only a confirmed fill reduces a position. A sell the venue did not confirm —
    ``unknown``, ``resting`` or ``pending`` — leaves the held quantity untouched,
    and a sell is capped at what the pair actually holds so the ledger cannot go
    negative.

    Args:
        held: Confirmed held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        key: The leg's ledger key.
        leg: The leg report being applied.
    """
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
    """Apply confirmed legs to one pair's confirmed ledger.

    A confirmed buy adds its venue-reported fill and an error leg changes
    nothing. An unsettled buy contributes nothing here: callers that hold it
    conservatively use :func:`apply_legs_split`, which records it in the
    unproven map. A confirmed sell reduces the position at the pre-sell average,
    so an unwind leaves the pair flat without rewriting the remaining cost
    basis.

    Args:
        held: Confirmed held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        pair_id: The pair that owns every leg.
        legs: The confirmed or exit leg reports to apply.
    """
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
    """Apply legs to the confirmed and unproven ledgers without mixing them.

    A confirmed buy and a confirmed sell apply to ``held`` and ``cost_basis``.
    An unsettled buy — ``pending``, ``resting`` or ``unknown`` — accumulates its
    whole request in ``unproven`` instead, so it can add exposure but can never
    level a confirmed leg. A sell never touches the unproven map: only a
    terminal venue answer moves a hold from unproven into the confirmed ledger.

    Args:
        held: Confirmed held quantity per ledger key, updated in place.
        unproven: Unsettled buy ``(quantity, cost)`` per ledger key, updated in
            place.
        cost_basis: Cash paid per ledger key, updated in place.
        pair_id: The pair that owns every leg.
        legs: The settled or exit leg reports to apply.
    """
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
    """Apply every confirmed leg of one settled attempt to the ledger.

    Unsettled buys are not confirmed quantity and contribute nothing here; the
    service records them separately with :func:`apply_legs_split`. An error leg
    changes nothing. A confirmed sell reduces the position at the pre-sell
    average, so an unwind leaves the pair flat without rewriting the remaining
    cost basis.

    Args:
        held: Confirmed held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        report: The settled attempt, or None when no report was built.
    """
    if report is None:
        return
    apply_legs(held, cost_basis, report.pair_id, report.legs)


def pair_quantities(pair: ResolvedPair, held: Mapping[PositionKey, Decimal]) -> list[Decimal]:
    """Return each of the pair's leg quantities in configured leg order.

    Args:
        pair: The resolved pair whose legs are read.
        held: Confirmed held quantity per ledger key.

    Returns:
        One quantity per leg, zero when the pair holds none of it.
    """
    return [held.get((pair.id, leg.asset_id), ZERO) for leg in pair.legs]


def pair_residuals(pair: ResolvedPair, held: Mapping[PositionKey, Decimal]) -> list[Decimal]:
    """Return each leg's unmatched quantity above the pair's smallest leg.

    With two legs this is their absolute difference; with more legs every leg
    above the smallest is residual. A pair is flat exactly when every value is
    zero.

    Args:
        pair: The resolved pair whose legs are read.
        held: Confirmed held quantity per ledger key.

    Returns:
        One non-negative residual per leg, in configured leg order.
    """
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
    """Report whether the pair's confirmed residual is flat, or only dust.

    An exact test compares quantities, which two venues never make equal once
    one leg trades on a 0.01-share grid and the other on an integral one: a
    residual below either grid has no matching trade. A tolerance therefore
    judges the *valued* residual instead — USDC at the leg's entry price — since
    0.2 shares and 0.2 contracts are not comparable units. A leg that has a
    residual but no cost basis cannot be valued, so it stays unflattened rather
    than being written off blind.

    Flatness is over confirmed quantity only. Any nonzero unproven quantity for
    the pair keeps it latched regardless of the tolerance: an unsettled buy may
    still fill and must never be absorbed as dust.

    Args:
        pair: The resolved pair being checked.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key; only read when ``tolerance`` is
            positive.
        tolerance: Largest valued residual in USDC that still counts as flat.
            Zero — the default — keeps the exact quantity test.
        unproven: Unsettled buy ``(quantity, cost)`` per ledger key, if any.

    Returns:
        True when every confirmed residual is zero, or when ``tolerance`` is
        positive, the residual valued at entry prices is at or below it, and no
        unproven quantity exists for the pair.
    """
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
    """Return each under-held leg and the quantity that would level the pair.

    The most-held leg is the pair's matched size: every leg below it is missing
    the difference. With two legs this is exactly the residual of the over-held
    leg, so a completion buy and an unwind sell describe the same quantity.

    Args:
        pair: The resolved pair whose missing legs are derived.
        held: Confirmed held quantity per ledger key.

    Returns:
        One ``(leg, quantity)`` per leg below the pair's most-held leg, in
        configured leg order; empty when the pair is already level.
    """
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
    """Return the per-contract cost of levelling the pair at the live asks.

    A held quantity keeps the price the venue actually filled it at; the missing
    quantity is bought at the leg's live ask. The blended per-contract cost is
    what the service compares with ``pair.target - pair.edge`` before it decides
    whether completing the pair is still profitable.

    Args:
        pair: The resolved pair being levelled.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        asks: Live top ask per asset, in the pair's price scale.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        The per-contract completion cost, or None when a missing leg has no ask.
    """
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
    """Return one leg's average entry price from the ledger.

    Args:
        pair_id: The pair that owns the leg.
        asset_id: The leg's venue-native instrument.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback: Price to use when the ledger holds no quantity or basis, e.g.
            the report's own price for an unresolved leg without a fill price.

    Returns:
        ``cost_basis / held`` for a held leg, else the fallback (or zero).
    """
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
    """Value each over-held leg of one pair at its entry price.

    Args:
        pair: The resolved pair being valued.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        One ``(venue, asset)`` value per leg with a nonzero residual; flat legs
        are omitted.
    """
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
    """Value one pair's unmatched exposure in USDC.

    Args:
        pair: The resolved pair being valued.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        The sum of every residual leg's quantity times its entry price.
    """
    return sum(
        leg_exposures(pair, held, cost_basis, fallback_prices).values(),
        ZERO,
    )


def unproven_value(
    pair: ResolvedPair, unproven: Mapping[PositionKey, tuple[Decimal, Decimal]]
) -> Decimal:
    """Value one pair's unproven buys at their conservative cost.

    The confirmed ledger and the unproven map are separate, so the value an
    operator sees must add both: an unproven buy is exposure even though it is
    not tradable inventory.

    Args:
        pair: The resolved pair being valued.
        unproven: Unsettled buy ``(quantity, cost)`` per ledger key.

    Returns:
        The sum of the unproven cost entries for the pair's instruments.
    """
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
    """Value the run's unmatched exposure by instrument, by summing.

    Two sibling pairs can hold a residual on the same venue instrument, and both
    residuals are real: liquidating one pair's 8 does not reduce the other
    pair's 8. The breaker therefore adds every pair's residual for one
    ``(venue, asset)`` rather than taking the largest. Two sibling pairs holding
    8 of the same naked token are 16 of that instrument, not 8. Each leg is still
    counted once per pair.

    Args:
        pairs: The run's resolved pairs.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        The summed exposure per venue-native instrument, in USDC.
    """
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
    """Return the first over-held leg that keeps a pair latched.

    Args:
        pair: The resolved pair being inspected.
        held: Confirmed held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        ``(venue, asset, exposure)`` for the first nonzero residual leg, or None
        when the pair is flat.
    """
    values = leg_exposures(pair, held, cost_basis, fallback_prices)
    for leg in pair.legs:
        key = (leg.venue, leg.asset_id)
        exposure = values.get(key)
        if exposure is not None and exposure > 0:
            return leg.venue, leg.asset_id, exposure
    return None
