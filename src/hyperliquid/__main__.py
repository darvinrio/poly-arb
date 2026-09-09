"""Entry point: maintain and publish HIP-4 outcome books for the given outcome encodings."""

import argparse
import asyncio
import sys
from contextlib import suppress
from pathlib import Path

from loguru import logger

from src.common.models import Book
from src.event_stream.bus import EventBus
from src.event_stream.parquet_sink import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
from src.hyperliquid.book import OutcomeBookService
from src.hyperliquid.feed import L2Feed
from src.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)

USAGE = (
    "usage: uv run python -m src.hyperliquid <outcome_encoding> [<outcome_encoding> ...]"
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


async def _run(feed: L2Feed, service: OutcomeBookService, sink: ParquetSink) -> None:
    """Run the feed while the book service and the sink pump events off the bus.

    Args:
        feed: L2 feed that publishes stamped events to the bus.
        service: Book service subscribed to stamped feed events on the bus.
        sink: Parquet sink draining all bus events into per-partition files.
    """
    pump = asyncio.create_task(service.pump())
    sink.start()
    try:
        await feed.run()
    finally:
        pump.cancel()
        with suppress(asyncio.CancelledError):
            await pump
        await sink.shutdown()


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
    service = OutcomeBookService(coins, bus)
    feed = L2Feed(coins, on_event=bus.publish)
    sink = ParquetSink(
        bus.subscribe(),
        [
            (StampedL2Snapshot, "hyperliquid_l2_snapshot"),
            (StampedL2Update, "hyperliquid_l2_update"),
            (StampedL2BookSnapshot, "hyperliquid_l2_book_snapshot"),
            (Book, "book"),
        ],
        out_dir=Path(DATA_DIR),
        flush_rows=args.flush_rows,
    )
    try:
        asyncio.run(_run(feed, service, sink))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
