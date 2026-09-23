"""Entry point: manually place, cancel and inspect Polymarket CLOB orders.

The CLI is the human-verifiable surface for the Polymarket execution SDK.
``--selfcheck`` builds a fixed nested ``TypedDataSign`` with the configured EOA
and Deposit Wallet, signs it, appends the ERC-7739 trailer, strips the trailer
and recovers the EOA offline — proving the hardest signing path without touching
the network. ``balance`` derives (or loads) L2 credentials and issues one
authenticated read so the auth layers can be verified live; ``--conditional``
reads a conditional-token (ERC-1155) asset instead of collateral, which is the
allowance the SELL side of an order depends on. ``place`` and ``cancel`` are
added in later spec tasks.
"""

import argparse
import asyncio
import sys
from decimal import Decimal
from typing import Final

import httpx
from eth_account.signers.local import LocalAccount
from loguru import logger

from script.prototypes.polymarket_exec.config import (
    load_account,
    load_credentials,
    load_wallet,
)
from src.common.logs import setup_logging
from src.execution.client import ExecutionError
from src.venues.polymarket.auth import (
    DEFAULT_TIMEOUT_S,
    ApiKeyCreds,
    BalanceAllowance,
    PolymarketAuth,
    create_or_derive_api_key,
    fetch_balance_allowance,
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
    "       uv run python -m script.prototypes.polymarket_exec --selfcheck"
)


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
    args = parser.parse_args(argv)
    if args.command == "balance":
        _balance(args)


if __name__ == "__main__":
    main(sys.argv[1:])
