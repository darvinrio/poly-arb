"""Entry point: manually place, cancel and inspect Polymarket CLOB orders.

The CLI is the human-verifiable surface for the Polymarket execution SDK.
``--selfcheck`` builds a fixed nested ``TypedDataSign`` with the configured EOA
and Deposit Wallet, signs it, appends the ERC-7739 trailer, strips the trailer
and recovers the EOA offline — proving the hardest signing path without touching
the network. ``balance`` derives (or loads) L2 credentials and issues one
authenticated read so the auth layers can be verified live; ``--conditional``
reads a conditional-token (ERC-1155) asset instead of collateral, which is the
allowance the SELL side of an order depends on. ``place`` accepts the current
market tick and neg-risk flag from an external market-data owner, falls back to
the client's per-asset cache, and queries ``GET /book`` only on a cold start.
``place --dry-run`` converts and signs the order and logs the wire fields
without submitting; supplying both metadata values makes it fully offline. A
live ``place`` derives L2 credentials and POSTs the signed order exactly once,
logging the resulting ``OrderResult``. ``cancel --oid <0x...>``
cancels a resting order by its CLOB order hash and logs the ``CancelResult``; a
duplicate cancel reports the missing order rather than failing.
"""

import argparse
import asyncio
import sys
from decimal import Decimal, InvalidOperation
from typing import Final

import httpx
from eth_account.signers.local import LocalAccount
from loguru import logger

from script.prototypes.polymarket_exec.config import (
    load_account,
    load_client,
    load_credentials,
    load_wallet,
)
from src.common.logs import setup_logging
from src.execution.client import ExecutionError, ExecutionRejection
from src.execution.models import (
    CancelResult,
    Direction,
    OrderResult,
    StandardOrder,
    TimeInForce,
)
from src.venues.polymarket.auth import (
    DEFAULT_TIMEOUT_S,
    ApiKeyCreds,
    BalanceAllowance,
    PolymarketAuth,
    create_or_derive_api_key,
    fetch_balance_allowance,
)
from src.venues.polymarket.execution import (
    PolymarketExecutionClient,
    SignedOrder,
    build_cancel_payload,
    validate_oid,
)
from src.venues.polymarket.signing import (
    BYTES32_ZERO,
    EOA_SIGNATURE_TYPE,
    ORDER_TYPE_STRING,
    POLY_1271_SIGNATURE_TYPE,
    STANDARD_EXCHANGE,
    UnsignedOrder,
    build_order_signature,
    build_order_typed_data,
    compute_limit_order_amounts,
    erc7739_trailer,
    recover_order_signer,
)

SELFCHECK_SALT: Final = 1_234_567_890
"""Fixed salt so the offline selfcheck signs a deterministic order."""

SELFCHECK_TIMESTAMP_MS: Final = 1_700_000_000_000
"""Fixed order timestamp (epoch ms) for the deterministic selfcheck."""

SELFCHECK_SIZE: Final = Decimal("20")
"""Fixed share size signed by ``--selfcheck``."""

SELFCHECK_PRICE: Final = Decimal("0.5")
"""Fixed limit price signed by ``--selfcheck``."""

SELFCHECK_TICK: Final = Decimal("0.01")
"""Market tick used to size the selfcheck order."""

SELFCHECK_ASSET_ID: Final = "12090"
"""Fixed standard-market position id signed by ``--selfcheck``."""

USAGE = (
    "usage: uv run python -m script.prototypes.polymarket_exec balance"
    " [--token <id>] [--conditional] [--timeout <s>]\n"
    "       uv run python -m script.prototypes.polymarket_exec place"
    " --asset <token> --direction buy|sell --size <n> --price <px>"
    " [--tick <tick>] [--neg-risk|--no-neg-risk] [--tif gtc|ioc|alo]"
    " [--timeout <s>] [--dry-run]\n"
    "       uv run python -m script.prototypes.polymarket_exec cancel"
    " --oid 0x... [--timeout <s>] [--dry-run]\n"
    "       uv run python -m script.prototypes.polymarket_exec --selfcheck"
)


def _decimal_arg(raw: str) -> Decimal:
    """Parse an argparse value as an exact Decimal.

    Args:
        raw: Raw command-line string.

    Returns:
        The parsed Decimal.

    Raises:
        argparse.ArgumentTypeError: If the value is not a decimal number.
    """
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a decimal number: {raw!r}") from None


def _selfcheck() -> None:
    """Prove the Deposit Wallet signing path offline.

    Builds a fixed nested ``TypedDataSign``, signs with the configured EOA,
    appends the ERC-7739 trailer, asserts its shape, strips the trailer and
    recovers the EOA. If the recovered address differs from the configured EOA
    the exchange would reject signatures for the same reason.

    Raises:
        SystemExit: If configuration is missing, the trailer shape is wrong or
            the recovered address differs from the configured EOA.
    """
    account = load_account()
    wallet = load_wallet()
    maker_amount, taker_amount = compute_limit_order_amounts(
        price=SELFCHECK_PRICE,
        size=SELFCHECK_SIZE,
        side="BUY",
        tick_size=SELFCHECK_TICK,
    )
    order = UnsignedOrder(
        chain_id=137,
        exchange_address=STANDARD_EXCHANGE,
        expiration=0,
        maker=wallet,
        maker_amount=maker_amount,
        metadata=BYTES32_ZERO,
        salt=SELFCHECK_SALT,
        side="BUY",
        signature_type=POLY_1271_SIGNATURE_TYPE,
        signer=wallet,
        taker_amount=taker_amount,
        timestamp=SELFCHECK_TIMESTAMP_MS,
        token_id=SELFCHECK_ASSET_ID,
    )
    typed_data = build_order_typed_data(order)
    if typed_data.get("primaryType") != "TypedDataSign":
        logger.error("selfcheck FAILED: expected a nested TypedDataSign payload")
        raise SystemExit(1)
    signed = account.sign_typed_data(full_message=typed_data)
    signature = build_order_signature(order, "0x" + signed.signature.hex())

    trailer = erc7739_trailer(order)
    expected_trailer_len = 64 + 64 + len(ORDER_TYPE_STRING) * 2 + 4
    if len(trailer) != expected_trailer_len:
        logger.error(
            "selfcheck FAILED: trailer length {} != expected {}",
            len(trailer),
            expected_trailer_len,
        )
        raise SystemExit(1)
    if len(signature) != 132 + len(trailer):
        logger.error(
            "selfcheck FAILED: signature length {} != 132 + trailer {}",
            len(signature),
            len(trailer),
        )
        raise SystemExit(1)

    expected = account.address.lower()
    recovered = recover_order_signer(order, signature)
    if recovered != expected:
        logger.error("selfcheck FAILED: recovered {} != configured {}", recovered, expected)
        raise SystemExit(1)
    logger.info(
        "selfcheck OK: recovered {} == configured {} (eoa sig + {} hex trailer)",
        recovered,
        expected,
        len(trailer),
    )
    logger.debug(
        "selfcheck payload: primary={} signature_type={} eoa_type={} wallet={}",
        typed_data.get("primaryType"),
        POLY_1271_SIGNATURE_TYPE,
        EOA_SIGNATURE_TYPE,
        wallet,
    )


async def _fetch_balance(
    account: LocalAccount,
    credentials: ApiKeyCreds | None,
    asset_type: str,
    token_id: str | None,
    timeout_s: float,
) -> BalanceAllowance:
    """Derive credentials if needed and read the account's balance/allowances.

    Args:
        account: Owner EOA that signs the L1 auth message.
        credentials: Pre-derived L2 credentials, or ``None`` to derive them.
        asset_type: CLOB asset type, ``COLLATERAL`` or ``CONDITIONAL``.
        token_id: Optional position id for a conditional-token asset.
        timeout_s: Per-call HTTP timeout in seconds.

    Returns:
        The balance and per-spender allowances in base units.

    Raises:
        ExecutionError: On transport failure, an auth rejection or a malformed body.
    """
    async with httpx.AsyncClient() as http:
        creds = credentials
        if creds is None:
            creds = await create_or_derive_api_key(http, account)
            logger.info("derived L2 credentials for {}", account.address)
        auth = PolymarketAuth(account, creds)
        return await fetch_balance_allowance(
            http,
            auth,
            asset_type=asset_type,
            token_id=token_id,
            timeout_s=timeout_s,
        )


async def _place_order(
    client: PolymarketExecutionClient,
    order: StandardOrder,
    *,
    tick_size: Decimal | None,
    neg_risk: bool | None,
) -> OrderResult:
    """Place one order through the client and close its transport.

    Args:
        client: The configured execution client.
        order: The standardized order to place.
        tick_size: Optional current market tick supplied by the operator.
        neg_risk: Optional market neg-risk flag supplied by the operator.

    Returns:
        The per-order result.
    """
    async with client:
        return await client.place_order(order, tick_size=tick_size, neg_risk=neg_risk)


async def _build_order(
    client: PolymarketExecutionClient,
    order: StandardOrder,
    *,
    tick_size: Decimal | None,
    neg_risk: bool | None,
) -> SignedOrder:
    """Build and sign one order without submitting it, then close the transport.

    Args:
        client: The configured execution client.
        order: The standardized order to build.
        tick_size: Optional current market tick supplied by the operator.
        neg_risk: Optional market neg-risk flag supplied by the operator.

    Returns:
        The signed order with its wire order type and post-only flag.
    """
    async with client:
        return await client.build_order(order, tick_size=tick_size, neg_risk=neg_risk)


def _log_dry_run(signed: SignedOrder) -> None:
    """Log the signed order's wire fields without any authenticated POST.

    Args:
        signed: The signed order returned by the client's offline build path.
    """
    order = signed.order
    logger.info(
        "dry-run place: maker={} signer={} tokenId={} makerAmount={} takerAmount={} side={} "
        "signatureType={} expiration={} timestamp={} salt={} orderType={} postOnly={} signature={}",
        order.maker,
        order.signer,
        order.token_id,
        order.maker_amount,
        order.taker_amount,
        order.side,
        order.signature_type,
        order.expiration,
        order.timestamp,
        order.salt,
        signed.order_type,
        signed.post_only,
        signed.signature,
    )


def _place(args: argparse.Namespace) -> None:
    """Build, validate and place (or dry-run) a place command.

    Args:
        args: Parsed ``place`` arguments.

    Raises:
        SystemExit: If validation, configuration or live placement fails.
    """
    direction: Direction = args.direction
    tif: TimeInForce = args.tif
    order = StandardOrder(
        venue="polymarket",
        asset_id=args.asset,
        direction=direction,
        size=args.size,
        price=args.price,
        tif=tif,
    )
    try:
        client = load_client(args.timeout)
    except RuntimeError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if args.dry_run:
        try:
            signed = asyncio.run(
                _build_order(
                    client,
                    order,
                    tick_size=args.tick,
                    neg_risk=args.neg_risk,
                )
            )
        except ExecutionRejection as exc:
            logger.error("build refused before transmission: {}", exc)
            raise SystemExit(1) from None
        except ExecutionError as exc:
            logger.error("{}", exc)
            raise SystemExit(1) from None
        _log_dry_run(signed)
        return
    try:
        result = asyncio.run(
            _place_order(
                client,
                order,
                tick_size=args.tick,
                neg_risk=args.neg_risk,
            )
        )
    except ExecutionRejection as exc:
        logger.error("place refused before transmission: {}", exc)
        raise SystemExit(1) from None
    except ExecutionError as exc:
        logger.error("place failed: {}", exc)
        raise SystemExit(1) from None
    logger.info(
        "place result: status={} oid={} filled_size={} avg_price={} error={}",
        result.status,
        result.oid,
        result.filled_size,
        result.avg_price,
        result.error,
    )


async def _submit_cancel(client: PolymarketExecutionClient, oid: int | str) -> CancelResult:
    """Cancel one order by hash through the client and close its transport.

    Args:
        client: The configured execution client.
        oid: CLOB order id to cancel, as a ``0x`` + 64-hex hash.

    Returns:
        The cancel result.
    """
    async with client:
        return await client.cancel("polymarket", "", oid)


def _cancel(args: argparse.Namespace) -> None:
    """Validate and cancel (or dry-run) a cancel command.

    Args:
        args: Parsed ``cancel`` arguments.

    Raises:
        SystemExit: If validation, configuration or the live cancel fails.
    """
    if args.dry_run:
        try:
            payload = build_cancel_payload(validate_oid(args.oid))
        except ExecutionError as exc:
            logger.error("{}", exc)
            raise SystemExit(1) from None
        logger.info("dry-run cancel: {}", payload)
        return
    try:
        client = load_client(args.timeout)
    except RuntimeError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    try:
        result = asyncio.run(_submit_cancel(client, args.oid))
    except ExecutionError as exc:
        logger.error("cancel failed: {}", exc)
        raise SystemExit(1) from None
    logger.info("cancel result: status={} error={}", result.status, result.error)


def _balance(args: argparse.Namespace) -> None:
    """Run one authenticated balance/allowance read and log the result.

    Args:
        args: Parsed ``balance`` arguments.

    Raises:
        SystemExit: If configuration is missing or the authenticated read fails.
    """
    try:
        account = load_account()
        credentials = load_credentials()
    except RuntimeError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    asset_type = "CONDITIONAL" if args.conditional else "COLLATERAL"
    if args.conditional and args.token is None:
        logger.error("balance --conditional requires --token <position id>")
        raise SystemExit(1)
    timeout_s = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT_S
    try:
        result = asyncio.run(
            _fetch_balance(account, credentials, asset_type, args.token, timeout_s)
        )
    except ExecutionError as exc:
        logger.error("balance failed: {}", exc)
        raise SystemExit(1) from None
    logger.info(
        "balance: owner={} asset_type={} token={} balance={}",
        account.address,
        asset_type,
        args.token,
        result.balance,
    )
    for spender, allowance in result.allowances.items():
        logger.info("allowance: spender={} allowance={}", spender, allowance)


def main(argv: list[str]) -> None:
    """Parse the command line and run one execution command.

    Args:
        argv: Command-line arguments (usually sys.argv[1:]).

    Raises:
        SystemExit: On a malformed command or failed validation.
    """
    setup_logging("polymarket_exec")
    if "--selfcheck" in argv:
        try:
            _selfcheck()
        except (RuntimeError, ExecutionError) as exc:
            logger.error("{}", exc)
            raise SystemExit(1) from None
        return
    parser = argparse.ArgumentParser(prog="script.prototypes.polymarket_exec", usage=USAGE)
    parser.add_argument(
        "--selfcheck",
        action="store_true",
        help="Sign a fixed nested TypedDataSign and verify the recovered EOA",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    balance = subparsers.add_parser(
        "balance", help="Derive L2 credentials and read balance/allowances"
    )
    balance.add_argument("--token", default=None, help="Optional conditional-token position id")
    balance.add_argument(
        "--conditional",
        action="store_true",
        help="Read a conditional-token (ERC-1155) asset instead of collateral; needs --token",
    )
    balance.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-call HTTP timeout in seconds (default 10s)",
    )
    place = subparsers.add_parser("place", help="Place a limit order")
    place.add_argument("--asset", required=True, help="ERC-1155 position id")
    place.add_argument("--direction", required=True, choices=["buy", "sell"], help="Order side")
    place.add_argument("--size", required=True, type=_decimal_arg, help="Order size")
    place.add_argument("--price", required=True, type=_decimal_arg, help="Limit price")
    place.add_argument(
        "--tick",
        type=_decimal_arg,
        default=None,
        help="Current market tick; overrides and updates the per-asset cache",
    )
    place.add_argument(
        "--neg-risk",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Market neg-risk flag; use --no-neg-risk for false, or omit for cache/API fallback",
    )
    place.add_argument(
        "--tif",
        choices=["gtc", "ioc", "alo"],
        default="gtc",
        help="Time-in-force: gtc, ioc for fill-or-kill FAK, or alo for post-only GTC",
    )
    place.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-call HTTP timeout in seconds (default 10s)",
    )
    place.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve market metadata, sign and log the wire fields without submitting",
    )
    cancel = subparsers.add_parser("cancel", help="Cancel a resting order by CLOB order hash")
    cancel.add_argument("--oid", required=True, help="CLOB order id, 0x + 64 hex")
    cancel.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-call HTTP timeout in seconds (default 10s)",
    )
    cancel.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and log the cancel payload without submitting",
    )
    args = parser.parse_args(argv)
    if args.command == "balance":
        _balance(args)
    elif args.command == "place":
        _place(args)
    elif args.command == "cancel":
        _cancel(args)


if __name__ == "__main__":
    main(sys.argv[1:])
