"""Entry point: manually place and cancel Hyperliquid HIP-4 outcome orders.

The CLI is the human-verifiable surface for the execution SDK. ``place
--dry-run`` validates the standardized order against the HIP-4 grid and logs
the converted ``a/b/p/s/r/t/c`` wire fields with no network access, while
``--selfcheck`` signs a fixed action with the configured key and proves the
recovered signer matches that key offline. A live ``place`` signs and POSTs the
order exactly once and logs the resulting ``OrderResult``. Cancels are wired in
later steps of ``spec/010-hyperliquid-order-execution.md``.
"""

import argparse
import asyncio
import sys
from decimal import Decimal, InvalidOperation
from typing import Final

from loguru import logger

from script.exec.config import load_account, load_client
from src.common.logs import setup_logging
from src.execution.client import ExecutionError
from src.execution.models import Direction, OrderResult, StandardOrder, TimeInForce
from src.venues.hyperliquid.execution import (
    HyperliquidExecutionClient,
    convert_order,
    order_action,
)
from src.venues.hyperliquid.signing import recover_l1_signer, sign_l1_action

SELFCHECK_NONCE: Final = 0
"""Fixed nonce for the offline selfcheck so the signed action is deterministic."""

SELFCHECK_ORDER: Final = StandardOrder(
    venue="hyperliquid",
    asset_id="#12090",
    direction="buy",
    size=Decimal("20"),
    price=Decimal("0.5"),
)
"""Fixed grid-valid order signed by ``--selfcheck``."""

USAGE = (
    "usage: uv run python -m script.exec place --asset #<encoding> --direction buy|sell"
    " --size <n> --price <px> [--tif gtc|ioc|alo] [--reduce-only] [--cloid 0x...] [--dry-run]"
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


def _log_wire(order: StandardOrder) -> None:
    """Validate and log the converted wire order without any network access.

    Args:
        order: The standardized order to convert.

    Raises:
        SystemExit: If validation fails.
    """
    try:
        wire = convert_order(order)
    except ExecutionError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    logger.info(
        "dry-run place: asset={} a={} b={} p={} s={} r={} t={} c={}",
        order.asset_id,
        wire.a,
        wire.b,
        wire.p,
        wire.s,
        wire.r,
        wire.t.limit.tif,
        wire.c,
    )


async def _submit(client: HyperliquidExecutionClient, order: StandardOrder) -> OrderResult:
    """Place one order through the client and close its transport.

    Args:
        client: The configured execution client.
        order: The standardized order to place.

    Returns:
        The per-order result.
    """
    async with client:
        return await client.place_order(order)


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
        venue="hyperliquid",
        asset_id=args.asset,
        direction=direction,
        size=args.size,
        price=args.price,
        tif=tif,
        reduce_only=args.reduce_only,
        client_order_id=args.cloid,
    )
    if args.dry_run:
        _log_wire(order)
        return
    try:
        client = load_client()
    except RuntimeError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    try:
        result = asyncio.run(_submit(client, order))
    except ExecutionError as exc:
        logger.error("place failed (cloid {}): {}", exc.client_order_id, exc)
        raise SystemExit(1) from None
    logger.info(
        "place result: status={} oid={} filled_size={} avg_price={} error={} cloid={}",
        result.status,
        result.oid,
        result.filled_size,
        result.avg_price,
        result.error,
        result.client_order_id,
    )


def _selfcheck() -> None:
    """Sign a fixed action and assert the recovered signer is the configured key.

    This exercises the ported signing path end to end without touching the
    exchange: if the recovered address does not match the key's address, the
    exchange would reject signatures for the same reason
    (``docs/hyperliquid/orders/SigningIssues.md``).

    Raises:
        SystemExit: If the recovered address differs from the configured address.
    """
    account = load_account()
    expected = account.address.lower()
    action = order_action(convert_order(SELFCHECK_ORDER))
    signature = sign_l1_action(account, action, None, SELFCHECK_NONCE, None, True)
    recovered = recover_l1_signer(action, signature, None, SELFCHECK_NONCE, None, True)
    if recovered != expected:
        logger.error("selfcheck FAILED: recovered {} != configured {}", recovered, expected)
        raise SystemExit(1)
    logger.info("selfcheck OK: recovered {} == configured {}", recovered, expected)


def main(argv: list[str]) -> None:
    """Parse the command line and run one execution command.

    Args:
        argv: Command-line arguments (usually sys.argv[1:]).

    Raises:
        SystemExit: On a malformed command or failed validation.
    """
    setup_logging("exec")
    if "--selfcheck" in argv:
        try:
            _selfcheck()
        except RuntimeError as exc:
            logger.error("{}", exc)
            raise SystemExit(1) from None
        return
    parser = argparse.ArgumentParser(prog="script.exec", usage=USAGE)
    parser.add_argument(
        "--selfcheck",
        action="store_true",
        help="Sign a fixed action and verify the recovered signer matches DOSAI_PK",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and log the converted order without any network access",
    )
    place = subparsers.add_parser("place", parents=[common], help="Place a limit order")
    place.add_argument("--asset", required=True, help="Outcome coin, e.g. '#12090'")
    place.add_argument("--direction", required=True, choices=["buy", "sell"], help="Order side")
    place.add_argument("--size", required=True, type=_decimal_arg, help="Order size")
    place.add_argument("--price", required=True, type=_decimal_arg, help="Limit price")
    place.add_argument(
        "--tif",
        choices=["gtc", "ioc", "alo"],
        default="gtc",
        help="Time-in-force (default gtc)",
    )
    place.add_argument("--reduce-only", action="store_true", help="Mark the order reduce-only")
    place.add_argument("--cloid", default=None, help="Client order id, 0x + 32 hex")
    args = parser.parse_args(argv)
    _place(args)


if __name__ == "__main__":
    main(sys.argv[1:])
