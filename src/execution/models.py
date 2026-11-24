"""Venue-agnostic execution models: standardized orders, results and literals.

The execution SDK speaks one order shape regardless of venue. Venue-native
identity lives in ``asset_id`` (the same string as ``Book.asset_id``) and the
venue-specific client converts it to whatever the exchange expects.
"""

from decimal import Decimal
from typing import Literal

from msgspec import Struct

ExecutionVenue = Literal["hyperliquid", "polymarket"]
"""Venues the execution SDK can trade on: Hyperliquid HIP-4 and Polymarket CLOB."""

Direction = Literal["buy", "sell"]
"""Order side, venue-agnostic."""

TimeInForce = Literal["gtc", "ioc", "alo"]
"""Limit time-in-force: good-til-cancelled, immediate-or-cancel, add-liquidity-only."""

OrderKind = Literal["limit"]
"""Supported order types; v1 is limit-only."""

OrderStatus = Literal["resting", "filled", "pending", "error"]
"""Outcome of a single placed order.

``pending`` is venue-accepted-but-not-yet-resting (Polymarket's
``status="delayed"``); Hyperliquid has no such state.
"""

CancelStatus = Literal["success", "error"]
"""Outcome of a single cancel request."""


class StandardOrder(Struct):
    """A venue-agnostic limit order ready for client-side validation and conversion.

    ``asset_id`` is the venue-native instrument string (Hyperliquid outcome coin
    ``#<encoding>``). ``size`` and ``price`` are exact Decimals so the client can
    fail closed rather than silently rounding onto the venue's grid. When
    ``client_order_id`` is omitted the client generates one, so every submission
    is cancellable by cloid even if its transport response is lost.
    """

    venue: ExecutionVenue
    asset_id: str
    direction: Direction
    size: Decimal
    price: Decimal
    order_type: OrderKind = "limit"
    tif: TimeInForce = "gtc"
    reduce_only: bool = False
    client_order_id: str | None = None


class OrderResult(Struct):
    """Outcome of a single placed order, mirrored from the venue's per-order status.

    ``resting``, ``filled`` and ``pending`` carry the exchange order id;
    ``error`` carries the venue's rejection string. ``oid`` is an ``int`` on
    Hyperliquid and a ``0x``-prefixed 64-hex hash ``str`` on Polymarket; each
    client rejects the other's form. ``client_order_id`` echoes the cloid sent
    (or generated), tying the result back to the submission.

    ``absent`` marks the one negative answer a venue can give about an order it
    was asked to describe: the venue has no record of it at all. That is a
    terminal answer, not a read failure, so it is reported as ``status="error"``
    with ``absent=True`` and the evidence named in ``error`` — distinct from a
    malformed body, which still raises. It is only ever evidence *of absence*:
    a caller clearing a hold on it must corroborate with a second witness rather
    than trust the single negative read.

    ``venue_phase`` carries the venue's own raw status text (Polymarket's
    ``live``/``matched``/``delayed``/``LIVE``/…, Hyperliquid's
    ``resting``/``waitingForFill``/``filled``/``canceled``/…), unmapped. It is
    audit data only: no branch reads it, and a client that leaves it ``None``
    simply writes a null.
    """

    status: OrderStatus
    oid: int | str | None = None
    filled_size: Decimal | None = None
    avg_price: Decimal | None = None
    error: str | None = None
    client_order_id: str | None = None
    absent: bool = False
    venue_phase: str | None = None


class CancelResult(Struct):
    """Outcome of a single cancel request.

    ``error`` carries the venue's rejection string (e.g. Hyperliquid's
    ``MissingOrder``), which is idempotent for cancels: a duplicate cancel of an
    already-gone order reports it rather than failing.
    """

    status: CancelStatus
    error: str | None = None
