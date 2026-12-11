"""Hyperliquid HIP-4 execution: validation, conversion, signing and transport."""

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
    """Hyperliquid order wire (``a,b,p,s,r,t,c``) for signing. Field order is hash-critical."""

    a: int
    b: bool
    p: str
    s: str
    r: bool
    t: HlOrderType
    c: str


def _coin_encoding(coin: object) -> int | None:
    """Parse an outcome coin string into its numeric encoding."""
    if not isinstance(coin, str):
        return None
    raw = coin[1:] if coin.startswith(("+", "#")) else coin
    if not raw.isascii() or not raw.isdigit():
        return None
    return int(raw)


def hl_asset_id(asset_id: str) -> int:
    """Convert a venue-native outcome coin to its Hyperliquid asset id."""
    encoding = _coin_encoding(asset_id)
    if encoding is None:
        raise ExecutionError(f"malformed asset id (expected '#<encoding>'): {asset_id!r}")
    if encoding % 10 not in (0, 1):
        raise ExecutionError(
            f"outcome encoding must end in 0 or 1 (10 * outcome_id + side): {asset_id!r}"
        )
    return OUTCOME_ASSET_OFFSET + encoding


def _decimal_to_wire(value: Decimal) -> str:
    """Render a grid-valid Decimal as a plain wire string."""
    text = format(value.normalize(), "f")
    return "0" if text == "-0" else text


def _validate_cloid(cloid: str) -> str:
    """Validate a client order id and normalize it to lowercase."""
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
    """Generate a fresh 128-bit client order id."""
    return f"0x{secrets.token_hex(16)}"


def validate_oid(oid: int | str) -> int:
    """Validate a venue order id and normalize it to a positive int."""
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
    """Check a size against the HIP-4 grid."""
    if not size.is_finite():
        raise ExecutionError(f"size must be finite: {size}")
    if size <= 0:
        raise ExecutionError(f"size must be > 0: {size}")
    if size != size.to_integral_value():
        raise ExecutionError(f"size must be integral (szDecimals is 0): {size}")


def _validate_price(price: Decimal) -> None:
    """Check a price against the HIP-4 grid."""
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
    """Validate a standardized order against the HIP-4 grid and convert it to a wire order."""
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
    """Wrap one wire order in the exchange's ``order`` action."""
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
    """Build the exchange's ``cancel`` action for one order id."""
    return {"type": "cancel", "cancels": [{"a": hl_asset_id(asset_id), "o": oid}]}


def cancel_by_cloid_action(asset_id: str, cloid: str) -> dict[str, Any]:
    """Build the exchange's ``cancelByCloid`` action for one client order id."""
    return {
        "type": "cancelByCloid",
        "cancels": [{"asset": hl_asset_id(asset_id), "cloid": _validate_cloid(cloid)}],
    }


def _response_oid(raw: object, cloid: str) -> int:
    """Validate an order id read from an exchange response."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ExecutionError(f"unexpected order id in response: {raw!r}", client_order_id=cloid)
    try:
        return validate_oid(raw)
    except ExecutionError as exc:
        raise ExecutionError(str(exc), client_order_id=cloid) from exc


def _response_decimal(raw: object, field: str, cloid: str) -> Decimal:
    """Read one numeric order-response field as an exact finite Decimal."""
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
    """Map one exchange response body onto a single-order result."""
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
    """Map one exchange cancel response body onto a single-cancel result."""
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
    """Parse the account's available spot USDC from a ``spotClearinghouseState`` body."""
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
    """Parse held quantities for the requested outcome coins from a spot body."""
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
    """Parse every nonzero outcome balance in a ``spotClearinghouseState`` body."""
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
    """Transport configuration for :class:`HyperliquidExecutionClient`."""

    base_url: str = EXCHANGE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S


class HyperliquidExecutionClient:
    """Signs and submits HIP-4 orders to the Hyperliquid exchange."""

    def __init__(self, account: LocalAccount, config: HlExecutionConfig | None = None) -> None:
        """Store the signing account and transport config."""
        self._account = account
        self._config = config if config is not None else HlExecutionConfig()
        self._http: httpx.AsyncClient | None = None
        self._last_nonce = 0

    async def __aenter__(self) -> "HyperliquidExecutionClient":
        """Enter the async context, creating the transport on first use."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the transport on context exit."""
        await self.aclose()

    def _transport(self) -> httpx.AsyncClient:
        """Return the long-lived HTTP client, creating it on first use."""
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._config.timeout_s)
        return self._http

    def _next_nonce(self) -> int:
        """Return a strictly monotonic epoch-millisecond nonce."""
        nonce = max(time.time_ns() // 1_000_000, self._last_nonce + 1)
        self._last_nonce = nonce
        return nonce

    async def _sign_and_post(self, action: dict[str, Any], cloid: str | None) -> dict[str, Any]:
        """Assign a nonce, sign one action and POST it exactly once."""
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
        """POST one payload onto the venue, classifying transport failures."""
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
        """Validate, sign and submit one limit order exactly once."""
        wire = convert_order(order)
        action = order_action(wire)
        body = await self._sign_and_post(action, wire.c)
        return _parse_order_response(body, wire.c)

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its exchange order id, exactly once."""
        if venue != "hyperliquid":
            raise ExecutionError(f"unsupported venue: {venue!r}")
        body = await self._sign_and_post(cancel_action(asset_id, validate_oid(oid)), None)
        return _parse_cancel_response(body, None)

    async def cancel_by_cloid(
        self, venue: ExecutionVenue, asset_id: str, cloid: str
    ) -> CancelResult:
        """Cancel one order by cloid, exactly once. Resolve status before replacing."""
        if venue != "hyperliquid":
            raise ExecutionError(f"unsupported venue: {venue!r}")
        normalized = _validate_cloid(cloid)
        body = await self._sign_and_post(cancel_by_cloid_action(asset_id, normalized), normalized)
        return _parse_cancel_response(body, normalized)

    async def available_balance(self) -> Decimal:
        """Fetch the account-level USDC balance unencumbered for trading."""
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_spot_available(body)

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Fetch the account's held quantity for every requested outcome coin."""
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_spot_positions(body, asset_ids)

    async def all_positions(self) -> Mapping[str, Decimal]:
        """Fetch every nonzero outcome balance the account holds."""
        body = await self._post(
            INFO_URL, {"type": "spotClearinghouseState", "user": self._account.address}, None
        )
        return parse_all_spot_positions(body)

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
