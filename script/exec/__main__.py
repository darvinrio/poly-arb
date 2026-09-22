"""Entry point: manually place and cancel Hyperliquid HIP-4 outcome orders.

The CLI is the human-verifiable surface for the execution SDK. Task 1 ships the
offline ``place --dry-run`` path: the standardized order is validated against
the HIP-4 grid and the converted ``a/b/p/s/r/t/c`` wire fields are logged, with
no network access. Task 2 adds ``--selfcheck``, which signs a fixed action with
the configured key and proves the recovered signer matches that key offline.
Live placement and cancels are wired in later steps of
``spec/010-hyperliquid-order-execution.md``.
"""

import argparse
import sys
from decimal import Decimal, InvalidOperation
from typing import Final

from loguru import logger

from script.exec.config import load_account
from src.common.logs import setup_logging
from src.execution.client import ExecutionError
from src.execution.models import Direction, StandardOrder, TimeInForce
from src.venues.hyperliquid.execution import convert_order, order_action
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


def _place(args: argparse.Namespace) -> None:
    """Build, validate and (dry-run) convert a place command.

    Args:
        args: Parsed ``place`` arguments.

    Raises:
        SystemExit: If validation fails or live placement is requested.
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
    try:
        wire = convert_order(order)
    except ExecutionError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if not args.dry_run:
        logger.error("live placement is not implemented yet; re-run with --dry-run")
        raise SystemExit(1)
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
