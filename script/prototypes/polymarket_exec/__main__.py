"""Entry point: manually place and cancel Polymarket CLOB orders.

The CLI is the human-verifiable surface for the Polymarket execution SDK.
``--selfcheck`` builds a fixed nested ``TypedDataSign`` with the configured EOA
and Deposit Wallet, signs it, appends the ERC-7739 trailer, strips the trailer
and recovers the EOA offline — proving the hardest signing path without touching
the network. ``place`` and ``cancel`` are added in later spec tasks.
"""

import argparse
import sys
from decimal import Decimal
from typing import Final

from loguru import logger

from script.prototypes.polymarket_exec.config import load_account, load_wallet
from src.common.logs import setup_logging
from src.execution.client import ExecutionError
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

USAGE = "usage: uv run python -m script.prototypes.polymarket_exec --selfcheck"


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
    parser.parse_args(argv)


if __name__ == "__main__":
    main(sys.argv[1:])
