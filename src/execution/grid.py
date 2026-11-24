"""The venue size grid every order request is quantized onto before it is built.

A venue accepts a size only on its own increment, and the increments differ by
orders of magnitude: Polymarket shares trade on the 0.01 grid its configured tick
implies, while Hyperliquid HIP-4 outcome contracts are integral. One module owns
that knowledge so the entry planner, the repair path and the venue clients all
quantize against the same step instead of each carrying its own copy.

:func:`size_step` is the single reader of the signing module's rounding table: a
Polymarket market's step is the size grid its tick size implies, and a tick the
table does not know has no step at all. :func:`coarsest_step` picks the increment
valid on *every* leg of a pair — the entry planner's rule, reused by repair — so a
hybrid pair always sizes its coarse leg to a whole number and lets the fine leg
absorb the difference.

The quantization helpers encode the two directional rules repair needs: a buy
rounds to the nearest step with halves going down, so an over-held pair is not
over-hedged by a whole contract, and a sell floors to the step, so an exit can
never oversell into a short. Both return zero for a quantity below one step,
which is the caller's signal to build no order at all and treat the remainder as
dust. :func:`price_decimals` answers the other grid a report needs: the scale a
venue quotes prices at, so a fill's average price is published at the market's
own precision. Every function here is pure: it raises :class:`GridError` for a
quantity or a market it cannot place, and leaves the decision to the caller.
"""

from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_DOWN, Decimal, InvalidOperation
from typing import Final

from src.common.models import Venue
from src.venues.polymarket.signing import ExecutionError, resolve_rounding_config

HL_SIZE_DECIMALS: Final = 0
"""Hyperliquid HIP-4 outcome sizes are integral, so the size grid step is one."""


class GridError(Exception):
    """A quantity or market that cannot be placed on a venue's size grid.

    Raised by pure grid arithmetic only: an unsupported or missing tick size, a
    non-finite quantity, or a value too large to quantize. Callers translate it
    into their own failure type — a reject-before-transmission for a client, a
    preflight skip for the planner, a refusal reason for the repair path.
    """


def size_step(venue: Venue, tick_size: Decimal | None = None) -> Decimal:
    """Return the smallest size increment one venue accepts for one instrument.

    Hyperliquid HIP-4 sizes are integral, so its step is one contract regardless
    of the instrument. A Polymarket market's step is the size grid its configured
    tick size implies, which the signing module already rounds share sizes onto;
    it is the only place that table is read.

    Args:
        venue: The instrument's venue.
        tick_size: The market's minimum tick size, required for Polymarket and
            ignored for Hyperliquid.

    Returns:
        The size grid step as a positive Decimal.

    Raises:
        GridError: If a Polymarket leg has no tick size, or its tick size is
            unsupported and its size grid cannot be derived.
    """
    if venue == "hyperliquid":
        return Decimal(1).scaleb(-HL_SIZE_DECIMALS)
    if tick_size is None:
        raise GridError("no polymarket tick size: the leg's size grid is unknown")
    try:
        config = resolve_rounding_config(tick_size)
    except ExecutionError as exc:
        raise GridError(str(exc)) from exc
    return Decimal(1).scaleb(-config.size)


def price_decimals(venue: Venue, tick_size: Decimal | None = None) -> int | None:
    """Return the decimals one venue quotes a market's prices at.

    A Polymarket price is a multiple of the market's tick, so its scale is the
    tick's own: two decimals at a ``0.01`` tick. Hyperliquid prices are five
    significant figures rather than a fixed decimal scale, so the venue's own
    reported average price is left exactly as it gave it.

    Args:
        venue: The instrument's venue.
        tick_size: The market's minimum tick size, required for Polymarket and
            ignored for Hyperliquid.

    Returns:
        The price decimals for Polymarket, or None when the venue has no fixed
        decimal scale.

    Raises:
        GridError: If a Polymarket leg has no tick size, or its tick size is
            unsupported and no price scale can be derived.
    """
    if venue == "hyperliquid":
        return None
    if tick_size is None:
        raise GridError("no polymarket tick size: the leg's price scale is unknown")
    try:
        config = resolve_rounding_config(tick_size)
    except ExecutionError as exc:
        raise GridError(str(exc)) from exc
    return config.price


def coarsest_step(steps: Sequence[Decimal]) -> Decimal:
    """Return the coarsest increment valid on every leg of a pair.

    Every venue step is a power of ten (``0.01`` for Polymarket shares, ``1`` for
    integral Hyperliquid outcomes), so a quantity lies on every leg's grid exactly
    when it is a multiple of the coarsest step. Taking the finest step instead
    would derive a Polymarket-valid fractional size that Hyperliquid rejects.

    Args:
        steps: One step per leg of the pair.

    Returns:
        The largest step, or one when the sequence is empty.
    """
    return max(steps, default=Decimal(1))


def _check(value: Decimal) -> None:
    """Require a quantity to be a positive finite decimal.

    Args:
        value: Candidate quantity.

    Raises:
        GridError: If the quantity is not a positive finite number.
    """
    if not value.is_finite() or value <= 0:
        raise GridError(f"order quantity is not a positive finite number: {value}")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a quantity down onto a size grid.

    Args:
        value: Raw quantity.
        step: Target size increment.

    Returns:
        The largest multiple of ``step`` at or below ``value``; zero when the
        quantity is below one step.

    Raises:
        GridError: If the quantity is invalid or cannot be represented on the
            grid.
    """
    _check(value)
    try:
        return value.quantize(step, rounding=ROUND_FLOOR)
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a quantity up onto a size grid.

    The planner's rule: rounding up keeps the planned cheapest-leg notional at or
    above the operator's target and therefore at or above the per-venue minimum.

    Args:
        value: Raw quantity.
        step: Target size increment.

    Returns:
        The smallest multiple of ``step`` at or above ``value``.

    Raises:
        GridError: If the quantity is invalid or cannot be represented on the
            grid.
    """
    _check(value)
    try:
        return value.quantize(step, rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def _round_to_step(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    """Round a quantity onto a grid by whole steps with an explicit rounding mode.

    Args:
        value: Raw quantity.
        step: Target size increment.
        rounding: One of the ``decimal`` rounding constants.

    Returns:
        The rounded quantity, which is always a multiple of ``step``.

    Raises:
        GridError: If the quantity is invalid or too large to quantize.
    """
    _check(value)
    try:
        return (value / step).quantize(Decimal(1), rounding=rounding) * step
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def quantize_buy(value: Decimal, step: Decimal) -> Decimal:
    """Quantize a repair buy: nearest step with halves going down.

    Half-down matters at a hybrid pair's boundary: an over-held fix leg of 1.4
    coarse steps buys one whole contract, not two, so the completion never
    spends more of the missing leg than the residual justifies. A quantity below
    one step quantizes to zero, which means no order is built for it.

    Args:
        value: The quantity that would level the pair.
        step: The pair's coarsest size increment.

    Returns:
        The quantity rounded onto the grid, or zero when it is below one step.

    Raises:
        GridError: If the quantity is invalid or too large to quantize.
    """
    return _round_to_step(value, step, ROUND_HALF_DOWN)


def quantize_sell(value: Decimal, step: Decimal) -> Decimal:
    """Quantize a repair sell: floor to the step, never above the held quantity.

    Flooring is what keeps an exit from overselling: a residual of 7.225807 on a
    one-contract grid sells 7, so a Polymarket-style venue can never be pushed
    into a short the ledger cannot represent. A quantity below one step
    quantizes to zero, which means no exit is submitted for it.

    Args:
        value: The residual quantity held above the pair's smallest leg.
        step: The pair's coarsest size increment.

    Returns:
        The quantity floored onto the grid, or zero when it is below one step.

    Raises:
        GridError: If the quantity is invalid or too large to quantize.
    """
    return floor_to_step(value, step)
