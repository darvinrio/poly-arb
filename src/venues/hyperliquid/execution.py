"""Hyperliquid HIP-4 execution: validation, conversion, signing and transport.

This module owns the HIP-4 grid, inferred from live outcome books because
``outcomeMeta`` exposes no ``szDecimals`` or tick and the official SDK's
``asset_to_sz_decimals`` only covers ``spotMeta``: prices carry at most 5
decimal places, sizes are integral (``szDecimals = 0``), notional is at least
the operator-confirmed 1 USDC and ``0 < price <= 1``. Validation fails closed —
if quantization would change a value the order is rejected, never silently
rounded. The common ``ioc`` maps to the exchange's own ``Ioc``, so the venue
cancels whatever did not fill itself; no application-side cancel is issued.

Order conversion produces the exchange's ``a,b,p,s,r,t,c`` wire shape and
:class:`HyperliquidExecutionClient` signs and POSTs it over one long-lived
``httpx.AsyncClient``. The client performs exactly one POST per call and never
retries: an ambiguous transport failure raises ``ExecutionError`` carrying the
assigned cloid so the operator can cancel-by-cloid before re-placing. A request
the conversion step itself refuses — a fractional size, an off-grid price, a
notional under the minimum — raises ``ExecutionRejection`` instead, because
nothing was signed away and no fill is possible. The same
transport serves the unsigned info endpoint, where
:meth:`HyperliquidExecutionClient.available_balance` reads the account's
spot USDC — HIP-4 outcome markets settle against the spot wallet, not perp
margin — the balance duty :class:`~src.execution.client.ExecutionClient`
puts on every client.
"""

import secrets
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

import httpx
from eth_account.signers.local import LocalAccount
from loguru import logger
from msgspec import Struct

from src.execution.client import ExecutionError, ExecutionRejection
from src.execution.models import (
    CancelResult,
    ExecutionVenue,
    OrderResult,
    StandardOrder,
    TimeInForce,
)
from src.venues.hyperliquid.signing import sign_l1_action

EXCHANGE_URL: Final = "https://api.hyperliquid.xyz/exchange"
"""Mainnet exchange endpoint; the only environment in v1."""

INFO_URL: Final = "https://api.hyperliquid.xyz/info"
"""Mainnet info endpoint: unsigned read requests for account-level state."""

DEFAULT_TIMEOUT_S: Final = 10.0
"""Default HTTP timeout for one exchange call, in seconds."""

OUTCOME_ASSET_OFFSET: Final = 100_000_000
"""HIP-4 outcome asset id offset: ``asset = OUTCOME_ASSET_OFFSET + encoding``."""

MAX_PRICE_DECIMALS: Final = 5
"""Maximum decimal places the exchange accepts on an outcome price."""

MIN_NOTIONAL: Final = Decimal("1")
"""Minimum order value in USDC (``size * price``)."""

HlTif = Literal["Alo", "Ioc", "Gtc"]
"""Hyperliquid limit time-in-force wire values."""

TIF_WIRE: Final[dict[TimeInForce, HlTif]] = {"gtc": "Gtc", "ioc": "Ioc", "alo": "Alo"}
"""Standard time-in-force to Hyperliquid wire value."""

_CANCELED_ORDER_STATUSES: Final = frozenset({"canceled", "rejected"})
"""Per-order exchange statuses that are terminal without any fill."""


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


def _coin_encoding(coin: object) -> int | None:
    """Parse an outcome coin string into its numeric encoding.

    The venue writes the same outcome balance as ``+<encoding>`` in
    ``spotClearinghouseState`` and ``#<encoding>`` in book data, so both forms
    normalize to one number. Only ASCII decimal digits after an optional single
    ``+`` or ``#`` prefix are accepted: signs, underscores and unicode digits
    are refused rather than coerced by ``int``.

    Args:
        coin: Raw coin string, e.g. ``"+14740"`` or ``"#14740"``.

    Returns:
        The numeric encoding, or None when the coin is not in either form.
    """
    if not isinstance(coin, str):
        return None
    raw = coin[1:] if coin.startswith(("+", "#")) else coin
    if not raw.isascii() or not raw.isdigit():
        return None
    return int(raw)


def hl_asset_id(asset_id: str) -> int:
    """Convert a venue-native outcome coin to its Hyperliquid asset id.

    Args:
        asset_id: Outcome coin, ``<encoding>``, ``#<encoding>`` or
            ``+<encoding>``, where the encoding is ``10 * outcome_id + side``.

    Returns:
        The exchange asset id ``OUTCOME_ASSET_OFFSET + encoding``.

    Raises:
        ExecutionError: If the coin is not a plain non-negative integer encoding
            or its side digit is neither 0 nor 1.
    """
    encoding = _coin_encoding(asset_id)
    if encoding is None:
        raise ExecutionError(f"malformed asset id (expected '#<encoding>'): {asset_id!r}")
    if encoding % 10 not in (0, 1):
        raise ExecutionError(
            f"outcome encoding must end in 0 or 1 (10 * outcome_id + side): {asset_id!r}"
        )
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


def validate_oid(oid: int | str) -> int:
    """Validate a venue order id and normalize it to a positive int.

    Hyperliquid order ids are positive integers; Polymarket's are ``0x`` hashes,
    so a ``str`` form is accepted only if it parses as a base-10 integer. This
    is the venue's own guard against being handed another venue's order id.

    Args:
        oid: Candidate order id, from an ``OrderResult`` or an operator.

    Returns:
        The order id as a positive int.

    Raises:
        ExecutionError: If the id is not a base-10 integer or is not > 0.
    """
    if isinstance(oid, bool):
        raise ExecutionError(f"expected integer order id: {oid!r}")
    if isinstance(oid, int):
        value = oid
    elif isinstance(oid, str):
        try:
            value = int(oid, 10)
        except ValueError as exc:
            raise ExecutionError(f"expected integer order id: {oid!r}") from exc
    else:
        raise ExecutionError(f"expected integer order id: {oid!r}")
    if value <= 0:
        raise ExecutionError(f"order id must be > 0: {value}")
    return value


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
    a non-positive value or a notional below the 1 USDC minimum is rejected
    rather than rounded onto the grid. Every refusal here happens before the
    order is signed or sent, so it raises
    :class:`~src.execution.client.ExecutionRejection` rather than the ambiguous
    :class:`~src.execution.client.ExecutionError`.

    Args:
        order: The standardized limit order.

    Returns:
        The Hyperliquid wire order with the asset id, wire price/size strings
        and the cloid that was supplied or generated.

    Raises:
        ExecutionRejection: If the venue is unsupported, the time-in-force has no
            HIP-4 mapping, the asset id is malformed or any grid constraint is
            violated. Nothing was transmitted.
    """
    if order.venue != "hyperliquid":
        raise ExecutionRejection(f"unsupported venue: {order.venue!r}")
    tif = TIF_WIRE.get(order.tif)
    if tif is None:
        raise ExecutionRejection(f"unsupported time-in-force for Hyperliquid: {order.tif!r}")
    try:
        _validate_size(order.size)
        _validate_price(order.price)
        asset = hl_asset_id(order.asset_id)
        cloid = (
            _validate_cloid(order.client_order_id) if order.client_order_id else generate_cloid()
        )
    except ExecutionError as exc:
        raise ExecutionRejection(str(exc)) from exc
    if order.size * order.price < MIN_NOTIONAL:
        raise ExecutionRejection(
            f"notional {order.size * order.price} < {MIN_NOTIONAL} USDC minimum:"
            f" size {order.size} * price {order.price}"
        )
    return HlOrder(
        a=asset,
        b=order.direction == "buy",
        p=_decimal_to_wire(order.price),
        s=_decimal_to_wire(order.size),
        r=order.reduce_only,
        t=HlOrderType(limit=HlLimitType(tif=tif)),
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


def cancel_action(asset_id: str, oid: int) -> dict[str, Any]:
    """Build the exchange's ``cancel`` action for one order id.

    Keys are inserted in the exchange's order (``type``, then each cancel's
    ``a``/``o``) because the action is msgpack-hashed in insertion order before
    signing. The optional ``fast`` flag is omitted: the exchange rejects actions
    hashed with ``f: false`` (``Exchange.md``).

    Args:
        asset_id: Venue-native outcome coin the order lives on.
        oid: Exchange order id to cancel.

    Returns:
        The single-cancel action, ready to sign and POST.

    Raises:
        ExecutionError: If the asset id is malformed.
    """
    return {"type": "cancel", "cancels": [{"a": hl_asset_id(asset_id), "o": oid}]}


def cancel_by_cloid_action(asset_id: str, cloid: str) -> dict[str, Any]:
    """Build the exchange's ``cancelByCloid`` action for one client order id.

    Keys are inserted in the exchange's order (``type``, then each cancel's
    ``asset``/``cloid``) because the action is msgpack-hashed in insertion order
    before signing. The optional ``fast`` flag is omitted: the exchange rejects
    actions hashed with ``f: false`` (``Exchange.md``). This is the safe recovery
    path for an ambiguous timed-out place.

    Args:
        asset_id: Venue-native outcome coin the order lives on.
        cloid: Client order id (``0x`` + 32 hex) assigned at placement.

    Returns:
        The single-cancel action, ready to sign and POST.

    Raises:
        ExecutionError: If the asset id or cloid is malformed.
    """
    return {
        "type": "cancelByCloid",
        "cancels": [{"asset": hl_asset_id(asset_id), "cloid": _validate_cloid(cloid)}],
    }


def _response_oid(raw: object, cloid: str) -> int:
    """Validate an order id read from an exchange response.

    Args:
        raw: The decoded ``oid`` field, normally an int.
        cloid: Cloid the response belongs to, carried on any failure.

    Returns:
        The order id as a positive int.

    Raises:
        ExecutionError: If the id is not a positive base-10 integer.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ExecutionError(f"unexpected order id in response: {raw!r}", client_order_id=cloid)
    try:
        return validate_oid(raw)
    except ExecutionError as exc:
        raise ExecutionError(str(exc), client_order_id=cloid) from exc


def _response_decimal(raw: object, field: str, cloid: str) -> Decimal:
    """Read one numeric order-response field as an exact finite Decimal.

    Args:
        raw: The decoded field value.
        field: Field name, used in error messages.
        cloid: Cloid the response belongs to, carried on any failure.

    Returns:
        The field as a finite Decimal.

    Raises:
        ExecutionError: If the field is missing, non-numeric or non-finite.
    """
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise ExecutionError(
            f"missing numeric {field} in order status: {raw!r}", client_order_id=cloid
        )
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ExecutionError(
            f"malformed {field} in order status: {raw!r}", client_order_id=cloid
        ) from exc
    if not value.is_finite():
        raise ExecutionError(f"non-finite {field} in order status: {raw!r}", client_order_id=cloid)
    return value


def _parse_order_response(body: dict[str, Any], cloid: str) -> OrderResult:
    """Map one exchange response body onto a single-order result.

    ``resting`` keeps the exchange oid, ``filled`` adds the fill size and
    average price and ``error`` is a definitive rejection. A ``canceled`` or
    ``rejected`` per-order status is terminal without a fill, so it is reported
    as an ``error`` rather than left ambiguous. ``waitingForFill`` means the
    order is accepted and working, so it maps to ``resting``. Any other status
    is ambiguous and raises.

    Args:
        body: Decoded ``POST /exchange`` JSON body.
        cloid: Cloid sent (or generated) for the order.

    Returns:
        ``resting``/``filled`` with the exchange oid, or ``error`` with the
        venue rejection string.

    Raises:
        ExecutionError: If the top-level status is not ``ok``, the response does
            not contain exactly one per-order status, a per-order payload is
            malformed, or the status is not recognized.
    """
    if body.get("status") != "ok":
        raise ExecutionError(
            f"exchange rejected order: {body.get('response')!r}", client_order_id=cloid
        )
    response = body.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, list) or len(statuses) != 1:
        raise ExecutionError(f"unexpected order response shape: {body!r}", client_order_id=cloid)
    status = statuses[0]
    if isinstance(status, str):
        if status == "waitingForFill":
            return OrderResult(
                status="resting", client_order_id=cloid, venue_phase="waitingForFill"
            )
        if status in _CANCELED_ORDER_STATUSES:
            return OrderResult(
                status="error", error=status, client_order_id=cloid, venue_phase=status
            )
        raise ExecutionError(f"unrecognized order status: {status!r}", client_order_id=cloid)
    if not isinstance(status, dict):
        raise ExecutionError(f"unexpected order status shape: {status!r}", client_order_id=cloid)
    if "resting" in status:
        resting = status["resting"]
        oid = resting.get("oid") if isinstance(resting, dict) else resting
        return OrderResult(
            status="resting",
            oid=_response_oid(oid, cloid),
            client_order_id=cloid,
            venue_phase="resting",
        )
    if "waitingForFill" in status:
        waiting = status["waitingForFill"]
        raw_oid = waiting.get("oid") if isinstance(waiting, dict) else None
        oid = _response_oid(raw_oid, cloid) if raw_oid is not None else None
        return OrderResult(
            status="resting", oid=oid, client_order_id=cloid, venue_phase="waitingForFill"
        )
    if "filled" in status:
        filled = status["filled"]
        if not isinstance(filled, dict):
            raise ExecutionError(
                f"unexpected filled order shape: {filled!r}", client_order_id=cloid
            )
        return OrderResult(
            status="filled",
            oid=_response_oid(filled.get("oid"), cloid),
            filled_size=_response_decimal(filled.get("totalSz"), "totalSz", cloid),
            avg_price=_response_decimal(filled.get("avgPx"), "avgPx", cloid),
            client_order_id=cloid,
            venue_phase="filled",
        )
    if "error" in status:
        return OrderResult(
            status="error",
            error=str(status["error"]),
            client_order_id=cloid,
            venue_phase="error",
        )
    if "canceled" in status:
        reason = status["canceled"]
        text = reason if isinstance(reason, str) and reason else "order canceled"
        return OrderResult(
            status="error", error=text, client_order_id=cloid, venue_phase="canceled"
        )
    raise ExecutionError(f"unrecognized order status: {status!r}", client_order_id=cloid)


def _parse_cancel_response(body: dict[str, Any], cloid: str | None) -> CancelResult:
    """Map one exchange cancel response body onto a single-cancel result.

    A ``success`` proves the exchange accepted the cancel request; it does not
    prove the order never filled, because an order can fill between the request
    and its processing. A ``MissingOrder`` per-cancel error (``"Order was never
    placed, already canceled, or filled."``) is an ``error`` result, not a
    failure: cancels are idempotent, but the message conflates a never-placed
    order, an already-canceled one and a filled one, so it is **not** evidence
    of absence. Callers must resolve ``orderStatus`` (by oid or cloid) before
    re-placing anything.

    Args:
        body: Decoded ``POST /exchange`` JSON body.
        cloid: Cloid the cancel targeted, carried on any failure; ``None`` when
            cancelling by order id.

    Returns:
        ``success``, or ``error`` with the venue rejection string. Neither
        answers whether the order filled.

    Raises:
        ExecutionError: If the top-level status is not ``ok`` or the response
            does not contain exactly one per-cancel status.
    """
    if body.get("status") != "ok":
        raise ExecutionError(
            f"exchange rejected cancel: {body.get('response')!r}", client_order_id=cloid
        )
    response = body.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, list) or len(statuses) != 1:
        raise ExecutionError(f"unexpected cancel response shape: {body!r}", client_order_id=cloid)
    status = statuses[0]
    if status == "success":
        return CancelResult(status="success")
    if isinstance(status, dict) and "error" in status:
        return CancelResult(status="error", error=str(status["error"]))
    raise ExecutionError(f"unrecognized cancel status: {status!r}", client_order_id=cloid)


def parse_spot_available(body: Any) -> Decimal:
    """Parse the account's available spot USDC from a ``spotClearinghouseState`` body.

    The parsed value is the account-level spot USDC unencumbered for trading:
    the USDC entry's ``total`` minus its ``hold``, the latter being what open
    spot orders have reserved. Parsing fails closed — a body without a
    well-formed USDC entry is rejected rather than defaulted, because a
    defaulted balance is a guess the gate would spend against.

    Args:
        body: Decoded ``POST /info`` JSON body for ``type``
            ``spotClearinghouseState``. The numeric fields arrive as decimal
            strings per the exchange's convention.

    Returns:
        The unencumbered spot USDC amount as an exact finite Decimal.

    Raises:
        ExecutionError: If the body is not a mapping, is an error response,
            lacks a ``balances`` list with a USDC entry, or any of that entry's
            numeric fields is missing, malformed or non-finite.
    """
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected spotClearinghouseState body shape: {body!r}")
    if "error" in body:
        raise ExecutionError(f"spotClearinghouseState rejected the request: {body['error']!r}")
    balances = body.get("balances")
    if not isinstance(balances, list):
        raise ExecutionError(f"missing balances list in spotClearinghouseState: {balances!r}")
    entry = next(
        (item for item in balances if isinstance(item, dict) and item.get("coin") == "USDC"),
        None,
    )
    if entry is None:
        raise ExecutionError("no USDC entry in spotClearinghouseState balances")
    fields: dict[str, Decimal] = {}
    for field in ("total", "hold"):
        raw = entry.get(field)
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise ExecutionError(f"missing numeric {field} in spot USDC entry: {raw!r}")
        try:
            value = Decimal(str(raw))
        except InvalidOperation as exc:
            raise ExecutionError(f"malformed {field} in spot USDC entry: {raw!r}") from exc
        if not value.is_finite():
            raise ExecutionError(f"non-finite {field} in spot USDC entry: {raw!r}")
        fields[field] = value
    return fields["total"] - fields["hold"]


def parse_spot_positions(body: Any, coins: Sequence[str]) -> dict[str, Decimal]:
    """Parse held quantities for the requested outcome coins from a spot body.

    The spot wallet is one ``balances`` list mixing USDC with every outcome
    token the account holds, so one ``spotClearinghouseState`` read answers all
    requested coins. The venue writes an outcome balance as ``+<encoding>``
    while the book and configuration use ``#<encoding>``, so entries are matched
    on the numeric encoding: both forms for one outcome resolve to the same
    requested coin. Every requested coin is present in the result with ``0``
    when the body has no entry for it; every nonzero entry is logged with its
    raw coin string so the operator sees the venue's own form. Parsing fails
    closed: a nonzero entry whose coin cannot be parsed, two entries for one
    encoding with different totals, and a malformed requested coin are errors
    rather than a defaulted zero, because a defaulted position would let an
    armed run trade over inventory it cannot see.

    Args:
        body: Decoded ``POST /info`` JSON body for ``type``
            ``spotClearinghouseState``. The numeric fields arrive as decimal
            strings per the exchange's convention.
        coins: Requested outcome coins in their normalized ``#<encoding>`` form.

    Returns:
        Held quantity per requested coin, with ``0`` for a flat position.

    Raises:
        ExecutionError: If the body is not a mapping, is an error response,
            lacks a ``balances`` list, a requested coin is malformed, a nonzero
            entry's coin has no parseable encoding, two entries disagree on one
            encoding's total, or any entry's ``total`` is missing, malformed,
            non-finite or negative.
    """
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected spotClearinghouseState body shape: {body!r}")
    if "error" in body:
        raise ExecutionError(f"spotClearinghouseState rejected the request: {body['error']!r}")
    balances = body.get("balances")
    if not isinstance(balances, list):
        raise ExecutionError(f"missing balances list in spotClearinghouseState: {balances!r}")
    requested: dict[int, str] = {}
    for coin in coins:
        encoding = _coin_encoding(coin)
        if encoding is None:
            raise ExecutionError(
                f"malformed requested outcome coin (expected '#<encoding>'): {coin!r}"
            )
        requested.setdefault(encoding, coin)
    totals: dict[int, tuple[str, Decimal]] = {}
    for entry in balances:
        if not isinstance(entry, dict):
            continue
        coin = entry.get("coin")
        if coin == "USDC":
            continue
        raw = entry.get("total")
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise ExecutionError(f"missing numeric total in spot balance for {coin!r}: {raw!r}")
        try:
            total = Decimal(str(raw))
        except InvalidOperation as exc:
            raise ExecutionError(f"malformed total in spot balance for {coin!r}: {raw!r}") from exc
        if not total.is_finite():
            raise ExecutionError(f"non-finite total in spot balance for {coin!r}: {raw!r}")
        if total < 0:
            raise ExecutionError(f"negative total in spot balance for {coin!r}: {raw!r}")
        encoding = _coin_encoding(coin)
        if encoding is None:
            if total != 0:
                raise ExecutionError(f"unreadable nonzero spot balance coin={coin!r} total={total}")
            continue
        if total != 0:
            logger.info(
                "hyperliquid spot balance coin={} encoding={} total={} (configured={})",
                coin,
                encoding,
                total,
                encoding in requested,
            )
        previous = totals.get(encoding)
        if previous is not None and previous[1] != total:
            raise ExecutionError(
                f"conflicting spot balances for encoding {encoding}:"
                f" {previous[0]!r} total={previous[1]}, {coin!r} total={total}"
            )
        totals[encoding] = (coin, total)
    held: dict[str, Decimal] = {coin: Decimal(0) for coin in coins}
    for encoding, coin in requested.items():
        matched = totals.get(encoding)
        if matched is not None:
            held[coin] = matched[1]
    return held


def parse_all_spot_positions(body: Any) -> dict[str, Decimal]:
    """Parse every nonzero outcome balance in a ``spotClearinghouseState`` body.

    Unlike :func:`parse_spot_positions`, this read is not narrowed to requested
    coins: it reports the account's whole outcome inventory so an arm gate can
    refuse an account that holds something the run never configured. The spot
    wallet's ``balances`` list mixes USDC with every outcome token, so the USDC
    entry is skipped and each remaining nonzero total is keyed by its numeric
    encoding in the normalized ``#<encoding>`` form — the venue writes the same
    balance as ``+<encoding>``. Parsing fails closed: an unreadable nonzero coin
    and two entries for one encoding with different totals are errors rather
    than silently omitted holdings.

    Args:
        body: Decoded ``POST /info`` JSON body for ``type``
            ``spotClearinghouseState``. The numeric fields arrive as decimal
            strings per the exchange's convention.

    Returns:
        Held quantity per nonzero outcome coin, keyed ``#<encoding>``. Empty for
        a flat account.

    Raises:
        ExecutionError: If the body is not a mapping, is an error response,
            lacks a ``balances`` list, a nonzero entry's coin has no parseable
            encoding, two entries disagree on one encoding's total, or any
            entry's ``total`` is missing, malformed, non-finite or negative.
    """
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected spotClearinghouseState body shape: {body!r}")
    if "error" in body:
        raise ExecutionError(f"spotClearinghouseState rejected the request: {body['error']!r}")
    balances = body.get("balances")
    if not isinstance(balances, list):
        raise ExecutionError(f"missing balances list in spotClearinghouseState: {balances!r}")
    nonzero: dict[int, tuple[str, Decimal]] = {}
    for entry in balances:
        if not isinstance(entry, dict):
            continue
        coin = entry.get("coin")
        if coin == "USDC":
            continue
        raw = entry.get("total")
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise ExecutionError(f"missing numeric total in spot balance for {coin!r}: {raw!r}")
        try:
            total = Decimal(str(raw))
        except InvalidOperation as exc:
            raise ExecutionError(f"malformed total in spot balance for {coin!r}: {raw!r}") from exc
        if not total.is_finite():
            raise ExecutionError(f"non-finite total in spot balance for {coin!r}: {raw!r}")
        if total < 0:
            raise ExecutionError(f"negative total in spot balance for {coin!r}: {raw!r}")
        encoding = _coin_encoding(coin)
        if encoding is None:
            if total != 0:
                raise ExecutionError(f"unreadable nonzero spot balance coin={coin!r} total={total}")
            continue
        if total == 0:
            continue
        previous = nonzero.get(encoding)
        if previous is not None and previous[1] != total:
            raise ExecutionError(
                f"conflicting spot balances for encoding {encoding}:"
                f" {previous[0]!r} total={previous[1]}, {coin!r} total={total}"
            )
        nonzero[encoding] = (coin, total)
        logger.info("hyperliquid spot balance coin={} encoding={} total={}", coin, encoding, total)
    return {f"#{encoding}": total for encoding, (_coin, total) in nonzero.items()}


class HlExecutionConfig(Struct):
    """Transport configuration for :class:`HyperliquidExecutionClient`.

    Mainnet is the only environment in v1; the defaults are the fixed exchange
    endpoint and the 10 second per-call timeout.
    """

    base_url: str = EXCHANGE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S


class HyperliquidExecutionClient:
    """Signs and submits HIP-4 orders to the Hyperliquid exchange.

    The client owns one lazily created long-lived ``httpx.AsyncClient`` and is
    used as an async context manager or closed explicitly with :meth:`aclose`.
    It performs exactly one POST per call and never retries: a transport failure
    whose outcome is unknown raises ``ExecutionError`` carrying the cloid so the
    order can be reconciled via ``cancelByCloid``, while a request its own
    conversion refuses raises ``ExecutionRejection`` and is known to have bought
    nothing. It also answers
    :meth:`available_balance`, the balance duty
    :class:`~src.execution.client.ExecutionClient` puts on every client — an
    unsigned info read of the account's available spot USDC — and
    :meth:`open_positions`/:meth:`all_positions`, the held-inventory reads over
    the same spot wallet, the latter returning every nonzero outcome balance.
    """

    def __init__(self, account: LocalAccount, config: HlExecutionConfig | None = None) -> None:
        """Store the signing account and transport config.

        Args:
            account: Mainnet master EOA used to sign L1 actions.
            config: Transport config; defaults to mainnet with a 10s timeout.
        """
        self._account = account
        self._config = config if config is not None else HlExecutionConfig()
        self._http: httpx.AsyncClient | None = None
        self._last_nonce = 0

    async def __aenter__(self) -> "HyperliquidExecutionClient":
        """Enter the async context, creating the transport on first use.

        Returns:
            This client.
        """
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the transport on context exit.

        Args:
            exc_info: Unused exception triple from the context manager protocol.
        """
        await self.aclose()

    def _transport(self) -> httpx.AsyncClient:
        """Return the long-lived HTTP client, creating it on first use.

        Returns:
            The shared ``httpx.AsyncClient``.
        """
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._config.timeout_s)
        return self._http

    def _next_nonce(self) -> int:
        """Return a strictly monotonic epoch-millisecond nonce.

        The nonce is assigned with no intervening ``await`` so concurrent calls
        cannot collide or regress.

        Returns:
            ``max(now_ms, last + 1)``.
        """
        nonce = max(time.time_ns() // 1_000_000, self._last_nonce + 1)
        self._last_nonce = nonce
        return nonce

    async def _sign_and_post(self, action: dict[str, Any], cloid: str | None) -> dict[str, Any]:
        """Assign a nonce, sign one action and POST it exactly once.

        Args:
            action: The action dict, built in the exchange's key order.
            cloid: Cloid the action belongs to, carried on any failure; ``None``
                for actions without a client order id (e.g. cancel-by-oid).

        Returns:
            The decoded JSON response body.

        Raises:
            ExecutionError: On transport failure, a non-200 response or a
                non-JSON body.
        """
        nonce = self._next_nonce()
        signature = sign_l1_action(self._account, action, None, nonce, None, True)
        return await self._post(
            self._config.base_url,
            {
                "action": action,
                "nonce": nonce,
                "signature": {"r": signature.r, "s": signature.s, "v": signature.v},
            },
            cloid,
        )

    async def _post(self, url: str, payload: dict[str, Any], cloid: str | None) -> dict[str, Any]:
        """POST one payload onto the venue, classifying transport failures.

        Args:
            url: Endpoint to POST to — the exchange endpoint for signed
                actions, the info endpoint for unsigned reads.
            payload: The JSON request body.
            cloid: Cloid the payload belongs to, carried on any failure.

        Returns:
            The decoded JSON response body.

        Raises:
            ExecutionError: On a transport failure, a non-200 response or a
                non-JSON body.
        """
        ref = cloid if cloid is not None else "-"
        try:
            response = await self._transport().post(url, json=payload)
        except httpx.HTTPError as exc:
            logger.warning("venue POST failed -> {} (cloid {}): {}", url, ref, exc)
            raise ExecutionError(f"venue transport failure: {exc}", client_order_id=cloid) from exc
        if response.status_code != 200:
            logger.warning("venue returned HTTP {} (cloid {})", response.status_code, ref)
            raise ExecutionError(
                f"venue returned HTTP {response.status_code}", client_order_id=cloid
            )
        try:
            body: dict[str, Any] = response.json()
        except ValueError as exc:
            raise ExecutionError(
                "venue returned a non-JSON response", client_order_id=cloid
            ) from exc
        return body

    async def place_order(self, order: StandardOrder) -> OrderResult:
        """Validate, sign and submit one limit order exactly once.

        Args:
            order: The standardized order to place.

        Returns:
            The per-order result: resting, filled or rejected.

        Raises:
            ExecutionRejection: If the order is refused locally before anything
                is signed or sent — an unsupported venue, an off-grid size or
                price, a malformed asset id or an unsupported time-in-force.
            ExecutionError: On transport failure, a non-200 response or a
                top-level ``{"status": "err"}`` payload. The error carries the
                order's cloid when it was assigned.
        """
        wire = convert_order(order)
        action = order_action(wire)
        body = await self._sign_and_post(action, wire.c)
        return _parse_order_response(body, wire.c)

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its exchange order id, exactly once.

        Args:
            venue: Venue the order lives on.
            asset_id: Venue-native instrument string the order was placed on.
            oid: Exchange order id returned when the order was placed; a
                ``str`` is accepted only if it parses as a base-10 integer.

        Returns:
            The cancel result; a missing order is an ``error`` result, not a
            failure, since cancels are idempotent.

        Raises:
            ExecutionError: On validation failure, transport failure, a non-200
                response or a top-level ``{"status": "err"}`` payload.
        """
        if venue != "hyperliquid":
            raise ExecutionError(f"unsupported venue: {venue!r}")
        body = await self._sign_and_post(cancel_action(asset_id, validate_oid(oid)), None)
        return _parse_cancel_response(body, None)

    async def cancel_by_cloid(
        self, venue: ExecutionVenue, asset_id: str, cloid: str
    ) -> CancelResult:
        """Cancel one order by its client order id, exactly once.

        This is the safe recovery path for an ambiguous timed-out place: it
        removes any live order carrying the cloid without resubmitting it. Its
        result does not prove whether the order existed or filled, so a caller
        must still resolve the order status before placing a replacement.

        Args:
            venue: Venue the order lives on.
            asset_id: Venue-native instrument string the order was placed on.
            cloid: Client order id (``0x`` + 32 hex) assigned at placement.

        Returns:
            The cancel result; a missing order is an ``error`` result, not a
            failure, since cancels are idempotent.

        Raises:
            ExecutionError: On validation failure, transport failure, a non-200
                response or a top-level ``{"status": "err"}`` payload. The
                error carries the targeted cloid.
        """
        if venue != "hyperliquid":
            raise ExecutionError(f"unsupported venue: {venue!r}")
        normalized = _validate_cloid(cloid)
        body = await self._sign_and_post(cancel_by_cloid_action(asset_id, normalized), normalized)
        return _parse_cancel_response(body, normalized)

    async def available_balance(self) -> Decimal:
        """Fetch the account-level USDC balance unencumbered for trading.

        One unsigned ``POST /info`` request with ``type``
        ``spotClearinghouseState`` and no nonce or signature: info reads carry
        no action to hash. HIP-4 outcome markets settle against the spot
        wallet, so the gate spends against its USDC entry's ``total`` minus
        its ``hold`` — the balance not reserved by open spot orders. The
        result is never cached; each call re-reads the venue.

        Returns:
            The available spot USDC amount as an exact finite Decimal.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed spotClearinghouseState payload.
        """
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_spot_available(body)

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Fetch the account's held quantity for every requested outcome coin.

        One unsigned ``POST /info`` request with ``type``
        ``spotClearinghouseState`` answers every requested coin at once: the
        spot wallet's ``balances`` list mixes USDC with the outcome tokens the
        account holds. Each requested coin is reported with its ``total``, or
        ``0`` when the body has no entry for it. Entries are matched by numeric
        encoding, so the venue's ``+<encoding>`` form answers the requested
        ``#<encoding>``; nonzero balances are logged with their raw coin and
        total. The result is never cached; each call re-reads the venue.

        Args:
            asset_ids: Outcome coins in their normalized ``#<encoding>`` form.

        Returns:
            Held quantity per requested coin, with ``0`` for a flat position.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed spotClearinghouseState payload.
        """
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_spot_positions(body, asset_ids)

    async def all_positions(self) -> Mapping[str, Decimal]:
        """Fetch every nonzero outcome balance the account holds.

        One unsigned ``POST /info`` request with ``type``
        ``spotClearinghouseState``, the same read :meth:`open_positions` makes,
        but answering the whole spot wallet rather than the requested coins: the
        ``balances`` list mixes USDC with every outcome token the account holds,
        and each nonzero non-USDC entry is reported under its normalized
        ``#<encoding>`` key. The arm gate uses this to refuse an account holding
        an unconfigured outcome, not just a configured one. The result is never
        cached; each call re-reads the venue.

        Returns:
            Held quantity per nonzero outcome coin, keyed ``#<encoding>``; empty
            for a flat account.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed spotClearinghouseState payload,
                including an unreadable nonzero balance.
        """
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_all_spot_positions(body)

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
