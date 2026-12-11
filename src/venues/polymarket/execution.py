"""Polymarket CLOB execution: validation, conversion, signing and transport."""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, Literal, cast

import httpx
from eth_account.signers.local import LocalAccount
from eth_utils.address import to_checksum_address
from loguru import logger
from msgspec import Struct

from src.execution.client import ExecutionError, ExecutionRejection
from src.execution.grid import GridError, size_step
from src.execution.models import (
    CancelResult,
    ExecutionVenue,
    OrderResult,
    StandardOrder,
    TimeInForce,
)
from src.venues.polymarket.auth import (
    CLOB_BASE_URL,
    DEFAULT_TIMEOUT_S,
    ApiKeyCreds,
    ClobNotFoundError,
    PolymarketAuth,
    authenticated_request,
    create_or_derive_api_key,
    fetch_balance_allowance,
    parse_balance_allowance,
)
from src.venues.polymarket.positions import DATA_API_BASE_URL, fetch_positions
from src.venues.polymarket.signing import (
    BYTES32_ZERO,
    CHAIN_ID,
    COLLATERAL_DECIMALS,
    EOA_SIGNATURE_TYPE,
    POLY_1271_SIGNATURE_TYPE,
    OrderSide,
    ProtocolVersion,
    UnsignedOrder,
    compute_limit_order_amounts,
    compute_market_order_amounts,
    current_timestamp_ms,
    generate_salt,
    is_v2_position_id,
    parse_position_id,
    resolve_order_exchange_address,
    sign_order,
    validate_price_on_tick_grid,
)

ORDER_PATH: Final = "/order"
"""Authenticated endpoint that creates (POST) or cancels (DELETE) an order."""

ORDER_DATA_PATH: Final = "/data/order"
"""Authenticated endpoint returning one order's current status by order id."""

BOOK_PATH: Final = "/book"
"""Public endpoint returning an asset's tick size, neg-risk flag and book."""

COLLATERAL_ASSET_TYPE: Final = "COLLATERAL"
"""``/balance-allowance`` asset type naming the account's USDC collateral."""

NO_EXPIRATION: Final = 0
"""Expiration sent for every v1 order; the exchange treats ``0`` as no expiry.

A FAK order has no deadline either: it fills what it can immediately and the
exchange cancels the rest, so an expiration of ``0`` keeps ``gtc``/``ioc``
alike on the wire.
"""

PmOrderType = Literal["GTC", "FAK"]
"""Polymarket order types v1 can emit; ALO is GTC plus ``postOnly``."""

_ACCEPTED_STATUSES: Final = frozenset({"live", "matched", "delayed"})
"""CLOB per-order success statuses; anything else is a rejection."""

_TERMINAL_ORDER_STATUSES: Final = frozenset({"CANCELED", "INVALID", "CANCELED_MARKET_RESOLVED"})
"""``/data/order`` statuses that mean the order can no longer fill."""

_ABSENT_ORDER_ERROR: Final[str] = "order record not found"
"""Error text for a recordless ``/data/order`` answer (``null`` or documented 404)."""

_SIGNED_ORDER_LIMIT: Final = 256
"""Submitted orders whose signed amounts are kept for pricing a later resolution."""

_SIGNED_ORDER_TTL_MS: Final = 60 * 60 * 1000
"""Age after which a signed-order record is dropped even if it is non-terminal."""

_FILL_SIZE_TOLERANCE: Final = Decimal("1.01")
"""Allowed excess of a reported fill over the signed share amount, before raising."""

_ORDER_HASH_PATTERN: Final = re.compile(r"0x[0-9a-fA-F]{64}\Z")
"""A CLOB order id: the deterministic ``0x`` + 64-hex order hash."""


class MarketMetadata(Struct):
    """The market fields an order must be validated and signed against."""

    tick_size: Decimal
    neg_risk: bool
    min_order_size: Decimal | None = None


class FixedMetadata(Struct):
    """One configured asset's authoritative tick size and neg-risk flag."""

    asset_id: str
    tick_size: Decimal
    neg_risk: bool


class SignedOrder(Struct):
    """A signed EIP-712 order plus its wire time-in-force controls."""

    order: UnsignedOrder
    signature: str
    order_type: PmOrderType
    post_only: bool


class _SignedOrderRecord(Struct):
    """One submitted order's signed basis, its age and whether it can still fill."""

    signed: SignedOrder
    recorded_ts_ms: int
    terminal: bool = False


class PmExecutionConfig(Struct):
    """Transport configuration for :class:`PolymarketExecutionClient`."""

    base_url: str = CLOB_BASE_URL
    data_api_base_url: str = DATA_API_BASE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S


def validate_asset_id(asset_id: str) -> str:
    """Validate a venue-native asset id and normalize it to decimal."""
    if not asset_id:
        raise ExecutionError(f"asset id must not be empty: {asset_id!r}")
    if not asset_id.isascii() or not asset_id.isdigit():
        raise ExecutionError(f"asset id must be a decimal uint256 string: {asset_id!r}")
    return str(parse_position_id(asset_id))


def validate_oid(oid: int | str) -> str:
    """Validate a CLOB order id and normalize it to lowercase."""
    if not isinstance(oid, str):
        raise ExecutionError(f"expected a 0x order hash: {oid!r}")
    if _ORDER_HASH_PATTERN.fullmatch(oid) is None:
        raise ExecutionError(f"malformed Polymarket order id (expected 0x + 64 hex): {oid!r}")
    return oid.lower()


def _is_grid_rejection(rejection: ExecutionRejection) -> bool:
    """Return whether a local refusal was caused by the price or size grid."""
    return str(rejection).startswith(("price", "size"))


def _validate_size(size: Decimal, tick_size: Decimal) -> None:
    """Check an order size is finite, positive and on the market's share grid."""
    if not size.is_finite():
        raise ExecutionError(f"size must be finite: {size}")
    if size <= 0:
        raise ExecutionError(f"size must be > 0: {size}")
    _require_supported_tick(tick_size)
    step = size_step("polymarket", tick_size)
    if size % step != 0:
        raise ExecutionError(
            f"size {size} is off the market's {step} share grid: it must be a multiple of {step}"
        )


def _validate_price(price: Decimal) -> None:
    """Check an order price is finite and within ``[0, 1]``."""
    if not price.is_finite():
        raise ExecutionError(f"price must be finite: {price}")
    if price < 0 or price > 1:
        raise ExecutionError(f"price must be between 0 and 1: {price}")


def resolve_tif(tif: TimeInForce) -> tuple[PmOrderType, bool]:
    """Map a standard time-in-force onto the CLOB's order type controls."""
    if tif == "gtc":
        return "GTC", False
    if tif == "alo":
        return "GTC", True
    if tif == "ioc":
        return "FAK", False
    raise ExecutionError(f"unsupported time-in-force for Polymarket: {tif!r}")


def resolve_signature_type(account: LocalAccount, wallet: str) -> int:
    """Classify a wallet address as a plain EOA or a Deposit Wallet."""
    if wallet.lower() == account.address.lower():
        return EOA_SIGNATURE_TYPE
    return POLY_1271_SIGNATURE_TYPE


def build_signed_order(
    order: StandardOrder,
    *,
    account: LocalAccount,
    wallet: str,
    tick_size: Decimal,
    neg_risk: bool,
    min_order_size: Decimal | None = None,
) -> SignedOrder:
    """Validate and convert a standardized order into a signed CLOB order."""
    if order.venue != "polymarket":
        raise ExecutionRejection(f"unsupported venue: {order.venue!r}")
    if order.reduce_only:
        raise ExecutionRejection("reduce_only is not supported for Polymarket")
    if min_order_size is not None:
        if not min_order_size.is_finite() or min_order_size <= 0:
            raise ExecutionRejection(f"market minimum order size is invalid: {min_order_size}")
        if order.size < min_order_size:
            raise ExecutionRejection(
                f"size {order.size} is below the market minimum order size {min_order_size}"
            )
    try:
        asset_id = validate_asset_id(order.asset_id)
        _validate_size(order.size, tick_size)
        _validate_price(order.price)
        validate_price_on_tick_grid(order.price, tick_size, "price")
        order_type, post_only = resolve_tif(order.tif)
        side: OrderSide = "BUY" if order.direction == "buy" else "SELL"
        amounts = (
            compute_market_order_amounts if order_type == "FAK" else compute_limit_order_amounts
        )
        maker_amount, taker_amount = amounts(
            price=order.price, size=order.size, side=side, tick_size=tick_size
        )
    except ExecutionError as exc:
        raise ExecutionRejection(str(exc)) from exc
    protocol_version: ProtocolVersion = "3" if is_v2_position_id(asset_id) else "2"
    signature_type = resolve_signature_type(account, wallet)
    unsigned = UnsignedOrder(
        chain_id=CHAIN_ID,
        exchange_address=resolve_order_exchange_address(asset_id, neg_risk=neg_risk),
        expiration=NO_EXPIRATION,
        maker=wallet,
        maker_amount=maker_amount,
        metadata=BYTES32_ZERO,
        salt=generate_salt(),
        side=side,
        signature_type=signature_type,
        signer=wallet,
        taker_amount=taker_amount,
        timestamp=current_timestamp_ms(),
        token_id=asset_id,
        protocol_version=protocol_version,
    )
    return SignedOrder(
        order=unsigned,
        signature=sign_order(account, unsigned),
        order_type=order_type,
        post_only=post_only,
    )


def build_order_payload(signed: SignedOrder, *, owner_api_key: str) -> dict[str, Any]:
    """Build the authenticated ``POST /order`` body for one signed order."""
    order = signed.order
    payload: dict[str, Any] = {
        "deferExec": False,
        "order": {
            "builder": BYTES32_ZERO,
            "expiration": str(order.expiration),
            "maker": order.maker,
            "makerAmount": str(order.maker_amount),
            "metadata": order.metadata,
            "salt": order.salt,
            "side": order.side,
            "signature": signed.signature,
            "signatureType": order.signature_type,
            "signer": order.signer,
            "takerAmount": str(order.taker_amount),
            "timestamp": str(order.timestamp),
            "tokenId": order.token_id,
        },
        "orderType": signed.order_type,
        "owner": owner_api_key,
    }
    if signed.post_only:
        payload["postOnly"] = True
    return payload


def parse_market_metadata(body: object) -> MarketMetadata:
    """Parse a ``GET /book`` body into its tick size, neg-risk flag and minimum size."""
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected book response shape: {body!r}")
    tick_size = _parse_tick_size(body.get("tick_size"))
    neg_risk = body.get("neg_risk")
    if not isinstance(neg_risk, bool):
        raise ExecutionError(f"book neg_risk must be a bool: {neg_risk!r}")
    min_order_size = _parse_order_size(body.get("min_order_size"))
    return MarketMetadata(tick_size=tick_size, neg_risk=neg_risk, min_order_size=min_order_size)


def parse_collateral_balance(body: object) -> Decimal:
    """Parse the account-level USDC balance from a COLLATERAL balance-allowance body."""
    return _usdc_from_base_units(parse_balance_allowance(body).balance)


def _usdc_from_base_units(balance: int) -> Decimal:
    """Scale a COLLATERAL balance from USDC base units into an exact Decimal."""
    if balance < 0:
        raise ExecutionError(f"negative COLLATERAL balance in balance-allowance: {balance}")
    return Decimal(balance).scaleb(-COLLATERAL_DECIMALS)


def _normalize_fixed_metadata(
    assets: Sequence[str], entries: Sequence[FixedMetadata]
) -> dict[str, MarketMetadata]:
    """Validate a configured fixed-metadata map and canonicalize its keys."""
    configured: list[str] = []
    for raw in assets:
        asset_id = validate_asset_id(raw)
        if asset_id not in configured:
            configured.append(asset_id)
    metadata: dict[str, MarketMetadata] = {}
    for entry in entries:
        asset_id = validate_asset_id(entry.asset_id)
        if asset_id not in configured:
            raise ExecutionError(f"fixed polymarket metadata is not a configured asset: {asset_id}")
        if asset_id in metadata:
            raise ExecutionError(
                f"duplicate or conflicting fixed polymarket metadata for asset: {asset_id}"
            )
        if not isinstance(entry.neg_risk, bool):
            raise ExecutionError(f"neg_risk must be a bool: {entry.neg_risk!r}")
        _require_supported_tick(entry.tick_size)
        metadata[asset_id] = MarketMetadata(tick_size=entry.tick_size, neg_risk=entry.neg_risk)
    missing = tuple(asset for asset in configured if asset not in metadata)
    if missing:
        raise ExecutionError(
            f"missing fixed polymarket metadata for {len(missing)} asset(s): {', '.join(missing)}"
        )
    return {asset: metadata[asset] for asset in configured}


def _body_digest(body: object) -> str:
    """Return a short stable digest of a response body for error forensics."""
    encoded = json.dumps(body, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def parse_order_response(body: object, *, side: OrderSide, signed: SignedOrder) -> OrderResult:
    """Map a ``POST /order`` body onto a single-order result."""
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected order response shape: {body!r}")
    data = cast(dict[str, object], body)
    digest = _body_digest(data)
    success = data.get("success")
    order_id = data.get("orderID")
    status = data.get("status")
    error_msg = data.get("errorMsg")
    venue_phase = status if isinstance(status, str) and status else None
    if success is False:
        message = error_msg if isinstance(error_msg, str) and error_msg else "order rejected"
        return OrderResult(status="error", error=message, venue_phase=venue_phase)
    if isinstance(error_msg, str) and error_msg:
        return OrderResult(status="error", error=error_msg, venue_phase=venue_phase)
    if success is not True:
        raise ExecutionError(
            f"ambiguous order response (success={success!r}, body sha256:{digest})"
        )
    if not isinstance(order_id, str) or not order_id:
        raise ExecutionError(f"accepted order response has no orderID (body sha256:{digest})")
    if not isinstance(status, str) or status not in _ACCEPTED_STATUSES:
        raise ExecutionError(
            f"accepted order response has unrecognized status {status!r} (body sha256:{digest})"
        )
    try:
        normalized_oid = validate_oid(order_id)
    except ExecutionError as exc:
        raise ExecutionError(f"{exc} (body sha256:{digest})") from exc
    if status == "live":
        return OrderResult(status="resting", oid=normalized_oid, venue_phase=status)
    filled_size = _filled_size(data, side)
    avg_price, partial_note = _basis_fill(signed, filled_size)
    if status == "delayed":
        return OrderResult(
            status="pending",
            oid=normalized_oid,
            filled_size=filled_size,
            avg_price=avg_price,
            error=partial_note,
            venue_phase=status,
        )
    return OrderResult(
        status="filled",
        oid=normalized_oid,
        filled_size=filled_size,
        avg_price=avg_price,
        error=partial_note,
        venue_phase=status,
    )


def parse_order_status(body: object, *, signed: SignedOrder | None = None) -> OrderResult:
    """Map a ``GET /data/order/{orderID}`` body onto a per-order result."""
    if body is None:
        return OrderResult(status="error", absent=True, error=_ABSENT_ORDER_ERROR)
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected order status shape: {body!r}")
    data = cast(dict[str, object], body)
    raw_status = data.get("status")
    if not isinstance(raw_status, str) or not raw_status:
        raise ExecutionError(f"order status is missing or malformed: {raw_status!r}")
    status = raw_status.upper()
    oid = data.get("id")
    oid_text = oid if isinstance(oid, str) and oid else None
    matched = _validated_matched(_order_decimal(data, "size_matched"), signed)
    if status == "LIVE":
        return OrderResult(
            status="resting", oid=oid_text, filled_size=matched, venue_phase=raw_status
        )
    if status == "MATCHED":
        if matched is None or matched <= 0:
            raise ExecutionError(f"MATCHED order status has no positive size_matched: {matched!r}")
        avg_price, partial_note = _resolved_basis(signed, matched)
        return OrderResult(
            status="filled",
            oid=oid_text,
            filled_size=matched,
            avg_price=avg_price,
            error=partial_note,
            venue_phase=raw_status,
        )
    if status in _TERMINAL_ORDER_STATUSES:
        if matched is None:
            raise ExecutionError(
                f"{raw_status} order status has no readable size_matched; the fill cannot be proven"
            )
        if matched > 0:
            avg_price, partial_note = _resolved_basis(signed, matched)
            return OrderResult(
                status="filled",
                oid=oid_text,
                filled_size=matched,
                avg_price=avg_price,
                error=partial_note,
                venue_phase=raw_status,
            )
        return OrderResult(
            status="error",
            oid=oid_text,
            filled_size=Decimal(0),
            error=raw_status,
            venue_phase=raw_status,
        )
    raise ExecutionError(f"unrecognized order status: {raw_status!r}")


def _validated_matched(matched: Decimal | None, signed: SignedOrder | None) -> Decimal | None:
    """Reject a negative or implausibly large venue-reported matched size."""
    if matched is None:
        return None
    if matched < 0:
        raise ExecutionError(f"size_matched must not be negative: {matched}")
    if signed is not None:
        shares = _signed_shares(signed)
        bound = shares * _FILL_SIZE_TOLERANCE + Decimal("1e-9")
        if matched > bound:
            raise ExecutionError(
                f"size_matched {matched} exceeds signed shares {shares}"
                f" beyond the {bound} sanity bound"
            )
    return matched


def _resolved_basis(
    signed: SignedOrder | None, matched: Decimal | None
) -> tuple[Decimal | None, str | None]:
    """Derive a resolved fill's average price from the order's signed amounts."""
    if signed is None:
        return None, None
    return _basis_fill(signed, matched)


def _order_decimal(body: Mapping[str, object], key: str) -> Decimal | None:
    """Read one optional decimal string field from an order-status body."""
    raw = body.get(key)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = Decimal(raw)
    except (ValueError, ArithmeticError):
        return None
    return value if value.is_finite() else None


def build_cancel_payload(oid: str) -> dict[str, str]:
    """Build the authenticated ``DELETE /order`` body for one order id."""
    return {"orderID": oid}


def parse_cancel_response(body: object, *, oid: str) -> CancelResult:
    """Map a ``DELETE /order`` body onto a single-cancel result."""
    normalized = validate_oid(oid)
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected cancel response shape: {body!r}")
    canceled = body.get("canceled")
    not_canceled = body.get("not_canceled")
    if not isinstance(canceled, list) or not isinstance(not_canceled, dict):
        raise ExecutionError(f"unexpected cancel response shape: {body!r}")
    if any(isinstance(item, str) and item.lower() == normalized for item in canceled):
        return CancelResult(status="success")
    for raw_oid, message in not_canceled.items():
        if isinstance(raw_oid, str) and raw_oid.lower() == normalized:
            return CancelResult(status="error", error=str(message))
    raise ExecutionError(f"cancel response did not mention order id {normalized}")


def _parse_tick_size(raw: object) -> Decimal:
    if isinstance(raw, bool):
        raise ExecutionError(f"book tick_size must be numeric: {raw!r}")
    if isinstance(raw, str):
        try:
            tick_size = Decimal(raw)
        except (ValueError, ArithmeticError) as exc:
            raise ExecutionError(f"book tick_size is not a number: {raw!r}") from exc
    elif isinstance(raw, int | float):
        tick_size = Decimal(str(raw))
    else:
        raise ExecutionError(f"book tick_size must be numeric: {raw!r}")
    _require_supported_tick(tick_size)
    return tick_size


def _parse_order_size(raw: object) -> Decimal | None:
    """Parse the optional ``min_order_size`` field from a ``GET /book`` body."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ExecutionError(f"book min_order_size must be numeric: {raw!r}")
    if isinstance(raw, str):
        try:
            min_order_size = Decimal(raw)
        except (ValueError, ArithmeticError) as exc:
            raise ExecutionError(f"book min_order_size is not a number: {raw!r}") from exc
    elif isinstance(raw, int | float):
        min_order_size = Decimal(str(raw))
    else:
        raise ExecutionError(f"book min_order_size must be numeric: {raw!r}")
    if not min_order_size.is_finite() or min_order_size <= 0:
        raise ExecutionError(f"book min_order_size must be positive and finite: {raw!r}")
    return min_order_size


def _require_supported_tick(tick_size: Decimal) -> None:
    """Refuse a tick size the venue size grid has no step for."""
    try:
        size_step("polymarket", tick_size)
    except GridError as exc:
        raise ExecutionError(str(exc)) from exc


def _filled_size(body: Mapping[str, object], side: OrderSide) -> Decimal | None:
    raw = body.get("takingAmount") if side == "BUY" else body.get("makingAmount")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return Decimal(raw) / (Decimal(10) ** COLLATERAL_DECIMALS)
    except (ValueError, ArithmeticError):
        return None


def _signed_cash(signed: SignedOrder) -> Decimal:
    """Return the collateral a signed order commits, in USDC."""
    order = signed.order
    amount = order.maker_amount if order.side == "BUY" else order.taker_amount
    return Decimal(amount).scaleb(-COLLATERAL_DECIMALS)


def _signed_shares(signed: SignedOrder) -> Decimal:
    """Return the share quantity a signed order commits."""
    order = signed.order
    amount = order.taker_amount if order.side == "BUY" else order.maker_amount
    return Decimal(amount).scaleb(-COLLATERAL_DECIMALS)


def _basis_fill(
    signed: SignedOrder, filled_size: Decimal | None
) -> tuple[Decimal | None, str | None]:
    """Derive a fill's average price from the amounts the order was signed for."""
    if filled_size is None or filled_size <= 0:
        return None, None
    cash = _signed_cash(signed)
    shares = _signed_shares(signed)
    if filled_size >= shares:
        return cash / filled_size, None
    note = (
        f"partial fill {filled_size} of {shares} shares: basis is the full signed {cash} USDC bound"
    )
    return cash / filled_size, note


class PolymarketExecutionClient:
    """Signs and submits CLOB limit orders against a Deposit Wallet."""

    def __init__(
        self,
        account: LocalAccount,
        wallet: str,
        credentials: ApiKeyCreds | None = None,
        config: PmExecutionConfig | None = None,
    ) -> None:
        """Store the signing account, Deposit Wallet and transport config."""
        self._account = account
        self._wallet = to_checksum_address(wallet)
        self._credentials = credentials
        self._config = config if config is not None else PmExecutionConfig()
        self._http: httpx.AsyncClient | None = None
        self._metadata_cache: dict[str, MarketMetadata] = {}
        self._metadata_locks: dict[str, asyncio.Lock] = {}
        self._observed_ticks: dict[str, Decimal] = {}
        self._signed_orders: dict[str, _SignedOrderRecord] = {}

    async def __aenter__(self) -> "PolymarketExecutionClient":
        """Enter the async context, creating the transport on first use."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the transport on context exit."""
        await self.aclose()

    def preload_metadata(
        self, assets: Sequence[str], entries: Sequence[FixedMetadata]
    ) -> dict[str, MarketMetadata]:
        """Seed the per-asset metadata cache with the configured fixed values. Before signals."""
        cache = _normalize_fixed_metadata(assets, entries)
        self._metadata_cache.update(cache)
        return dict(self._metadata_cache)

    def _transport(self) -> httpx.AsyncClient:
        """Return the long-lived HTTP client, creating it on first use."""
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._config.timeout_s)
        return self._http

    def _metadata_lock(self, token_id: str) -> asyncio.Lock:
        """Return the per-asset lock that serializes metadata reads and updates."""
        lock = self._metadata_locks.get(token_id)
        if lock is None:
            lock = asyncio.Lock()
            self._metadata_locks[token_id] = lock
        return lock

    async def _ensure_credentials(self) -> ApiKeyCreds:
        """Return the L2 credentials, deriving them once on first use."""
        if self._credentials is None:
            self._credentials = await create_or_derive_api_key(
                self._transport(), self._account, base_url=self._config.base_url
            )
        return self._credentials

    async def _fetch_market_metadata(self, asset_id: str) -> MarketMetadata:
        """Read an asset's tick size and neg-risk flag from ``GET /book``."""
        token_id = validate_asset_id(asset_id)
        try:
            response = await self._transport().get(
                self._config.base_url + BOOK_PATH,
                params={"token_id": token_id},
                timeout=self._config.timeout_s,
            )
        except httpx.HTTPError as exc:
            logger.warning("CLOB book request failed for {}: {}", token_id, exc)
            raise ExecutionError(f"CLOB transport failure: {exc}") from exc
        if response.status_code != 200:
            raise ExecutionError(f"CLOB returned HTTP {response.status_code} for {BOOK_PATH}")
        try:
            body: object = response.json()
        except ValueError as exc:
            raise ExecutionError(f"CLOB returned a non-JSON response for {BOOK_PATH}") from exc
        return parse_market_metadata(body)

    async def _resolve_market_metadata(
        self,
        asset_id: str,
        *,
        tick_size: Decimal | None,
        neg_risk: bool | None,
    ) -> MarketMetadata:
        """Resolve and cache an asset's tick size and neg-risk flag."""
        token_id = validate_asset_id(asset_id)
        if tick_size is not None:
            _require_supported_tick(tick_size)
        if neg_risk is not None and not isinstance(neg_risk, bool):
            raise ExecutionError(f"neg_risk must be a bool: {neg_risk!r}")

        async with self._metadata_lock(token_id):
            cached = self._metadata_cache.get(token_id)
            observed_tick = self._observed_ticks.pop(token_id, None)
            resolved_tick = tick_size
            resolved_neg_risk = neg_risk
            min_order_size = cached.min_order_size if cached is not None else None
            if resolved_tick is None:
                resolved_tick = observed_tick
            if cached is not None:
                if resolved_tick is None:
                    resolved_tick = cached.tick_size
                if resolved_neg_risk is None:
                    resolved_neg_risk = cached.neg_risk

            if resolved_tick is None or resolved_neg_risk is None:
                fetched = await self._fetch_market_metadata(token_id)
                if resolved_tick is None:
                    resolved_tick = fetched.tick_size
                if resolved_neg_risk is None:
                    resolved_neg_risk = fetched.neg_risk
                if fetched.min_order_size is not None:
                    min_order_size = fetched.min_order_size

            if resolved_tick is None or resolved_neg_risk is None:
                raise ExecutionError(f"market metadata is incomplete for {token_id}")

            metadata = MarketMetadata(
                tick_size=resolved_tick,
                neg_risk=resolved_neg_risk,
                min_order_size=min_order_size,
            )
            self._metadata_cache[token_id] = metadata
            return metadata

    async def _refresh_market_metadata(
        self, asset_id: str, rejection: ExecutionRejection
    ) -> ExecutionRejection:
        """Re-read one asset's market metadata after a local grid rejection."""
        token_id = validate_asset_id(asset_id)
        try:
            fresh = await self._fetch_market_metadata(token_id)
        except ExecutionError as exc:
            return ExecutionRejection(f"{rejection}; market metadata refresh failed: {exc}")
        cached = self._metadata_cache.get(token_id)
        self._metadata_cache[token_id] = fresh
        logger.warning(
            "polymarket grid rejection for {} refreshed the market metadata"
            " (tick {} -> {}, neg_risk {} -> {})",
            token_id,
            None if cached is None else cached.tick_size,
            fresh.tick_size,
            None if cached is None else cached.neg_risk,
            fresh.neg_risk,
        )
        return ExecutionRejection(
            f"{rejection}; market metadata refreshed for {token_id}:"
            f" tick size is now {fresh.tick_size}, neg_risk {fresh.neg_risk}"
        )

    async def apply_tick_size_change(self, asset_id: str, tick_size: Decimal) -> None:
        """Record a venue ``tick_size_change`` event in the per-asset cache."""
        token_id = validate_asset_id(asset_id)
        _require_supported_tick(tick_size)
        async with self._metadata_lock(token_id):
            cached = self._metadata_cache.get(token_id)
            if cached is None:
                logger.warning(
                    "polymarket tick_size_change for {} before metadata is cached;"
                    " recording tick {} for the next resolution",
                    token_id,
                    tick_size,
                )
                self._observed_ticks[token_id] = tick_size
                return
            self._metadata_cache[token_id] = MarketMetadata(
                tick_size=tick_size,
                neg_risk=cached.neg_risk,
                min_order_size=cached.min_order_size,
            )
            logger.warning(
                "polymarket tick size for {} updated {} -> {}",
                token_id,
                cached.tick_size,
                tick_size,
            )

    async def verify_market_metadata(
        self, asset_id: str, tick_size: Decimal, neg_risk: bool
    ) -> None:
        """Check configured market metadata against one authoritative ``GET /book``."""
        token_id = validate_asset_id(asset_id)
        _require_supported_tick(tick_size)
        if not isinstance(neg_risk, bool):
            raise ExecutionError(f"neg_risk must be a bool: {neg_risk!r}")
        fresh = await self._fetch_market_metadata(token_id)
        mismatches: list[str] = []
        if fresh.tick_size != tick_size:
            mismatches.append(
                f"tick_size configured {tick_size} but the venue reports {fresh.tick_size}"
            )
        if fresh.neg_risk != neg_risk:
            mismatches.append(
                f"neg_risk configured {neg_risk} but the venue reports {fresh.neg_risk}"
            )
        if mismatches:
            raise ExecutionError(
                f"polymarket metadata for {token_id} disagrees with the venue: "
                + "; ".join(mismatches)
            )

    async def build_order(
        self,
        order: StandardOrder,
        *,
        tick_size: Decimal | None = None,
        neg_risk: bool | None = None,
    ) -> SignedOrder:
        """Validate, price against the market grid and sign one order."""
        if order.venue != "polymarket":
            raise ExecutionRejection(f"unsupported venue: {order.venue!r}")
        metadata = await self._resolve_market_metadata(
            order.asset_id, tick_size=tick_size, neg_risk=neg_risk
        )
        return build_signed_order(
            order,
            account=self._account,
            wallet=self._wallet,
            tick_size=metadata.tick_size,
            neg_risk=metadata.neg_risk,
            min_order_size=metadata.min_order_size,
        )

    async def place_order(
        self,
        order: StandardOrder,
        *,
        tick_size: Decimal | None = None,
        neg_risk: bool | None = None,
    ) -> OrderResult:
        """Validate, sign and submit one limit order exactly once."""
        try:
            signed = await self.build_order(order, tick_size=tick_size, neg_risk=neg_risk)
            credentials = await self._ensure_credentials()
            auth = PolymarketAuth(self._account, credentials)
            payload = build_order_payload(signed, owner_api_key=credentials.key)
        except ExecutionRejection as exc:
            if tick_size is not None or neg_risk is not None or not _is_grid_rejection(exc):
                raise
            raise await self._refresh_market_metadata(order.asset_id, exc) from exc
        except (ExecutionError, ValueError, ArithmeticError) as exc:
            logger.warning("polymarket order refused before transmission: {}", exc)
            raise ExecutionRejection(str(exc)) from exc
        body = await authenticated_request(
            self._transport(),
            auth,
            "POST",
            ORDER_PATH,
            json_body=payload,
            base_url=self._config.base_url,
            timeout_s=self._config.timeout_s,
        )
        result = parse_order_response(body, side=signed.order.side, signed=signed)
        if isinstance(result.oid, str):
            self._remember_signed(result.oid, signed)
            if result.status in {"filled", "error"}:
                self._mark_signed_terminal(result.oid)
        return result

    def _remember_signed(self, oid: str, signed: SignedOrder) -> None:
        """Keep one submitted order's signed amounts so resolution can price it."""
        now_ms = time.monotonic_ns() // 1_000_000
        expired = [
            key
            for key, record in self._signed_orders.items()
            if now_ms - record.recorded_ts_ms >= _SIGNED_ORDER_TTL_MS
        ]
        for key in expired:
            del self._signed_orders[key]
        if len(self._signed_orders) >= _SIGNED_ORDER_LIMIT:
            terminal = [key for key, record in self._signed_orders.items() if record.terminal]
            candidates = terminal or list(self._signed_orders)
            oldest = min(candidates, key=lambda key: self._signed_orders[key].recorded_ts_ms)
            del self._signed_orders[oldest]
        self._signed_orders[oid] = _SignedOrderRecord(signed=signed, recorded_ts_ms=now_ms)

    def _mark_signed_terminal(self, oid: str) -> None:
        """Mark a submitted order's signed basis as no longer needed for a fill."""
        record = self._signed_orders.get(oid)
        if record is not None and not record.terminal:
            self._signed_orders[oid] = _SignedOrderRecord(
                signed=record.signed,
                recorded_ts_ms=record.recorded_ts_ms,
                terminal=True,
            )

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its CLOB order hash, exactly once."""
        if venue != "polymarket":
            raise ExecutionRejection(f"unsupported venue: {venue!r}")
        try:
            normalized = validate_oid(oid)
            credentials = await self._ensure_credentials()
            auth = PolymarketAuth(self._account, credentials)
        except ExecutionError as exc:
            raise ExecutionRejection(str(exc)) from exc
        body = await authenticated_request(
            self._transport(),
            auth,
            "DELETE",
            ORDER_PATH,
            json_body=build_cancel_payload(normalized),
            base_url=self._config.base_url,
            timeout_s=self._config.timeout_s,
        )
        result = parse_cancel_response(body, oid=normalized)
        if result.status == "success":
            self._mark_signed_terminal(normalized)
        return result

    async def resolve_order(self, oid: str) -> OrderResult:
        """Read one submitted order's current CLOB status by its order hash."""
        normalized = validate_oid(oid)
        credentials = await self._ensure_credentials()
        auth = PolymarketAuth(self._account, credentials)
        record = self._signed_orders.get(normalized)
        try:
            body = await authenticated_request(
                self._transport(),
                auth,
                "GET",
                f"{ORDER_DATA_PATH}/{normalized}",
                base_url=self._config.base_url,
                timeout_s=self._config.timeout_s,
            )
        except ClobNotFoundError:
            self._mark_signed_terminal(normalized)
            return OrderResult(status="error", absent=True, error=_ABSENT_ORDER_ERROR)
        result = parse_order_status(body, signed=None if record is None else record.signed)
        if result.status in {"filled", "error"}:
            self._mark_signed_terminal(normalized)
        return result

    async def available_balance(self) -> Decimal:
        """Fetch the account-level USDC balance unencumbered for trading."""
        credentials = await self._ensure_credentials()
        auth = PolymarketAuth(self._account, credentials)
        allowance = await fetch_balance_allowance(
            self._transport(),
            auth,
            asset_type=COLLATERAL_ASSET_TYPE,
            signature_type=resolve_signature_type(self._account, self._wallet),
            base_url=self._config.base_url,
            timeout_s=self._config.timeout_s,
        )
        return _usdc_from_base_units(allowance.balance)

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Fetch the account's held quantity for every requested conditional token."""
        resolved = [(asset_id, validate_asset_id(asset_id)) for asset_id in asset_ids]
        if not resolved:
            return {}
        held = await fetch_positions(
            self._transport(),
            self._wallet.lower(),
            base_url=self._config.data_api_base_url,
            timeout_s=self._config.timeout_s,
        )
        return {asset_id: held.get(token_id, Decimal(0)) for asset_id, token_id in resolved}

    async def all_positions(self) -> Mapping[str, Decimal]:
        """Fetch every open position the profile Data API reports for the wallet."""
        return await fetch_positions(
            self._transport(),
            self._wallet.lower(),
            base_url=self._config.data_api_base_url,
            timeout_s=self._config.timeout_s,
        )

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
