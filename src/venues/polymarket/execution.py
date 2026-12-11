"""Polymarket CLOB execution: validation, conversion, signing and transport.

This module turns a venue-agnostic :class:`StandardOrder` into the CLOB's signed
order wire and POSTs it exactly once. The market's ``tick_size`` and ``neg_risk``
flag may be supplied by the caller, are cached per asset without expiry, and
fall back to the public ``GET /book`` endpoint only when either value has not
been supplied or cached. The tick grid cannot be inferred from the asset id
alone and the EIP-712 ``verifyingContract`` (standard vs neg-risk exchange, or
the v3 exchange for v2 position ids) depends on the neg-risk flag.

The signing primitives live in :mod:`src.venues.polymarket.signing` and the L2
auth in :mod:`src.venues.polymarket.auth`. :class:`PolymarketExecutionClient`
owns one lazily created long-lived ``httpx.AsyncClient`` and derives its L2
credentials once, on first authenticated use. Exactly one POST is issued per
call and nothing is ever retried. Every step before the POST — metadata
resolution, credential derivation, payload construction and signing — is inside
the rejection boundary, so a local refusal or a connection/setup failure surfaces
as :class:`~src.execution.client.ExecutionRejection`, which proves nothing
reached the CLOB and no share can exist. Only the POST and the reading of its
reply may raise :class:`~src.execution.client.ExecutionError`, whose outcome is
ambiguous; a 4xx refusal of the POST itself is a rejection because the venue
definitively refused the request. Nothing is ever silently resubmitted. v1 is
limit-only and mainnet only: ``gtc`` is GTC, ``alo`` is GTC plus post-only, and
the common ``ioc`` maps to the CLOB's fill-or-kill ``FAK``, whose unfilled
quantity the exchange cancels itself. FAK is a POST-body control only — the
signed EIP-712 order carries no time-in-force — and the wire ``expiration``
stays ``0``, so no deadline is added to an immediate-or-cancel order.

Live runs do not discover metadata. :meth:`PolymarketExecutionClient.preload_metadata`
seeds the per-asset cache from the operator's one fixed ``tick_size``/``neg_risk``
per configured asset, so an order is never signed against a cold-start
``GET /book`` read. The cache has two refresh paths: an order refused locally by
the price or size grid triggers a single ``GET /book`` read for that asset, so a
market that re-ticked becomes actionable instead of refusing every later order
against a stale grid; and :meth:`PolymarketExecutionClient.apply_tick_size_change`
applies a venue ``tick_size_change`` event to the same per-asset cache without a
read. :meth:`PolymarketExecutionClient.verify_market_metadata` is the separate
arm-time check that refuses configured metadata the venue contradicts.

The same transport serves two account reads. The signed L2
``/balance-allowance`` read backs
:meth:`PolymarketExecutionClient.available_balance`, the Deposit Wallet's USDC
balance — the balance duty
:class:`~src.execution.client.ExecutionClient` puts on every client. Held
inventory is the public profile Data API's keyset-paginated ``GET /v2/positions``
read by :meth:`PolymarketExecutionClient.open_positions` and
:meth:`PolymarketExecutionClient.all_positions` through
:mod:`src.venues.polymarket.positions`; the latter returns the whole open book
rather than the requested tokens, with the endpoint's dust floor and
archived-market exclusion disabled so a small or archived holding stays visible.

A third signed read, ``GET /data/order/{orderID}``, backs
:meth:`PolymarketExecutionClient.resolve_order`, the optional
:class:`~src.execution.client.OrderResolvable` capability. It is the
authoritative answer for an order whose submission reply was ``delayed``: the
reply's amounts may echo the request, while this read reports the CLOB's own
matched size. The CLOB answers that read with a literal ``null`` body or the
documented ``404 Order not found`` when it holds no record of the order id, so a
recordless answer is parsed as an explicitly *absent*
:class:`~src.execution.models.OrderResult` rather than a failed read: absence is
terminal, and only the caller — with a second witness — may act on it.

A fill's average price never comes from an amount ratio the venue reports: both
the submission reply and the order-status read carry the *limit* price, while a
fill-or-kill buy spends its signed collateral at whatever price the book matched
and therefore gets a different share count. The basis is the collateral the order
was signed for over the venue's filled size, so a price-improved fill is recorded
at what it actually cost. The client keeps each submitted order's signed amounts
by order id for exactly that reason, and a matched size below the signed share
count is reported with the whole signed amount as a conservative bound.
"""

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
    """One configured asset's authoritative tick size and neg-risk flag.

    The operator declares exactly one ``tick_size``/``neg_risk`` pair per
    configured asset and that declaration seeds the cache before the client is
    armed, so it is authoritative for both price-grid validation and the EIP-712
    verifying contract. :func:`_normalize_fixed_metadata` turns these into a
    complete, canonical cache. Two later paths update the cache:
    :meth:`PolymarketExecutionClient._refresh_market_metadata` after a price or
    size grid rejection, and :meth:`PolymarketExecutionClient.apply_tick_size_change`
    for a venue ``tick_size_change`` event.
    """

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
    """Transport configuration for :class:`PolymarketExecutionClient`.

    Mainnet is the only environment in v1; the defaults are the fixed CLOB base
    URL, the public profile Data API base URL and the 10 second per-call timeout.
    """

    base_url: str = CLOB_BASE_URL
    data_api_base_url: str = DATA_API_BASE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S


def validate_asset_id(asset_id: str) -> str:
    """Validate a venue-native asset id and normalize it to decimal.

    The CLOB identifies an ERC-1155 position by its uint256 id written as a
    plain decimal digit string. Anything else — empty, hex/binary/octal,
    signed, whitespace-padded or non-ASCII — is rejected.

    Args:
        asset_id: ERC-1155 position id as a decimal digit string.

    Returns:
        The position id as a plain decimal string, as the CLOB expects.

    Raises:
        ExecutionError: If the id is empty, not a decimal digit string or
            outside uint256 range.
    """
    if not asset_id:
        raise ExecutionError(f"asset id must not be empty: {asset_id!r}")
    if not asset_id.isascii() or not asset_id.isdigit():
        raise ExecutionError(f"asset id must be a decimal uint256 string: {asset_id!r}")
    return str(parse_position_id(asset_id))


def validate_oid(oid: int | str) -> str:
    """Validate a CLOB order id and normalize it to lowercase.

    Polymarket order ids are deterministic ``0x`` + 64-hex order hashes, not
    integers, so an ``int`` (a Hyperliquid order id) is rejected rather than
    coerced. This is the venue's own guard against being handed another venue's
    order id.

    Args:
        oid: Candidate order id, from an ``OrderResult`` or an operator.

    Returns:
        The order id as a lowercase ``0x`` + 64-hex string.

    Raises:
        ExecutionError: If the id is not a ``0x`` + 64-hex string.
    """
    if not isinstance(oid, str):
        raise ExecutionError(f"expected a 0x order hash: {oid!r}")
    if _ORDER_HASH_PATTERN.fullmatch(oid) is None:
        raise ExecutionError(f"malformed Polymarket order id (expected 0x + 64 hex): {oid!r}")
    return oid.lower()


def _is_grid_rejection(rejection: ExecutionRejection) -> bool:
    """Return whether a local refusal was caused by the price or size grid.

    The grid validators are the only ones that prefix their message with the
    field they refused, so the client can tell a stale-metadata refusal — the one
    a ``GET /book`` refresh can make actionable — from a malformed id, a
    reduce-only request or an unsupported time-in-force.

    Args:
        rejection: The refusal raised while signing.

    Returns:
        True when the refusal names the price or the size grid.
    """
    return str(rejection).startswith(("price", "size"))


def _validate_size(size: Decimal, tick_size: Decimal) -> None:
    """Check an order size is finite, positive and on the market's share grid.

    The share grid is the size step the market's tick implies (0.01 for every
    configured market). A size off that grid cannot be signed exactly — the CLOB
    would either refuse it or match a quantity the caller never asked for — so it
    is rejected here rather than silently floored: the caller's request and the
    venue's order must describe the same size.

    Args:
        size: Candidate order size.
        tick_size: Market minimum tick size the share grid is derived from.

    Raises:
        ExecutionError: If the size is not finite, not > 0, or not a multiple of
            the market's share grid.
    """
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
    """Check an order price is finite and within ``[0, 1]``.

    The market's own tick decides how many decimal places are allowed, so that
    check is left to :func:`validate_price_on_tick_grid` and no fixed cap is
    applied here: 0.0025 and 0.0001 tick markets carry four decimals.

    Args:
        price: Candidate limit price.

    Raises:
        ExecutionError: If the price is not finite or outside ``[0, 1]``.
    """
    if not price.is_finite():
        raise ExecutionError(f"price must be finite: {price}")
    if price < 0 or price > 1:
        raise ExecutionError(f"price must be between 0 and 1: {price}")


def resolve_tif(tif: TimeInForce) -> tuple[PmOrderType, bool]:
    """Map a standard time-in-force onto the CLOB's order type controls.

    ``gtc`` maps to GTC; ``alo`` maps to GTC plus ``postOnly``; ``ioc`` maps to
    FAK, the CLOB's fill-or-kill order, which the exchange matches
    immediately and cancels the unfilled quantity of. ``postOnly`` is supported
    for GTC and GTD only, so a FAK order never carries it. Anything else is
    rejected rather than approximated.

    Args:
        tif: Standard time-in-force.

    Returns:
        The wire ``orderType`` and whether the order is post-only.

    Raises:
        ExecutionError: If the time-in-force has no Polymarket mapping.
    """
    if tif == "gtc":
        return "GTC", False
    if tif == "alo":
        return "GTC", True
    if tif == "ioc":
        return "FAK", False
    raise ExecutionError(f"unsupported time-in-force for Polymarket: {tif!r}")


def resolve_signature_type(account: LocalAccount, wallet: str) -> int:
    """Classify a wallet address as a plain EOA or a Deposit Wallet.

    A wallet equal to the signing EOA is a plain EOA order (``signatureType``
    ``0``); any other wallet is treated as a Deposit Wallet (``signatureType``
    ``3``) whose owner EOA signs the nested ``TypedDataSign``. This mirrors the
    upstream ``classify_account`` for the two wallet types v1 supports.

    Args:
        account: Owner EOA that signs the order.
        wallet: Wallet address used as maker and signer.

    Returns:
        ``0`` for an EOA wallet, otherwise ``3``.
    """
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
    """Validate and convert a standardized order into a signed CLOB order.

    Validation fails closed: an off-grid price, a size ≤ 0 or off the market's
    share grid, a size below the market's ``min_order_size``, a price outside
    ``[0, 1]`` or off the market's tick grid, a reduce-only request (the CLOB has
    no such field) or an unsupported time-in-force is rejected rather than
    silently adjusted. Every refusal here happens while the order is being
    signed, so it raises :class:`~src.execution.client.ExecutionRejection`: the
    CLOB never saw the request and no share can exist.

    The signed amount contract follows the resolved order type. A resting order
    (GTC) uses the limit-order contract: the share size is floored onto the
    tick's size grid and the collateral is derived from it on the tick's amount
    grid. A FAK uses the market-order contract: the CLOB spends a signed USDC
    budget on a BUY and takes the signed shares on a SELL, and it signs the
    collateral side at no more than two decimals. Signing a FAK on the
    limit-order contract signs a 4-decimal collateral at a 0.01 tick, which the
    CLOB refuses as ``invalid amounts``. A FAK therefore signs a floored
    2-decimal USDC budget for a BUY (the budget can never exceed the plan) and
    the floored 4-decimal share count for a SELL; the FAK time-in-force still
    cancels whatever does not match immediately, and the fill basis, the
    completion quantization and the dust tolerance absorb the sub-cent trim.

    Args:
        order: The standardized limit order.
        account: Owner EOA that signs the order (nested ``TypedDataSign`` for a
            Deposit Wallet, the plain ``Order`` for an EOA wallet).
        wallet: Wallet address used as maker and signer; equal to the EOA for a
            plain EOA order, otherwise the Deposit Wallet.
        tick_size: Resolved market minimum tick size.
        neg_risk: Resolved market neg-risk flag.
        min_order_size: Resolved market minimum order size in shares, or ``None``
            when the venue answer did not carry one.

    Returns:
        The signed order with its wire order type and post-only flag.

    Raises:
        ExecutionRejection: If the venue is unsupported or any constraint is
            broken before transmission.
    """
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
    """Build the authenticated ``POST /order`` body for one signed order.

    Keys mirror the exchange's ``SendOrder`` shape; ``postOnly`` is only present
    when the order is post-only. ``owner`` is the L2 API key that owns the order.

    Args:
        signed: The signed order to submit.
        owner_api_key: L2 API key sent as ``owner``.

    Returns:
        The JSON-serializable request payload.
    """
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
    """Parse a ``GET /book`` body into its tick size, neg-risk flag and minimum size.

    ``min_order_size`` is documented as a decimal string and carried in the
    metadata when present. It stays optional because a fixed-metadata declaration
    need not repeat it and an older body may omit it; when it is present a size
    below it is refused locally before signing.

    Args:
        body: Decoded ``/book`` response body.

    Returns:
        The market's tick size, neg-risk flag and minimum order size.

    Raises:
        ExecutionError: If the body is malformed, the tick is unsupported or the
            minimum order size is not a positive finite decimal.
    """
    if not isinstance(body, dict):
        raise ExecutionError(f"unexpected book response shape: {body!r}")
    tick_size = _parse_tick_size(body.get("tick_size"))
    neg_risk = body.get("neg_risk")
    if not isinstance(neg_risk, bool):
        raise ExecutionError(f"book neg_risk must be a bool: {neg_risk!r}")
    min_order_size = _parse_order_size(body.get("min_order_size"))
    return MarketMetadata(tick_size=tick_size, neg_risk=neg_risk, min_order_size=min_order_size)


def parse_collateral_balance(body: object) -> Decimal:
    """Parse the account-level USDC balance from a COLLATERAL balance-allowance body.

    The parsed value is the account-level USDC unencumbered for trading: the
    venue's own answer to "how much can this wallet still spend", read from the
    wallet the signed orders spend from (the Deposit Wallet, wallet type 3).
    The CLOB reports the balance in USDC base units, so it is scaled down by
    USDC's 6 decimals into the value a balance gate compares against. Parsing
    fails closed — a body without a well-formed balance, or a negative one, is
    rejected rather than defaulted, because a defaulted balance is a guess the
    gate would spend against.

    Args:
        body: Decoded ``GET /balance-allowance`` response body for
            ``asset_type`` ``COLLATERAL``; allowances in the body are ignored.

    Returns:
        The balance in USDC as an exact finite Decimal.

    Raises:
        ExecutionError: If the body is not the expected balance/allowances
            object or its balance is negative.
    """
    return _usdc_from_base_units(parse_balance_allowance(body).balance)


def _usdc_from_base_units(balance: int) -> Decimal:
    """Scale a COLLATERAL balance from USDC base units into an exact Decimal.

    A negative balance is rejected rather than spent against: the gate must
    fail closed on a venue answer it cannot interpret as money.

    Args:
        balance: Collateral balance in USDC base units.

    Returns:
        The balance in USDC as an exact finite Decimal.

    Raises:
        ExecutionError: If the balance is negative.
    """
    if balance < 0:
        raise ExecutionError(f"negative COLLATERAL balance in balance-allowance: {balance}")
    return Decimal(balance).scaleb(-COLLATERAL_DECIMALS)


def _normalize_fixed_metadata(
    assets: Sequence[str], entries: Sequence[FixedMetadata]
) -> dict[str, MarketMetadata]:
    """Validate a configured fixed-metadata map and canonicalize its keys.

    Fails closed and all-or-nothing: the returned cache covers every configured
    asset exactly once, or the whole map is rejected. A malformed id, an
    unsupported tick size, a non-bool neg-risk flag, an entry for an asset the
    run is not configured to trade, a duplicated (or conflicting) entry and a
    configured asset with no entry are all errors, so an armed run can never
    fall back to a cold-start ``GET /book`` read for one of its assets.

    Args:
        assets: Every Polymarket asset id the run is configured to trade.
        entries: One metadata entry per configured asset, in any order.

    Returns:
        The complete metadata cache, keyed by canonical asset id in configured
        order.

    Raises:
        ExecutionError: If an id is malformed, a tick is unsupported, a neg-risk
            flag is not a bool, an entry is unconfigured or duplicated, or a
            configured asset has no entry.
    """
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
    """Return a short stable digest of a response body for error forensics.

    Args:
        body: Decoded response body.

    Returns:
        The first 16 hex characters of the body's SHA-256.
    """
    encoded = json.dumps(body, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def parse_order_response(body: object, *, side: OrderSide, signed: SignedOrder) -> OrderResult:
    """Map a ``POST /order`` body onto a single-order result.

    ``live`` maps to ``resting``, ``matched`` to ``filled`` and ``delayed`` to
    ``pending``. A ``delayed`` body additionally carries provisional fill numbers:
    the exchange may be echoing the request rather than a match, so they are a
    best estimate until :meth:`PolymarketExecutionClient.resolve_order` reports
    the authoritative state.

    A rejection is reported only on positive evidence: ``success`` is ``False``
    or ``errorMsg`` is a non-empty string. The documented status enum has no
    reject status, so a status alone never turns an accepted body into an
    ``error``. ``errorMsg`` absent or empty therefore means success. A body that
    is not an outright rejection but also cannot be read as an acceptance —
    ``success`` not ``True``, a missing or malformed ``orderID``, or a status
    outside the documented enum — raises ``ExecutionError`` rather than
    reporting a definitive ``error``, and carries a short digest of the raw body
    for forensics.

    The fill's average price is derived from the amounts the order was *signed*
    for — the collateral we committed over the venue's filled size — never from
    the reply's ``makingAmount``/``takingAmount``, which are the nominal amounts
    at the limit price. Those body amounts are read only as the venue's evidence
    that the order was matched and at what size; using them as a price overstates
    the basis of any price-improved fill.

    Args:
        body: Decoded ``POST /order`` response body.
        side: Side of the submitted order, used to size a fill.
        signed: The order exactly as it was signed and submitted, whose amounts
            are the fill's basis.

    Returns:
        The per-order result.

    Raises:
        ExecutionError: If the body is ambiguous — not a dict, not a positive
            rejection and not a readable acceptance.
    """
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
    """Map a ``GET /data/order/{orderID}`` body onto a per-order result.

    The CLOB reports ``MATCHED`` with the size it matched, ``LIVE`` while the
    order is still working, and one of ``CANCELED``, ``INVALID`` or
    ``CANCELED_MARKET_RESOLVED`` once it can no longer fill. The body's decimal
    strings are already in shares, so no fixed-point scaling is applied.

    ``size_matched`` is the only evidence of quantity, so the parser never
    defaults it. ``MATCHED`` requires an explicit positive finite size; an
    absent, malformed or zero size is a read failure and raises
    :class:`~src.execution.client.ExecutionError` rather than reporting a zero
    fill. For the terminal statuses an absent size is likewise a read failure; a
    positive size is a (partial) fill, reported as ``filled`` at that size and
    downgraded to ``partial`` by the service's own leg-status rule; an explicit
    zero is a proven non-fill, reported as ``error`` with ``filled_size`` zero.
    ``LIVE`` may omit the size because nothing has matched yet. A negative size,
    or one above the signed share amount by more than a small tolerance, raises:
    the venue cannot have filled more than the order gave it.

    The body's ``price`` is the order's *limit* price, not the price it matched,
    so it is never reported as a fill's average. The average comes from the
    signed amounts — the collateral we committed over the matched size — when the
    caller still has the signed order; without it the fill size is reported with
    no average, and the caller's own notional stands in as the basis bound.

    A literal ``null`` body answers a question the CLOB has no record for: the
    order id was never seen, or has already been forgotten. That is a terminal
    *absent* answer — ``status="error"`` with ``absent=True`` — not a malformed
    body, so the caller can distinguish "the venue says this order does not
    exist" from "the venue said something we could not read".

    Args:
        body: Decoded ``GET /data/order`` response body.
        signed: The order as it was signed, whose share amount bounds the fill
            and whose amounts are the fill's basis; None when that record is no
            longer held.

    Returns:
        The order's resolved result: ``filled``, ``resting``, or ``error``
        (absent, canceled, or a proven zero fill).

    Raises:
        ExecutionError: If the body or its status is malformed, a matched or
            terminal status has no positive match where one is required, or the
            reported size is negative or implausibly above the signed shares.
    """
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
    """Reject a negative or implausibly large venue-reported matched size.

    Args:
        matched: Parsed ``size_matched``, or None when absent or unreadable.
        signed: The signed order whose share amount bounds the fill, or None
            when that record is no longer held.

    Returns:
        The matched size unchanged, or None when it is absent.

    Raises:
        ExecutionError: If the size is negative, or exceeds the signed share
            amount by more than the fill-size tolerance.
    """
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
    """Derive a resolved fill's average price from the order's signed amounts.

    Args:
        signed: The order as it was signed, or None when the record is gone.
        matched: The CLOB's matched share size.

    Returns:
        ``(average_price, partial_note)``; both None when the signed amounts are
        unknown, because the limit price is not a fill price.
    """
    if signed is None:
        return None, None
    return _basis_fill(signed, matched)


def _order_decimal(body: Mapping[str, object], key: str) -> Decimal | None:
    """Read one optional decimal string field from an order-status body.

    Args:
        body: Decoded order-status body.
        key: Field name to read.

    Returns:
        The field as a finite Decimal, or None when it is absent, empty or not a
        number.
    """
    raw = body.get(key)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = Decimal(raw)
    except (ValueError, ArithmeticError):
        return None
    return value if value.is_finite() else None


def build_cancel_payload(oid: str) -> dict[str, str]:
    """Build the authenticated ``DELETE /order`` body for one order id.

    Args:
        oid: Validated ``0x`` + 64-hex order hash.

    Returns:
        The JSON-serializable cancel payload.
    """
    return {"orderID": oid}


def parse_cancel_response(body: object, *, oid: str) -> CancelResult:
    """Map a ``DELETE /order`` body onto a single-cancel result.

    The CLOB reports a cancel as a list of ``canceled`` ids plus a
    ``not_canceled`` map of id to message; a single-id cancel succeeds when the
    id is in the first. A missing order becomes an ``error`` result, not a
    failure: cancels are idempotent, so a duplicate cancel reports it.

    Args:
        body: Decoded ``DELETE /order`` response body.
        oid: The order id that was cancelled; validated as a CLOB order hash here
            so neither a raw id from a caller nor an integer can be compared
            against the venue's ids.

    Returns:
        ``success``, or ``error`` with the CLOB's message.

    Raises:
        ExecutionError: If the order id is malformed or the body is malformed or
            does not mention the id.
    """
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
    """Parse the optional ``min_order_size`` field from a ``GET /book`` body.

    Args:
        raw: Raw ``min_order_size`` value; ``None`` when the body omits it.

    Returns:
        The minimum order size in shares, or ``None`` when absent.

    Raises:
        ExecutionError: If the value is present but not a positive finite
            decimal. A malformed minimum must not be silently ignored, because
            then an order below the market's minimum would be signed.
    """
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
    """Refuse a tick size the venue size grid has no step for.

    Args:
        tick_size: Candidate market minimum tick size.

    Raises:
        ExecutionError: If the tick is not in the supported table.
    """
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
    """Return the collateral a signed order commits, in USDC.

    A buy spends its ``makerAmount`` USDC however the book prices the match, and
    a sell signs away its shares for the ``takerAmount`` USDC it asks. That
    signed amount — not the reply's nominal ratio at the limit price — is what
    the order actually costs.

    Args:
        signed: The order as it was signed and submitted.

    Returns:
        The signed collateral amount in USDC.
    """
    order = signed.order
    amount = order.maker_amount if order.side == "BUY" else order.taker_amount
    return Decimal(amount).scaleb(-COLLATERAL_DECIMALS)


def _signed_shares(signed: SignedOrder) -> Decimal:
    """Return the share quantity a signed order commits.

    Args:
        signed: The order as it was signed and submitted.

    Returns:
        The signed share quantity, on the venue's 6-decimal share scale.
    """
    order = signed.order
    amount = order.taker_amount if order.side == "BUY" else order.maker_amount
    return Decimal(amount).scaleb(-COLLATERAL_DECIMALS)


def _basis_fill(
    signed: SignedOrder, filled_size: Decimal | None
) -> tuple[Decimal | None, str | None]:
    """Derive a fill's average price from the amounts the order was signed for.

    A full fill's cash is exactly the collateral we signed: the exchange spends
    that budget at whatever price the book matched, which is why a price-improved
    fill gets *more* shares than requested and why the reply's nominal amounts
    (at the limit price) are not the price paid. The average is the signed cash
    over the venue's filled size.

    A fill short of the signed share quantity is a partial match: there is no
    answer yet for what part of the budget was spent, so the whole signed amount
    stands as the conservative bound and the returned note says so for the leg's
    error text.

    Args:
        signed: The order as it was signed and submitted.
        filled_size: The venue's filled share quantity, or None when it gave none.

    Returns:
        ``(average_price, partial_note)``; both None when the fill size is
        unknown or not positive.
    """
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
    """Signs and submits CLOB limit orders against a Deposit Wallet.

    The client owns one lazily created long-lived ``httpx.AsyncClient`` and is
    used as an async context manager or closed explicitly with :meth:`aclose`.
    L2 credentials are derived once on first authenticated use (or supplied at
    construction) and reused. Market metadata is cached per asset and
    :meth:`preload_metadata` seeds the whole configured asset set before a run is
    armed, so a warm cache never reads on the order path; ``GET /book`` is a
    cold-start fallback and the one refresh path after a price/size grid
    rejection. It performs exactly one POST per call and never retries. It also
    answers :meth:`available_balance`, the balance duty
    :class:`~src.execution.client.ExecutionClient` puts on every client — a
    signed L2 read of the wallet's USDC balance — and :meth:`open_positions`,
    the inventory duty, answered by one public profile Data API positions walk.
    :meth:`all_positions` is the same walk returned whole, so the arm gate can
    refuse unconfigured holdings as well as configured ones.
    """

    def __init__(
        self,
        account: LocalAccount,
        wallet: str,
        credentials: ApiKeyCreds | None = None,
        config: PmExecutionConfig | None = None,
    ) -> None:
        """Store the signing account, Deposit Wallet and transport config.

        Args:
            account: Owner EOA that signs L1 auth and order typed data.
            wallet: Deposit Wallet address used as maker and signer.
            credentials: Pre-derived L2 credentials; ``None`` to derive them on
                first authenticated use.
            config: Transport config; defaults to mainnet with a 10s timeout.
        """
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

    def preload_metadata(
        self, assets: Sequence[str], entries: Sequence[FixedMetadata]
    ) -> dict[str, MarketMetadata]:
        """Seed the per-asset metadata cache with the configured fixed values.

        An armed run preloads its complete configured asset set before it accepts
        a signal, so every order is validated and signed against the operator's
        declared tick and neg-risk flag and no asset depends on a cold-start
        ``GET /book`` read. The whole map is validated before anything is cached,
        so a rejected declaration leaves the cache exactly as it was.

        Args:
            assets: Every Polymarket asset id the run is configured to trade.
            entries: One metadata entry per configured asset, in any order.

        Returns:
            The seeded cache, keyed by canonical asset id in configured order.

        Raises:
            ExecutionError: If the declared metadata is incomplete, duplicated,
                unconfigured, malformed or on an unsupported tick.
        """
        cache = _normalize_fixed_metadata(assets, entries)
        self._metadata_cache.update(cache)
        return dict(self._metadata_cache)

    def _transport(self) -> httpx.AsyncClient:
        """Return the long-lived HTTP client, creating it on first use.

        Returns:
            The shared ``httpx.AsyncClient``.
        """
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._config.timeout_s)
        return self._http

    def _metadata_lock(self, token_id: str) -> asyncio.Lock:
        """Return the per-asset lock that serializes metadata reads and updates.

        Args:
            token_id: Canonical venue-native asset id.

        Returns:
            The lock for that asset, created on first use.
        """
        lock = self._metadata_locks.get(token_id)
        if lock is None:
            lock = asyncio.Lock()
            self._metadata_locks[token_id] = lock
        return lock

    async def _ensure_credentials(self) -> ApiKeyCreds:
        """Return the L2 credentials, deriving them once on first use.

        Returns:
            The derived or supplied key/secret/passphrase triple.

        Raises:
            ExecutionError: On transport failure or a rejected L1 derivation.
        """
        if self._credentials is None:
            self._credentials = await create_or_derive_api_key(
                self._transport(), self._account, base_url=self._config.base_url
            )
        return self._credentials

    async def _fetch_market_metadata(self, asset_id: str) -> MarketMetadata:
        """Read an asset's tick size and neg-risk flag from ``GET /book``.

        Args:
            asset_id: Venue-native ERC-1155 position id.

        Returns:
            The market's tick size and neg-risk flag.

        Raises:
            ExecutionError: If the asset id is malformed, the transport fails,
                the response is not 200 or the body is malformed.
        """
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
        """Resolve and cache an asset's tick size and neg-risk flag.

        Caller-supplied values are validated and take precedence over cached
        values. A tick observed from a ``tick_size_change`` event is used when no
        caller tick is supplied and no cache entry exists yet. The public
        ``GET /book`` endpoint is queried only when the cache does not yet provide
        every missing value. Cached ticks do not expire, so an external
        market-data owner should pass every observed tick update.

        Args:
            asset_id: Venue-native ERC-1155 position id.
            tick_size: Optional authoritative market tick supplied by the caller.
            neg_risk: Optional authoritative neg-risk flag supplied by the caller.

        Returns:
            The effective market metadata, now cached for the normalized asset id.

        Raises:
            ExecutionError: If supplied metadata is invalid or a missing value
                cannot be read from ``GET /book``.
        """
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
        """Re-read one asset's market metadata after a local grid rejection.

        Metadata is cached per asset without expiry, so a market that re-ticked
        after the cache was seeded would refuse every later order for that asset
        locally, with a still-valid-looking message naming the old grid. The one
        read that makes the refusal actionable happens after it: a public
        ``GET /book`` updates the cache and the refusal is re-raised naming the
        current tick. The rejected order is never rebuilt or resent — the next
        signal is signed against the refreshed grid — so this adds one read per
        rejected attempt and nothing to the order path.

        A refresh that itself fails leaves the cached metadata untouched and the
        rejection carries that failure, because the local refusal is still the
        caller's answer either way.

        Args:
            asset_id: Venue-native ERC-1155 position id the order was for.
            rejection: The grid refusal raised while signing that order.

        Returns:
            The rejection to raise, carrying the refreshed tick when the read
            succeeded and the read's own failure when it did not.

        Raises:
            ExecutionError: If the asset id itself is malformed.
        """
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
        """Record a venue ``tick_size_change`` event in the per-asset cache.

        A tick size change is the venue's own statement that the market's price
        grid moved, so the next order is validated and signed against the new
        grid without adding a ``GET /book`` read to the order path. The update is
        serialized by the same per-asset lock as every other metadata write. An
        asset with no cached metadata has no known neg-risk flag and no minimum
        order size, so only the observed tick is recorded and the next metadata
        resolution combines it with the values it obtains there; neither flag is
        guessed from an event that does not carry it.

        This method never reads the venue.

        Args:
            asset_id: Venue-native ERC-1155 position id the event names.
            tick_size: The event's new tick size, in price units.

        Raises:
            ExecutionError: If the asset id is malformed or the tick is not in
                the supported grid table.
        """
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
        """Check configured market metadata against one authoritative ``GET /book``.

        This is an arm-time guard, not an order-path check: it reads the venue
        once and refuses a configuration whose declared tick size or neg-risk flag
        disagrees with the market. Nothing is cached or changed by a successful
        check, and a mismatch raises without any order being built.

        Args:
            asset_id: Venue-native ERC-1155 position id to verify.
            tick_size: Tick size the run is configured with.
            neg_risk: Neg-risk flag the run is configured with.

        Returns:
            None when the venue agrees with the configured metadata.

        Raises:
            ExecutionError: If the asset id is malformed, the tick is unsupported,
                ``neg_risk`` is not a bool, the read fails, or the venue disagrees
                with the configured metadata.
        """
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
        """Validate, price against the market grid and sign one order.

        Resolves market metadata from caller-supplied values, the per-asset cache
        or a cold-start ``GET /book`` fallback, then converts and signs the order
        without submitting it.

        Args:
            order: The standardized order to build.
            tick_size: Optional current market tick; supplied values update the
                asset's cache.
            neg_risk: Optional market neg-risk flag; supplied values update the
                asset's cache.

        Returns:
            The signed order with its wire order type and post-only flag.

        Raises:
            ExecutionRejection: If the venue or order is invalid; nothing was
                signed away or transmitted.
            ExecutionError: If market metadata cannot be resolved, or signing
                itself fails.
        """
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
        """Validate, sign and submit one limit order exactly once.

        Args:
            order: The standardized order to place.
            tick_size: Optional current market tick; supplied values update the
                asset's cache.
            neg_risk: Optional market neg-risk flag; supplied values update the
                asset's cache.

        Returns:
            The per-order result: resting, filled, pending or rejected. A fill's
            ``avg_price`` is the collateral the order was signed for over the
            venue's filled size — never the reply's nominal ratio at the limit
            price — and a match below the signed share count carries the
            conservative-bound note in its ``error`` text.

        Raises:
            ExecutionRejection: If any step before the POST refuses the order:
                a malformed asset id, an off-grid size or price, a size below the
                market minimum, a reduce-only request, an unsupported
                time-in-force, unreadable market metadata, a failed credential
                derivation or a payload/signing failure. Nothing reached the CLOB
                and no share can exist. A refusal naming the price or size grid
                from cached metadata also triggers one ``GET /book`` refresh for
                that asset, and the refusal is re-raised naming the current tick.
            ExecutionError: Only from the POST itself or from reading its reply:
                an ambiguous transport failure, a 5xx, a 429, a non-2xx read-side
                answer or an unreadable acceptance body. An allowance rejection
                carries the CLOB's message, which names the offending spender.
        """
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
        """Keep one submitted order's signed amounts so resolution can price it.

        A later ``GET /data/order`` read reports a matched size and the order's
        *limit* price, never the price it matched, so the collateral we signed is
        the only honest basis. The record is bounded, but the bound never evicts
        the basis of an order that can still fill: entries older than the TTL are
        dropped first, then terminal entries, and only when every remaining entry
        is non-terminal is the oldest of those dropped. That keeps a resting order
        priceable across a long run instead of losing its basis to newer traffic.

        Args:
            oid: The CLOB order id the submission returned, lowercased so it
                matches the normalized id :meth:`resolve_order` looks up.
            signed: The order exactly as it was signed and submitted.
        """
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
        """Mark a submitted order's signed basis as no longer needed for a fill.

        Args:
            oid: Normalized CLOB order id whose record may be retained.
        """
        record = self._signed_orders.get(oid)
        if record is not None and not record.terminal:
            self._signed_orders[oid] = _SignedOrderRecord(
                signed=record.signed,
                recorded_ts_ms=record.recorded_ts_ms,
                terminal=True,
            )

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its CLOB order hash, exactly once.

        The order hash alone identifies the order, so ``asset_id`` is not sent;
        it is accepted only to satisfy the venue-agnostic seam.

        Args:
            venue: Venue the order lives on.
            asset_id: Venue-native instrument string the order was placed on;
                unused by the CLOB cancel.
            oid: CLOB order id returned when the order was placed, as a ``0x`` +
                64-hex hash; an ``int`` is rejected.

        Returns:
            The cancel result; a missing order is an ``error`` result, not a
            failure, since cancels are idempotent.

        Raises:
            ExecutionRejection: On local validation failure — an unsupported
                venue or a malformed order id — or a credential-derivation
                failure. Nothing reached the CLOB, so the caller can release its
                one-cancel claim.
            ExecutionError: On transport failure, a 5xx, a 429, a non-2xx
                response or an auth failure once the DELETE may have been sent.
        """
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
        """Read one submitted order's current CLOB status by its order hash.

        One signed L2 ``GET /data/order/{orderID}``. This is the authoritative
        answer for an order whose submission reply was ``delayed``: the reply's
        amounts may echo the request, while this read reports the CLOB's own
        matched size. A ``LIVE`` order is reported ``resting`` rather than
        treated as final, so the caller can decide how long to keep looking; a
        ``null`` body or the documented ``404 Order not found`` is reported as an
        ``error`` result flagged ``absent``, because the CLOB holding no record
        of the id is itself an answer. Every other non-2xx — a 5xx, a 404 with an
        unrecognized body or a transport failure — still raises, because it does
        not prove absence.

        The read reports the order's limit price, not the price it matched, so
        the fill's average is derived from the signed amounts of the matching
        ``place_order`` when this client still holds them. Without that record
        the result carries the matched size and no average price rather than a
        limit price dressed as one, and the caller's own notional stands in as
        the basis bound.

        Args:
            oid: CLOB order id as a ``0x`` + 64-hex hash; an ``int`` is rejected.

        Returns:
            The order's resolved result: ``filled`` at its matched size,
            ``resting`` while it is still live, ``error`` when it can no longer
            fill, or an ``error`` flagged ``absent`` when the CLOB has no record
            of the order.

        Raises:
            ExecutionRejection: If the read provably never reached the CLOB — a
                connection/setup failure or a failed credential derivation.
            ExecutionError: On a malformed order id, an ambiguous transport
                failure, a non-200 response without the documented not-found
                body, an auth failure or a malformed status body.
        """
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
        """Fetch the account-level USDC balance unencumbered for trading.

        One signed L2 ``GET /balance-allowance`` request for the ``COLLATERAL``
        asset type, reusing the L2 credentials derived on first authenticated
        use. The request is built by
        :func:`~src.venues.polymarket.auth.fetch_balance_allowance`, the single
        description of that read. The wallet type matches the order path's own
        classification — ``0`` when the configured wallet is the signing EOA,
        ``3`` for a Deposit Wallet — because the CLOB resolves collateral per
        wallet type. The balance is scaled from USDC base units into a USDC
        Decimal: the number the balance gate spends against. The result is
        never cached; each call re-reads the venue.

        Returns:
            The available USDC balance as an exact finite Decimal.

        Raises:
            ExecutionError: On transport failure, an auth rejection, a non-200
                response or a malformed balance payload.
        """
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
        """Fetch the account's held quantity for every requested conditional token.

        One public, unauthenticated, keyset-paginated ``GET /v2/positions`` read
        for the Deposit Wallet, anchored on ``user`` and narrowed to
        ``status=OPEN`` with ``filter_amount=0`` and ``include_archived=true``, so
        the endpoint's 0.1-share dust floor and archived-market exclusion are
        disabled and a small or archived holding is a row rather than an
        invisible absence. The endpoint answers every visible holding in one call
        with each row's ``current_size`` in shares, replacing one signed
        ``/balance-allowance`` read per asset. Any requested asset the endpoint
        does not list is reported as ``0``; a zero is the endpoint's answer for
        that token, not proof that no sub-dust or archived holding exists
        elsewhere. Every requested asset is present in the result with ``0`` when
        the account holds none. The result is never cached; each call re-reads
        the venue.

        Args:
            asset_ids: Polymarket ERC-1155 token ids to report.

        Returns:
            Held token quantity per requested asset, with ``0`` for a flat
            position.

        Raises:
            ExecutionError: On an invalid token id, transport failure, a non-200
                response, a non-JSON body, contradictory pagination or a
                malformed position payload.
        """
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
        """Fetch every open position the profile Data API reports for the wallet.

        One public, unauthenticated, keyset-paginated ``GET /v2/positions`` walk
        for the Deposit Wallet, returned directly as ``token_id`` to
        ``current_size`` in shares. The arm gate uses this to refuse inventory
        the run did not configure, not only the assets its own lists name.

        The answer is not a complete account proof. The walk disables the
        endpoint's 0.1-share ``TOKENS`` dust floor (``filter_amount=0``) and its
        archived-market exclusion (``include_archived=true``), so a small or
        archived holding is normally listed rather than absent. The endpoint is
        still a server-side index, so a very fresh fill may not appear yet. The
        gate therefore refuses only what this read can see, and an operator must
        still flatten at the venue before arming. The result is never cached; each
        call re-reads the venue.

        Returns:
            Held shares per ``token_id`` for every open position the endpoint
            lists; a token it omits is absent rather than present as zero.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a non-JSON
                body, contradictory pagination or a malformed position payload.
        """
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
