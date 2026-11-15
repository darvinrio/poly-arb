"""Ported Polymarket CLOB order signing, auth signing and amount math.

This is a faithful port of the signing path from ``Polymarket/py-sdk`` (MIT,
Copyright 2026 Polymarket): the EIP-712 ``Order`` typed data, the nested
``TypedDataSign`` + ERC-7739 trailer used by Deposit Wallets
(``signatureType = 3``), the L1 ``ClobAuth`` message, the L2 HMAC request
signature, and the fixed-math amount/tick rules. Signatures are subtle — a
wrong domain, field order or trailing byte recovers a different signer with no
useful error — so the algorithm is copied rather than reinvented.

Only the mainnet (chain id 137) limit-order path is exercised in v1. The struct
``expiration`` field is intentionally absent from the signed ``Order``: it lives
only in the POST body (``docs/polymarket/orders/PostNewOrder.md``).
"""

import base64
import binascii
import hashlib
import hmac as _hmac
import re
import secrets
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any, Final, Literal

from eth_abi.abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_utils.crypto import keccak
from msgspec import Struct

from src.execution.client import ExecutionError

CHAIN_ID: Final = 137
"""Polygon mainnet chain id; the only environment in v1."""

PROTOCOL_NAME: Final = "Polymarket CTF Exchange"
"""EIP-712 domain name for the exchange order hash."""

PROTOCOL_VERSION: Final = "2"
"""Default EIP-712 domain version for standard position ids."""

PROTOCOL_VERSION_V3: Final = "3"
"""EIP-712 domain version for protocol v2 position ids."""

DEPOSIT_WALLET_DOMAIN_NAME: Final = "DepositWallet"
"""Inner EIP-712 domain name nested by the Deposit Wallet ``TypedDataSign``."""

DEPOSIT_WALLET_DOMAIN_VERSION: Final = "1"
"""Inner EIP-712 domain version nested by the Deposit Wallet ``TypedDataSign``."""

POLY_1271_SIGNATURE_TYPE: Final = 3
"""Deposit Wallet signature type (ERC-1271 contract signer)."""

EOA_SIGNATURE_TYPE: Final = 0
"""Plain EOA signature type."""

BYTES32_ZERO: Final = "0x" + "00" * 32
"""The all-zero bytes32 used for ``metadata`` and an absent ``builder``."""

SALT_BITS: Final = 53
"""Bit width of the random order salt used by the exchange."""

COLLATERAL_DECIMALS: Final = 6
"""Fixed-math decimals for collateral and share amounts."""

MARKET_AMOUNT_DECIMALS: Final = 2
"""The CLOB signs a market order's USDC side at no more than two decimals."""

MARKET_SHARE_DECIMALS: Final = 4
"""The CLOB accepts a market order's share side at up to four decimals."""

CLOB_AUTH_DOMAIN_NAME: Final = "ClobAuthDomain"
"""EIP-712 domain name for the L1 API-key authentication message."""

CLOB_AUTH_DOMAIN_VERSION: Final = "1"
"""EIP-712 domain version for the L1 API-key authentication message."""

CLOB_AUTH_MESSAGE: Final = "This message attests that I control the given wallet"
"""Fixed L1 authentication message signed to derive L2 credentials."""

STANDARD_EXCHANGE: Final = "0xE111180000d2663C0091e4f400237545B87B996B"
"""Exchange contract for standard (non-neg-risk) markets."""

NEG_RISK_EXCHANGE: Final = "0xe2222d279d744050d28e00520010520000310F59"
"""Exchange contract for neg-risk (match-game) markets."""

EXCHANGE_V3: Final = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
"""Exchange contract for the protocol v2 position-id namespace."""

OrderSide = Literal["BUY", "SELL"]
"""Wire order side."""

ProtocolVersion = Literal["2", "3"]
"""Exchange EIP-712 domain version."""

ORDER_TYPE_STRING: Final = (
    "Order("
    "uint256 salt,"
    "address maker,"
    "address signer,"
    "uint256 tokenId,"
    "uint256 makerAmount,"
    "uint256 takerAmount,"
    "uint8 side,"
    "uint8 signatureType,"
    "uint256 timestamp,"
    "bytes32 metadata,"
    "bytes32 builder"
    ")"
)
"""Canonical EIP-712 type string for ``Order``; also the ERC-7739 trailer payload."""

_DOMAIN_TYPE_STRING: Final = (
    "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)
"""Canonical EIP-712 type string for the outer order domain."""

_ORDER_TYPE_HASH: Final = keccak(ORDER_TYPE_STRING.encode("utf-8"))
_DOMAIN_TYPE_HASH: Final = keccak(_DOMAIN_TYPE_STRING.encode("utf-8"))
_PROTOCOL_NAME_HASH: Final = keccak(PROTOCOL_NAME.encode("utf-8"))

_EIP712_DOMAIN_FIELDS: Final[list[dict[str, str]]] = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
_ORDER_FIELDS: Final[list[dict[str, str]]] = [
    {"name": "salt", "type": "uint256"},
    {"name": "maker", "type": "address"},
    {"name": "signer", "type": "address"},
    {"name": "tokenId", "type": "uint256"},
    {"name": "makerAmount", "type": "uint256"},
    {"name": "takerAmount", "type": "uint256"},
    {"name": "side", "type": "uint8"},
    {"name": "signatureType", "type": "uint8"},
    {"name": "timestamp", "type": "uint256"},
    {"name": "metadata", "type": "bytes32"},
    {"name": "builder", "type": "bytes32"},
]
_TYPED_DATA_SIGN_FIELDS: Final[list[dict[str, str]]] = [
    {"name": "contents", "type": "Order"},
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
    {"name": "salt", "type": "bytes32"},
]

_V2_RESERVED_BITS_MASK: Final = ((1 << 64) - 1) << 40
_UINT256_MAX: Final = (1 << 256) - 1
_POSITION_ID_PATTERN: Final = re.compile(r"(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|[0-9]+)\Z")


class UnsignedOrder(Struct):
    """The EIP-712 ``Order`` fields before signing.

    ``maker`` is the funder, ``signer`` is the account the exchange recovers
    (the Deposit Wallet for ``signature_type = 3``, the EOA for ``0``), and
    ``token_id`` is the ERC-1155 position id as a decimal string. ``expiration``
    is carried here for the POST body but is not part of the signed struct.
    """

    chain_id: int
    exchange_address: str
    expiration: int
    maker: str
    maker_amount: int
    metadata: str
    salt: int
    side: OrderSide
    signature_type: int
    signer: str
    taker_amount: int
    timestamp: int
    token_id: str
    protocol_version: ProtocolVersion = PROTOCOL_VERSION


class RoundingConfig(Struct):
    """Per-tick rounding decimals for amount, price and size."""

    amount: int
    price: int
    size: int


class ApiKeyAuthSignature(Struct):
    """A signed L1 ``ClobAuth`` message, ready for credential derivation."""

    address: str
    nonce: int
    signature: str
    timestamp: int


ROUNDING_BY_TICK: Final[dict[Decimal, RoundingConfig]] = {
    Decimal("0.1"): RoundingConfig(amount=3, price=1, size=2),
    Decimal("0.01"): RoundingConfig(amount=4, price=2, size=2),
    Decimal("0.005"): RoundingConfig(amount=5, price=3, size=2),
    Decimal("0.0025"): RoundingConfig(amount=6, price=4, size=2),
    Decimal("0.001"): RoundingConfig(amount=5, price=3, size=2),
    Decimal("0.0001"): RoundingConfig(amount=6, price=4, size=2),
}
"""Exact tick-to-decimals table; any other tick is rejected (fail closed)."""


def is_v2_position_id(asset_id: str) -> bool:
    """Return whether an asset id occupies the protocol v2 position-id namespace.

    Args:
        asset_id: Venue-native ERC-1155 position id, decimal or ``0x``-prefixed.

    Returns:
        True when the id parses as a uint256 whose reserved top bits are clear;
        False for malformed ids (mirrors upstream ``is_v2_position_id``).
    """
    try:
        value = parse_position_id(asset_id)
    except ExecutionError:
        return False
    return (value & _V2_RESERVED_BITS_MASK) == 0


def resolve_order_exchange_address(asset_id: str, *, neg_risk: bool) -> str:
    """Resolve the exchange contract an order must be signed against.

    Args:
        asset_id: Venue-native ERC-1155 position id.
        neg_risk: Whether the market is neg-risk, per its market metadata.

    Returns:
        The protocol v3 exchange for v2 position ids, otherwise the neg-risk or
        standard exchange.
    """
    if is_v2_position_id(asset_id):
        return EXCHANGE_V3
    return NEG_RISK_EXCHANGE if neg_risk else STANDARD_EXCHANGE


def generate_salt() -> int:
    """Generate a fresh order salt.

    Returns:
        A random ``SALT_BITS``-wide non-negative integer.
    """
    return secrets.randbits(SALT_BITS)


def current_timestamp_ms() -> int:
    """Return the current epoch time in milliseconds for the order timestamp.

    Returns:
        Epoch milliseconds used to make each order unique.
    """
    return int(time.time() * 1000)


def parse_amount(value: Decimal) -> int:
    """Scale a decimal amount into 6-decimal fixed-math.

    Args:
        value: Collateral or share amount.

    Returns:
        The amount multiplied by ``10 ** 6`` and rounded half-even to an int.
    """
    scaled = (value * (Decimal(10) ** COLLATERAL_DECIMALS)).quantize(
        Decimal(1), rounding=ROUND_HALF_EVEN
    )
    return int(scaled)


def decimal_places(value: Decimal) -> int:
    """Return the number of decimal places in a finite decimal.

    Args:
        value: A finite Decimal.

    Returns:
        The count of digits after the decimal point (0 for integers).
    """
    _, _, exponent = value.normalize().as_tuple()
    if isinstance(exponent, str):
        return 0
    return max(0, -exponent)


def round_down(value: Decimal, decimals: int) -> Decimal:
    """Round a decimal towards zero to a fixed number of places.

    Args:
        value: A finite Decimal.
        decimals: Target decimal places.

    Returns:
        The floored value, unchanged when it already fits.
    """
    return _round(value, decimals, ROUND_FLOOR)


def round_up(value: Decimal, decimals: int) -> Decimal:
    """Round a decimal away from zero to a fixed number of places.

    Args:
        value: A finite Decimal.
        decimals: Target decimal places.

    Returns:
        The ceiled value, unchanged when it already fits.
    """
    return _round(value, decimals, ROUND_CEILING)


def round_normal(value: Decimal, decimals: int) -> Decimal:
    """Round a decimal half-even to a fixed number of places.

    Args:
        value: A finite Decimal.
        decimals: Target decimal places.

    Returns:
        The rounded value, unchanged when it already fits.
    """
    return _round(value, decimals, ROUND_HALF_EVEN)


def resolve_rounding_config(tick_size: Decimal) -> RoundingConfig:
    """Look up the rounding decimals for a market tick.

    Args:
        tick_size: Market minimum tick size.

    Returns:
        The tick's amount/price/size rounding decimals.

    Raises:
        ExecutionError: If the tick is not in the supported table.
    """
    config = ROUNDING_BY_TICK.get(tick_size)
    if config is None:
        raise ExecutionError(f"unsupported tick size: {tick_size}")
    return config


def validate_price_on_tick_grid(price: Decimal, tick_size: Decimal, field: str) -> Decimal:
    """Validate that a price lies on a market's tick grid within ``[tick, 1 - tick]``.

    Grid membership is fully determined by the tick size: a valid price has at
    most as many decimals as the tick and is an integer multiple of it. This
    mirrors the exchange's own validation and fails closed.

    Args:
        price: Candidate limit price.
        tick_size: Market minimum tick size.
        field: Caller's parameter name, prefixed to every error message.

    Returns:
        The price, unchanged when valid.

    Raises:
        ExecutionError: If the price is off the grid or outside the allowed range.
    """
    tick_decimals = decimal_places(tick_size)
    if price < tick_size or price > Decimal(1) - tick_size:
        raise ExecutionError(
            f"{field} must be between {tick_size} and {Decimal(1) - tick_size} "
            f"for tick size {tick_size}: {price}"
        )
    if decimal_places(price) > tick_decimals:
        raise ExecutionError(
            f"{field} must conform to tick size {tick_size} with at most "
            f"{tick_decimals} decimal places: {price}"
        )
    if price % tick_size != 0:
        raise ExecutionError(f"{field} {price} must be a multiple of tick size {tick_size}")
    return price


def compute_limit_order_amounts(
    *, price: Decimal, size: Decimal, side: OrderSide, tick_size: Decimal
) -> tuple[int, int]:
    """Compute the signed ``(maker_amount, taker_amount)`` for a limit order.

    BUY: the share size is floored to the size grid and the collateral spent is
    derived from it. SELL: the share size is floored and the collateral taken is
    derived from it. Amounts are rounded on the tick's amount grid and scaled to
    6-decimal fixed-math, fail-closed on an unknown tick.

    Args:
        price: Grid-valid limit price.
        size: Requested share size.
        side: Wire order side.
        tick_size: Market minimum tick size.

    Returns:
        ``(maker_amount, taker_amount)`` as 6-decimal fixed-math integers.

    Raises:
        ExecutionError: If the tick is unsupported.
    """
    config = resolve_rounding_config(tick_size)
    if side == "BUY":
        taker = round_down(size, config.size)
        maker = _round_amount(taker * price, config.amount)
        return parse_amount(maker), parse_amount(taker)
    maker = round_down(size, config.size)
    taker = _round_amount(maker * price, config.amount)
    return parse_amount(maker), parse_amount(taker)


def compute_market_order_amounts(
    *, price: Decimal, size: Decimal, side: OrderSide, tick_size: Decimal
) -> tuple[int, int]:
    """Compute the signed ``(maker_amount, taker_amount)`` for a market order.

    A market order (the CLOB's FAK type) is not built like a limit order. The
    exchange spends the signed collateral on a BUY — whatever the book charges,
    up to the limit — and takes the signed shares on a SELL, so the collateral
    side is the budget and the share side follows from it. The CLOB signs that
    collateral side at no more than two decimals, which the limit-order contract
    violates (it rounds to the tick's amount decimals, four at a 0.01 tick) and
    is refused as ``invalid amounts``. The share side is signed at no more than
    four decimals.

    The share count is floored to the market-order share grid first, then the
    collateral is derived from that floored count so the implied price
    ``collateral / shares`` never leaves the operator's limit on either side: a
    BUY rounds the collateral **down**, so it can never spend more than
    ``size * price``; a SELL rounds the collateral **up**, so it never accepts
    less than ``shares * price`` (floored collateral would set the implied price
    below the requested limit, and a sell must never receive less). The cost is
    at most one share-grid step of quantity and one cent of collateral, both
    dust the pair tolerance covers. A SELL whose rounded collateral still fails
    ``taker / shares >= price`` is refused rather than signed at a worse price.

    Args:
        price: Grid-valid limit price the market order may not leave.
        size: Requested share size.
        side: Wire order side.
        tick_size: Market minimum tick size.

    Returns:
        ``(maker_amount, taker_amount)`` as 6-decimal fixed-math integers.

    Raises:
        ExecutionError: If the tick is unsupported, the requested size carries
            no share or collateral at the market-order grids, or a SELL cannot
            meet ``taker / shares >= price``.
    """
    resolve_rounding_config(tick_size)
    shares = round_down(size, MARKET_SHARE_DECIMALS)
    if shares <= 0:
        raise ExecutionError(
            f"size {size} rounds to zero at the {MARKET_SHARE_DECIMALS}-decimal"
            " market-order share grid"
        )
    if side == "BUY":
        collateral = round_down(shares * price, MARKET_AMOUNT_DECIMALS)
        if collateral <= 0:
            raise ExecutionError(
                f"size {size} at price {price} rounds to zero USDC at the"
                f" {MARKET_AMOUNT_DECIMALS}-decimal market-order amount grid"
            )
        return parse_amount(collateral), parse_amount(shares)
    collateral = round_up(shares * price, MARKET_AMOUNT_DECIMALS)
    if collateral <= 0:
        raise ExecutionError(
            f"size {size} at price {price} rounds to zero USDC at the"
            f" {MARKET_AMOUNT_DECIMALS}-decimal market-order amount grid"
        )
    if collateral / shares < price:
        raise ExecutionError(
            f"market SELL of {shares} shares at {price} quotes"
            f" {collateral} USDC, below the requested limit"
        )
    return parse_amount(shares), parse_amount(collateral)


def build_order_typed_data(
    order: UnsignedOrder, *, protocol_version: ProtocolVersion | None = None
) -> dict[str, Any]:
    """Build the EIP-712 typed data the EOA signs for one order.

    For a Deposit Wallet order (``signature_type = 3``) this is the nested
    ``TypedDataSign`` whose ``contents`` is the ``Order`` struct and whose
    message carries the inner ``DepositWallet`` domain; the outer domain remains
    the exchange. Any other signature type signs the ``Order`` struct directly.

    Args:
        order: The unsigned order fields.
        protocol_version: Override for the domain version; defaults to the
            order's ``protocol_version``.

    Returns:
        Typed data accepted by ``encode_typed_data``.
    """
    version = protocol_version or order.protocol_version
    standard = _build_standard_typed_data(order, protocol_version=version)
    if order.signature_type != POLY_1271_SIGNATURE_TYPE:
        return standard
    return {
        "types": {
            "EIP712Domain": _EIP712_DOMAIN_FIELDS,
            "Order": _ORDER_FIELDS,
            "TypedDataSign": _TYPED_DATA_SIGN_FIELDS,
        },
        "primaryType": "TypedDataSign",
        "domain": {
            "name": PROTOCOL_NAME,
            "version": version,
            "chainId": order.chain_id,
            "verifyingContract": order.exchange_address,
        },
        "message": {
            "contents": standard["message"],
            "name": DEPOSIT_WALLET_DOMAIN_NAME,
            "version": DEPOSIT_WALLET_DOMAIN_VERSION,
            "chainId": order.chain_id,
            "verifyingContract": order.signer,
            "salt": BYTES32_ZERO,
        },
    }


def erc7739_trailer(
    order: UnsignedOrder, *, protocol_version: ProtocolVersion | None = None
) -> str:
    """Build the ERC-7739 trailer appended to a Deposit Wallet EOA signature.

    The trailer is ``appDomainSeparator`` (32 bytes) + ``contentsHash`` (32
    bytes) + the canonical ``Order`` type string as hex + its 4-hex byte length,
    with no ``0x`` prefix.

    Args:
        order: The signed order fields.
        protocol_version: Override for the domain version; defaults to the
            order's ``protocol_version``.

    Returns:
        The trailer as a lowercase hex string.
    """
    version = protocol_version or order.protocol_version
    app_domain_separator = _app_domain_separator(order, protocol_version=version)
    contents_hash = _order_contents_hash(order)
    contents_type = ORDER_TYPE_STRING.encode("utf-8").hex()
    contents_type_length = f"{len(ORDER_TYPE_STRING):04x}"
    return (
        _strip_0x(app_domain_separator) + contents_hash.hex() + contents_type + contents_type_length
    )


def build_order_signature(
    order: UnsignedOrder,
    signature: str,
    *,
    protocol_version: ProtocolVersion | None = None,
) -> str:
    """Append the ERC-7739 trailer to an EOA signature for a Deposit Wallet order.

    Args:
        order: The signed order fields.
        signature: The EOA signature (``0x`` + 65 bytes hex) over
            :func:`build_order_typed_data`.
        protocol_version: Override for the domain version; defaults to the
            order's ``protocol_version``.

    Returns:
        The inner signature for non-Deposit-Wallet orders, or the signature with
        its ERC-7739 trailer for ``signature_type = 3``.
    """
    if order.signature_type != POLY_1271_SIGNATURE_TYPE:
        return signature
    version = protocol_version or order.protocol_version
    return signature + erc7739_trailer(order, protocol_version=version)


def sign_order(
    account: LocalAccount,
    order: UnsignedOrder,
    *,
    protocol_version: ProtocolVersion | None = None,
) -> str:
    """Sign one order with the EOA and add the Deposit Wallet trailer if needed.

    Args:
        account: The EOA that owns the Deposit Wallet (or is the maker).
        order: The unsigned order fields.
        protocol_version: Override for the domain version; defaults to the
            order's ``protocol_version``.

    Returns:
        The exchange-ready signature (``0x`` + hex).
    """
    typed_data = build_order_typed_data(order, protocol_version=protocol_version)
    signed = account.sign_typed_data(full_message=typed_data)
    return build_order_signature(
        order, "0x" + signed.signature.hex(), protocol_version=protocol_version
    )


def recover_order_signer(
    order: UnsignedOrder,
    signature: str,
    *,
    protocol_version: ProtocolVersion | None = None,
) -> str:
    """Recover the EOA that produced an order signature.

    The ERC-7739 trailer, when present, is stripped first; the remainder is the
    EOA signature over the order typed data. Used by ``--selfcheck`` to prove the
    signing path offline.

    Args:
        order: The signed order fields.
        signature: The exchange-ready signature (with or without a trailer).
        protocol_version: Override for the domain version; defaults to the
            order's ``protocol_version``.

    Returns:
        The recovered signer address, lowercased.
    """
    inner = _inner_signature(signature)
    typed_data = build_order_typed_data(order, protocol_version=protocol_version)
    structured_data = encode_typed_data(full_message=typed_data)
    address = Account.recover_message(structured_data, signature=inner)
    return address.lower()


def build_hmac_signature(
    *, secret: str, timestamp: int, method: str, path: str, body: str | None = None
) -> str:
    """Build the L2 HMAC signature for one authenticated request.

    Args:
        secret: Base64url API secret.
        timestamp: Request timestamp in seconds, as sent in ``POLY_TIMESTAMP``.
        method: HTTP method, uppercase (e.g. ``GET``).
        path: Request path (e.g. ``/order``).
        body: Exact JSON request body, or ``None`` for bodyless requests.

    Returns:
        The base64url HMAC-SHA256 digest.

    Raises:
        ExecutionError: If the secret is not valid base64.
    """
    message = f"{timestamp}{method}{path}"
    if body is not None:
        message += body
    try:
        raw_secret = base64.urlsafe_b64decode(_pad_base64(secret))
        digest = _hmac.new(raw_secret, message.encode("utf-8"), hashlib.sha256).digest()
    except (binascii.Error, TypeError, ValueError) as exc:
        raise ExecutionError(f"failed to compute HMAC signature: {exc}") from exc
    return base64.urlsafe_b64encode(digest).decode("ascii")


def build_api_key_auth_typed_data(
    *, address: str, chain_id: int, timestamp: int, nonce: int = 0
) -> dict[str, Any]:
    """Build the L1 ``ClobAuth`` typed data signed to derive L2 credentials.

    Args:
        address: EOA address controlling the credentials.
        chain_id: Chain id of the domain.
        timestamp: Signing timestamp in seconds.
        nonce: Credential nonce; ``0`` for a fresh derivation.

    Returns:
        Typed data accepted by ``encode_typed_data``.
    """
    return {
        "domain": {
            "name": CLOB_AUTH_DOMAIN_NAME,
            "version": CLOB_AUTH_DOMAIN_VERSION,
            "chainId": chain_id,
        },
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
            ],
            "ClobAuth": [
                {"name": "address", "type": "address"},
                {"name": "timestamp", "type": "string"},
                {"name": "nonce", "type": "uint256"},
                {"name": "message", "type": "string"},
            ],
        },
        "primaryType": "ClobAuth",
        "message": {
            "address": address,
            "timestamp": str(timestamp),
            "nonce": nonce,
            "message": CLOB_AUTH_MESSAGE,
        },
    }


def sign_api_key_auth(
    account: LocalAccount, *, chain_id: int, timestamp: int, nonce: int = 0
) -> ApiKeyAuthSignature:
    """Sign the L1 ``ClobAuth`` message with the EOA.

    Args:
        account: The EOA that owns the API credentials.
        chain_id: Chain id of the domain.
        timestamp: Signing timestamp in seconds.
        nonce: Credential nonce; ``0`` for a fresh derivation.

    Returns:
        The address, nonce, timestamp and ``0x``-hex signature.
    """
    typed_data = build_api_key_auth_typed_data(
        address=account.address, chain_id=chain_id, timestamp=timestamp, nonce=nonce
    )
    signed = account.sign_typed_data(full_message=typed_data)
    return ApiKeyAuthSignature(
        address=account.address,
        nonce=nonce,
        signature="0x" + signed.signature.hex(),
        timestamp=timestamp,
    )


def _build_standard_typed_data(
    order: UnsignedOrder, *, protocol_version: ProtocolVersion
) -> dict[str, Any]:
    return {
        "types": {
            "EIP712Domain": _EIP712_DOMAIN_FIELDS,
            "Order": _ORDER_FIELDS,
        },
        "primaryType": "Order",
        "domain": {
            "name": PROTOCOL_NAME,
            "version": protocol_version,
            "chainId": order.chain_id,
            "verifyingContract": order.exchange_address,
        },
        "message": _order_message(order),
    }


def _order_message(order: UnsignedOrder) -> dict[str, Any]:
    return {
        "salt": order.salt,
        "maker": order.maker,
        "signer": order.signer,
        "tokenId": int(order.token_id),
        "makerAmount": order.maker_amount,
        "takerAmount": order.taker_amount,
        "side": _encode_side(order.side),
        "signatureType": order.signature_type,
        "timestamp": order.timestamp,
        "metadata": order.metadata,
        "builder": BYTES32_ZERO,
    }


def _app_domain_separator(order: UnsignedOrder, *, protocol_version: ProtocolVersion) -> str:
    protocol_version_hash = keccak(protocol_version.encode("utf-8"))
    encoded = abi_encode(
        ["bytes32", "bytes32", "bytes32", "uint256", "address"],
        [
            _DOMAIN_TYPE_HASH,
            _PROTOCOL_NAME_HASH,
            protocol_version_hash,
            order.chain_id,
            order.exchange_address,
        ],
    )
    return "0x" + keccak(encoded).hex()


def _order_contents_hash(order: UnsignedOrder) -> bytes:
    encoded = abi_encode(
        [
            "bytes32",
            "uint256",
            "address",
            "address",
            "uint256",
            "uint256",
            "uint256",
            "uint8",
            "uint8",
            "uint256",
            "bytes32",
            "bytes32",
        ],
        [
            _ORDER_TYPE_HASH,
            order.salt,
            order.maker,
            order.signer,
            int(order.token_id),
            order.maker_amount,
            order.taker_amount,
            _encode_side(order.side),
            order.signature_type,
            order.timestamp,
            bytes.fromhex(_strip_0x(order.metadata)),
            bytes.fromhex(_strip_0x(BYTES32_ZERO)),
        ],
    )
    return keccak(encoded)


def _encode_side(side: OrderSide) -> int:
    return 0 if side == "BUY" else 1


def _inner_signature(signature: str) -> str:
    """Return the leading 65-byte EOA signature, dropping any ERC-7739 trailer."""
    raw = _strip_0x(signature)
    return "0x" + raw[:130]


def parse_position_id(position_id: str) -> int:
    """Parse a venue-native ERC-1155 position id as a uint256.

    Args:
        position_id: Decimal or ``0x``/``0b``/``0o``-prefixed position id.

    Returns:
        The position id as a non-negative Python int.

    Raises:
        ExecutionError: If the id is empty, malformed or outside uint256 range.
    """
    raw = position_id.strip()
    if _POSITION_ID_PATTERN.fullmatch(raw) is None:
        raise ExecutionError(f"position id must be a uint256 value: {position_id!r}")
    prefix = raw[:2].lower()
    base = {"0x": 16, "0b": 2, "0o": 8}.get(prefix, 10)
    value = int(raw, base)
    if value < 0 or value > _UINT256_MAX:
        raise ExecutionError(f"position id must be a uint256 value: {position_id!r}")
    return value


def _strip_0x(value: str) -> str:
    return value[2:] if value.startswith(("0x", "0X")) else value


def _pad_base64(value: str) -> str:
    padding = (-len(value)) % 4
    return value + ("=" * padding)


def _round(value: Decimal, decimals: int, rounding: str) -> Decimal:
    if decimal_places(value) <= decimals:
        return value
    quantizer = Decimal(10) ** -decimals
    return value.quantize(quantizer, rounding=rounding)


def _round_amount(value: Decimal, amount_decimals: int) -> Decimal:
    if decimal_places(value) <= amount_decimals:
        return value
    value = round_up(value, amount_decimals + 4)
    if decimal_places(value) > amount_decimals:
        value = round_down(value, amount_decimals)
    return value
