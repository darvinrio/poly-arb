"""Entry point: maintain and publish Polymarket CLOB books for the given asset ids."""

import argparse
import asyncio
import sys
from contextlib import suppress
from pathlib import Path

from loguru import logger

from src.common.models import Book
from src.event_stream.bus import EventBus
from src.event_stream.parquet_sink import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
from src.polymarket.book import ClobBookService
from src.polymarket.feed import ClobMarketFeed
from src.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

USAGE = "usage: uv run python -m src.polymarket <asset_id> [<asset_id> ...] [--flush-rows N]"


async def _run(feed: ClobMarketFeed, service: ClobBookService, sink: ParquetSink) -> None:
    """Run the feed while the book service and the sink pump events off the bus.

    Args:
        feed: Market feed that publishes stamped events to the bus.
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
    """Stream the CLOB market feed, maintain books, publish them to the bus and record to parquet.

    Args:
        argv: Asset ids to subscribe to plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: If no asset ids are given.
    """
    if not argv:
        logger.error(USAGE)
        raise SystemExit(1)
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("assets", nargs="+", help="ERC-1155 token ids to subscribe to")
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Rows per parquet partition before rotation (default {DEFAULT_FLUSH_ROWS})",
    )
    args = parser.parse_args(argv)
    bus = EventBus()
    service = ClobBookService(args.assets, bus)
    feed = ClobMarketFeed(args.assets, on_event=bus.publish)
    sink = ParquetSink(
        bus.subscribe(),
        [
            (StampedBookEvent, "polymarket_book"),
            (StampedPriceChangeEvent, "polymarket_price_change"),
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
