"""Entry point: maintain and publish HIP-4 outcome books for the given outcome encodings."""

import argparse
import asyncio
import sys
from pathlib import Path

from loguru import logger

from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.feed import L2Feed
from src.venues.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)

USAGE = (
    "usage: uv run python -m src.venues.hyperliquid <outcome_encoding> [<outcome_encoding> ...]"
    " [--flush-rows N]"
)


def _normalize_coin(arg: str) -> str:
    """Normalize an outcome encoding argument to its ``#<encoding>`` coin form.

    Args:
        arg: Raw argument, either ``<encoding>`` or ``#<encoding>``, where the
            encoding is ``10 * outcome_id + side``.

    Returns:
        The normalized coin, e.g. ``19251`` or ``#19251`` -> ``#19251``.

    Raises:
        ValueError: If the argument is not a non-negative integer encoding.
    """
    raw = arg.removeprefix("#")
    try:
        encoding = int(raw)
    except ValueError:
        raise ValueError(f"outcome encoding must be an integer: {arg!r}") from None
    if encoding < 0:
        raise ValueError(f"outcome encoding must be >= 0: {arg!r}")
    return f"#{encoding}"


def main(argv: list[str]) -> None:
    """Stream the HIP-4 outcome feed, maintain books, publish them to the bus and record to parquet.

    Args:
        argv: Outcome encodings to subscribe to plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: If no encodings are given or an encoding is invalid.
    """
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("coins", nargs="+", help="Outcome encodings to subscribe to")
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Rows per parquet partition before rotation (default {DEFAULT_FLUSH_ROWS})",
    )
    args = parser.parse_args(argv)
    try:
        coins = [_normalize_coin(arg) for arg in args.coins]
    except ValueError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    bus = EventBus()
    sink = ParquetSink(
        bus,
        [
            (StampedL2Snapshot, "hyperliquid_l2_snapshot"),
            (StampedL2Update, "hyperliquid_l2_update"),
            (StampedL2BookSnapshot, "hyperliquid_l2_book_snapshot"),
            (Book, "book"),
        ],
        out_dir=Path(DATA_DIR),
        flush_rows=args.flush_rows,
    )
    book = OutcomeBookService(coins, bus)
    feed = L2Feed(coins, on_event=bus.publish)
    services: list[Service] = [sink, book, feed]
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
