"""The venue size grid every order request is quantized onto before it is built."""

from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_DOWN, Decimal, InvalidOperation
from typing import Final

from src.common.models import Venue
from src.venues.polymarket.signing import ExecutionError, resolve_rounding_config

HL_SIZE_DECIMALS: Final = 0
"""Hyperliquid HIP-4 outcome sizes are integral, so the size grid step is one."""


class GridError(Exception):
    """A quantity or market that cannot be placed on a venue's size grid."""


def size_step(venue: Venue, tick_size: Decimal | None = None) -> Decimal:
    """Return the smallest size increment one venue accepts for one instrument."""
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
    """Return the decimals one venue quotes a market's prices at."""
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
    """Return the coarsest increment valid on every leg of a pair."""
    return max(steps, default=Decimal(1))


def _check(value: Decimal) -> None:
    """Require a quantity to be a positive finite decimal."""
    if not value.is_finite() or value <= 0:
        raise GridError(f"order quantity is not a positive finite number: {value}")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a quantity down onto a size grid."""
    _check(value)
    try:
        return value.quantize(step, rounding=ROUND_FLOOR)
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round a quantity up onto a size grid."""
    _check(value)
    try:
        return value.quantize(step, rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def _round_to_step(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    """Round a quantity onto a grid by whole steps with an explicit rounding mode."""
    _check(value)
    try:
        return (value / step).quantize(Decimal(1), rounding=rounding) * step
    except InvalidOperation as exc:
        raise GridError(f"cannot round {value} onto the {step} size grid") from exc


def quantize_buy(value: Decimal, step: Decimal) -> Decimal:
    """Quantize a repair buy: nearest step with halves going down."""
    return _round_to_step(value, step, ROUND_HALF_DOWN)


def quantize_sell(value: Decimal, step: Decimal) -> Decimal:
    """Quantize a repair sell: floor to the step, never above the held quantity."""
    return floor_to_step(value, step)
