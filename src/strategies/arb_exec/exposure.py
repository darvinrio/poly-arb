"""Pure exposure accounting for the arb execution service.

The execution ledger records what each pair holds per venue-native instrument
from the venues' own confirmed fills. A pair is flat when every leg's quantity is
equal, so its unmatched quantity on one leg is that leg's quantity above the
smallest leg quantity of the same pair. That residual, valued at the leg's
average entry price, is the exposure the safety layer acts on. A caller may also
pass a tolerance, in which case a residual valued at entry prices no larger than
that tolerance counts as flat: two grids that never meet would otherwise latch a
pair on a quantity no venue can trade.

The helpers are deliberately pure and synchronous: the service updates its
ledger immediately after an attempt resolves, before any further ``await``, so a
signal dispatched while a repair is running cannot slip past the latch.

A pair's own numbers are never copied onto a sibling pair that trades the same
instrument. The aggregate breaker therefore deduplicates by ``(venue, asset)``
before summing: one naked token is counted once, however many pairs name it.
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
"""Leg statuses whose venue-reported fill numbers the ledger adopts."""

UNRESOLVED_LEG_STATUSES: Final[frozenset[str]] = frozenset({"resting", "pending", "unknown"})
"""Leg statuses whose quantity is held conservatively at the requested size."""

PROVISIONAL_LEG_STATUSES: Final[frozenset[str]] = frozenset({"resting", "pending"})
"""Unresolved statuses whose hold is a provisional contribution.

An ``unknown`` leg is held conservatively too, but it has no order id to resolve,
so its hold is not provisional: it is cleared only by a venue position read.
"""

ZERO: Final[Decimal] = Decimal(0)
"""Decimal zero used so ledger arithmetic never falls back to ``int``."""


def _buy_quantity_and_cost(leg: ExecutionLegReport) -> tuple[Decimal, Decimal] | None:
    """Return the quantity and cash a confirmed or unresolved buy contributes.

    A confirmed fill contributes the venue's own filled size at its average
    price, falling back to the requested notional when the venue omitted a
    price. An unresolved leg contributes the whole request conservatively: the
    order may still have filled, and an ambiguous exit must never look flat.

    Args:
        leg: One leg report from a settled attempt.

    Returns:
        ``(quantity, cost)`` to add to the ledger, or None when the leg neither
        filled nor remains unresolved.
    """
    if leg.status in FILLED_LEG_STATUSES:
        size = leg.filled_size if leg.filled_size is not None else leg.requested_size
        if size is None or size <= 0:
            return None
        if leg.avg_price is not None:
            cost = size * leg.avg_price
        elif leg.price is not None:
            cost = size * leg.price
        else:
            cost = leg.requested_notional if leg.requested_notional is not None else ZERO
        return size, cost
    if leg.status in UNRESOLVED_LEG_STATUSES:
        size = leg.requested_size
        if size is None or size <= 0:
            return None
        if leg.price is not None:
            cost = size * leg.price
        else:
            cost = leg.requested_notional if leg.requested_notional is not None else ZERO
        return size, cost
    return None


def _apply_buy(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    key: PositionKey,
    leg: ExecutionLegReport,
) -> None:
    """Accumulate one confirmed or unresolved leg into the ledger.

    Buys add to the pair's position; they never overwrite it. A pair that
    completed an earlier attempt and then fills another leg must keep both.

    Args:
        held: Held quantity per ledger key, updated in place.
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
        held: Held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        key: The leg's ledger key.
        leg: The leg report being applied.
    """
    if leg.status not in FILLED_LEG_STATUSES:
        return
    size = leg.filled_size if leg.filled_size is not None else leg.requested_size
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


def provisional_hold(leg: ExecutionLegReport) -> tuple[Decimal, Decimal] | None:
    """Return the quantity and cash an unresolved buy holds provisionally.

    The hold is what :func:`_buy_quantity_and_cost` contributes for a ``pending``
    or ``resting`` leg: the whole request at the leg's limit price. Recording it
    separately is what lets a later terminal resolution remove exactly the
    phantom it created and put the real fill in its place.

    Args:
        leg: One leg report from a settled attempt.

    Returns:
        ``(quantity, cost)`` the leg currently contributes, or None when the leg
        is not an unresolved buy.
    """
    if leg.direction != "buy" or leg.status not in PROVISIONAL_LEG_STATUSES:
        return None
    return _buy_quantity_and_cost(leg)


def release_hold(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    key: PositionKey,
    quantity: Decimal,
    cost: Decimal,
) -> None:
    """Remove one provisional contribution from the ledger.

    The removal is clamped at zero and drops a key that reaches it, so a ledger
    already reduced by another leg cannot go negative. It must run in the same
    synchronous step that re-applies the resolved contribution, before any
    ``await``, so no signal observes the half-reversed state.

    Args:
        held: Held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        key: The ledger key whose provisional contribution is removed.
        quantity: Quantity the provisional contribution added.
        cost: Cash the provisional contribution added.
    """
    remaining = held.get(key, ZERO) - quantity
    if remaining <= 0:
        held.pop(key, None)
        cost_basis.pop(key, None)
        return
    basis = max(ZERO, cost_basis.get(key, ZERO) - cost)
    held[key] = remaining
    cost_basis[key] = basis


def apply_legs(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    pair_id: int,
    legs: Iterable[ExecutionLegReport],
) -> None:
    """Apply a set of leg reports to one pair's exposure ledger.

    A confirmed buy adds its fill — or its whole request while unresolved — and
    an error leg changes nothing. A confirmed sell reduces the position at the
    pre-sell average, so an unwind leaves the pair flat without rewriting the
    remaining cost basis.

    Args:
        held: Held quantity per ledger key, updated in place.
        cost_basis: Cash paid per ledger key, updated in place.
        pair_id: The pair that owns every leg.
        legs: The settled or exit leg reports to apply.
    """
    for leg in legs:
        key = (pair_id, leg.asset_id)
        if leg.direction == "sell":
            _apply_sell(held, cost_basis, key, leg)
        else:
            _apply_buy(held, cost_basis, key, leg)


def apply_report(
    held: dict[PositionKey, Decimal],
    cost_basis: dict[PositionKey, Decimal],
    report: ExecutionReport | None,
) -> None:
    """Apply every leg of one settled attempt to the exposure ledger.

    A buy adds its confirmed fill — or its whole request while unresolved — and
    an error leg changes nothing. A confirmed sell reduces the position at the
    pre-sell average, so an unwind leaves the pair flat without rewriting the
    remaining cost basis.

    Args:
        held: Held quantity per ledger key, updated in place.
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
        held: Held quantity per ledger key.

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
        held: Held quantity per ledger key.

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
) -> bool:
    """Report whether the pair's unmatched quantity is flat, or only dust.

    An exact test compares quantities, which two venues never make equal once
    one leg trades on a 0.01-share grid and the other on an integral one: a
    residual below either grid has no matching trade. A tolerance therefore
    judges the *valued* residual instead — USDC at the leg's entry price — since
    0.2 shares and 0.2 contracts are not comparable units. A leg that has a
    residual but no cost basis cannot be valued, so it stays unflattened rather
    than being written off blind.

    Args:
        pair: The resolved pair being checked.
        held: Held quantity per ledger key.
        cost_basis: Cash paid per ledger key; only read when ``tolerance`` is
            positive.
        tolerance: Largest valued residual in USDC that still counts as flat.
            Zero — the default — keeps the exact quantity test.

    Returns:
        True when every residual is zero, or when ``tolerance`` is positive and
        the residual valued at entry prices is at or below it.
    """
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
        held: Held quantity per ledger key.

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
        held: Held quantity per ledger key.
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
        held: Held quantity per ledger key.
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
        held: Held quantity per ledger key.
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
        held: Held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        The sum of every residual leg's quantity times its entry price.
    """
    return sum(
        leg_exposures(pair, held, cost_basis, fallback_prices).values(),
        ZERO,
    )


def aggregate_exposure(
    pairs: Iterable[ResolvedPair],
    held: Mapping[PositionKey, Decimal],
    cost_basis: Mapping[PositionKey, Decimal],
    fallback_prices: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Value the run's unmatched exposure, counting one instrument once.

    Two sibling pairs can hold a residual on the same venue instrument. Summing
    their pair exposures would double count one naked position, so the breaker
    takes the largest exposure each distinct ``(venue, asset)`` names and sums
    those.

    Args:
        pairs: The run's resolved pairs.
        held: Held quantity per ledger key.
        cost_basis: Cash paid per ledger key.
        fallback_prices: Optional price per asset for a leg without a basis.

    Returns:
        The deduplicated aggregate exposure in USDC.
    """
    per_key: dict[tuple[Venue, str], Decimal] = {}
    for pair in pairs:
        for key, value in leg_exposures(pair, held, cost_basis, fallback_prices).items():
            per_key[key] = max(per_key.get(key, ZERO), value)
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
        held: Held quantity per ledger key.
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
