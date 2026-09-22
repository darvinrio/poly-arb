"""Hyperliquid HIP-4 execution: validation and conversion of standardized orders.

This module owns the HIP-4 grid, inferred from live outcome books because
``outcomeMeta`` exposes no ``szDecimals`` or tick and the official SDK's
``asset_to_sz_decimals`` only covers ``spotMeta``: prices carry at most 5
decimal places, sizes are integral (``szDecimals = 0``), notional is at least
10 USDC and ``0 < price <= 1``. Validation fails closed — if quantization
would change a value the order is rejected, never silently rounded.

Order conversion produces the exchange's ``a,b,p,s,r,t,c`` wire shape. Signing
and transport live in the client added alongside :func:`convert_order`.
"""

import secrets
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from msgspec import Struct

from src.execution.client import ExecutionError
from src.execution.models import StandardOrder, TimeInForce
from src.venues.hyperliquid.feed import normalize_coin

EXCHANGE_URL: Final = "https://api.hyperliquid.xyz/exchange"
"""Mainnet exchange endpoint; the only environment in v1."""

DEFAULT_TIMEOUT_S: Final = 10.0
"""Default HTTP timeout for one exchange call, in seconds."""

OUTCOME_ASSET_OFFSET: Final = 100_000_000
"""HIP-4 outcome asset id offset: ``asset = OUTCOME_ASSET_OFFSET + encoding``."""

MAX_PRICE_DECIMALS: Final = 5
"""Maximum decimal places the exchange accepts on an outcome price."""

MIN_NOTIONAL: Final = Decimal("10")
"""Minimum order value in USDC (``size * price``)."""

HlTif = Literal["Alo", "Ioc", "Gtc"]
"""Hyperliquid limit time-in-force wire values."""

TIF_WIRE: Final[dict[TimeInForce, HlTif]] = {"gtc": "Gtc", "ioc": "Ioc", "alo": "Alo"}
"""Standard time-in-force to Hyperliquid wire value."""


class HlLimitType(Struct):
    """Hyperliquid limit order type wire value."""

    tif: HlTif


class HlOrderType(Struct):
    """Hyperliquid order type wire value; v1 only carries the limit variant."""

    limit: HlLimitType


class HlOrder(Struct):
    """A Hyperliquid order wire (``a,b,p,s,r,t,c``) ready for signing.

    Field order is the exchange's wire order and must not change: the action
    hash is msgpack over these keys in insertion order.
    """

    a: int
    b: bool
    p: str
    s: str
    r: bool
    t: HlOrderType
    c: str


def hl_asset_id(asset_id: str) -> int:
    """Convert a venue-native outcome coin to its Hyperliquid asset id.

    Args:
        asset_id: Outcome coin, ``<encoding>`` or ``#<encoding>``, where the
            encoding is ``10 * outcome_id + side``.

    Returns:
        The exchange asset id ``OUTCOME_ASSET_OFFSET + encoding``.

    Raises:
        ExecutionError: If the asset id is not a non-negative integer encoding.
    """
    try:
        encoding = int(normalize_coin(asset_id).removeprefix("#"))
    except ValueError as exc:
        raise ExecutionError(f"malformed asset id (expected '#<encoding>'): {asset_id!r}") from exc
    return OUTCOME_ASSET_OFFSET + encoding


def _decimal_to_wire(value: Decimal) -> str:
    """Render a grid-valid Decimal as a plain wire string.

    Normalizes away trailing zeros and always emits fixed-point notation, so a
    value never drifts into scientific notation on the signed payload.

    Args:
        value: A finite Decimal already validated against the venue grid.

    Returns:
        The value as a plain decimal string, e.g. ``0.5`` or ``20``.
    """
    text = format(value.normalize(), "f")
    return "0" if text == "-0" else text


def _validate_cloid(cloid: str) -> str:
    """Validate a client order id and normalize it to lowercase.

    Args:
        cloid: Candidate ``0x`` + 32 hex character string.

    Returns:
        The lowercased cloid.

    Raises:
        ExecutionError: If the cloid is not ``0x`` followed by exactly 32 hex chars.
    """
    if not cloid.startswith("0x") or len(cloid) != 34:
        raise ExecutionError(f"malformed client order id (expected 0x + 32 hex): {cloid!r}")
    try:
        int(cloid[2:], 16)
    except ValueError as exc:
        raise ExecutionError(
            f"malformed client order id (expected 0x + 32 hex): {cloid!r}"
        ) from exc
    return cloid.lower()


def generate_cloid() -> str:
    """Generate a fresh 128-bit client order id.

    Returns:
        A ``0x`` + 32 hex character cloid.
    """
    return f"0x{secrets.token_hex(16)}"


def _validate_size(size: Decimal) -> None:
    """Check a size against the HIP-4 grid.

    Args:
        size: Candidate order size.

    Raises:
        ExecutionError: If the size is not finite, not > 0 or not integral.
    """
    if not size.is_finite():
        raise ExecutionError(f"size must be finite: {size}")
    if size <= 0:
        raise ExecutionError(f"size must be > 0: {size}")
    if size != size.to_integral_value():
        raise ExecutionError(f"size must be integral (szDecimals is 0): {size}")


def _validate_price(price: Decimal) -> None:
    """Check a price against the HIP-4 grid.

    Args:
        price: Candidate limit price.

    Raises:
        ExecutionError: If the price is not finite, not within ``(0, 1]`` or
            carries more than ``MAX_PRICE_DECIMALS`` decimal places.
    """
    if not price.is_finite():
        raise ExecutionError(f"price must be finite: {price}")
    if price <= 0:
        raise ExecutionError(f"price must be > 0: {price}")
    if price > 1:
        raise ExecutionError(f"price must be <= 1: {price}")
    quantum = Decimal(1).scaleb(-MAX_PRICE_DECIMALS)
    try:
        quantized = price.quantize(quantum)
    except InvalidOperation as exc:
        raise ExecutionError(f"price must have at most {MAX_PRICE_DECIMALS} dp: {price}") from exc
    if quantized != price:
        raise ExecutionError(f"price must have at most {MAX_PRICE_DECIMALS} dp: {price}")


def convert_order(order: StandardOrder) -> HlOrder:
    """Validate a standardized order against the HIP-4 grid and convert it to a wire order.

    Validation fails closed: a price beyond 5 decimal places, a fractional size,
    a non-positive value or a notional below 10 USDC is rejected rather than
    rounded onto the grid.

    Args:
        order: The standardized limit order.

    Returns:
        The Hyperliquid wire order with the asset id, wire price/size strings
        and the cloid that was supplied or generated.

    Raises:
        ExecutionError: If the venue is unsupported, the asset id is malformed or
            any grid constraint is violated.
    """
    if order.venue != "hyperliquid":
        raise ExecutionError(f"unsupported venue: {order.venue!r}")
    _validate_size(order.size)
    _validate_price(order.price)
    if order.size * order.price < MIN_NOTIONAL:
        raise ExecutionError(
            f"notional {order.size * order.price} < {MIN_NOTIONAL} USDC minimum:"
            f" size {order.size} * price {order.price}"
        )
    cloid = _validate_cloid(order.client_order_id) if order.client_order_id else generate_cloid()
    return HlOrder(
        a=hl_asset_id(order.asset_id),
        b=order.direction == "buy",
        p=_decimal_to_wire(order.price),
        s=_decimal_to_wire(order.size),
        r=order.reduce_only,
        t=HlOrderType(limit=HlLimitType(tif=TIF_WIRE[order.tif])),
        c=cloid,
    )


def order_action(order: HlOrder) -> dict[str, Any]:
    """Wrap one wire order in the exchange's ``order`` action.

    Keys are inserted in the exchange's order — ``type``, ``orders``,
    ``grouping`` and within each order ``a,b,p,s,r,t,c`` — because the action is
    msgpack-hashed in insertion order before signing (``SigningIssues.md``). The
    returned dict is used both as the signed action and the POST payload.

    Args:
        order: A converted Hyperliquid wire order.

    Returns:
        The single-order action with ``grouping`` set to ``"na"``.
    """
    return {
        "type": "order",
        "orders": [
            {
                "a": order.a,
                "b": order.b,
                "p": order.p,
                "s": order.s,
                "r": order.r,
                "t": {"limit": {"tif": order.t.limit.tif}},
                "c": order.c,
            }
        ],
        "grouping": "na",
    }
