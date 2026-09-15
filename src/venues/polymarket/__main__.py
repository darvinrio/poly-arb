"""Entry point: maintain and publish Polymarket CLOB books for the given asset ids."""

import argparse
import asyncio
import sys
from pathlib import Path

from loguru import logger

from src.common.logs import setup_logging
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet.service import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
from src.venues.polymarket.book import ClobBookService
from src.venues.polymarket.feed import ClobMarketFeed
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

USAGE = "usage: uv run python -m src.venues.polymarket <asset_id> [<asset_id> ...] [--flush-rows N]"


def main(argv: list[str]) -> None:
    """Stream the CLOB market feed, maintain books, publish them to the bus and record to parquet.

    Args:
        argv: Asset ids to subscribe to plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: If no asset ids are given.
    """
    setup_logging("polymarket")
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
    sink = ParquetSink(
        bus,
        [
            (StampedBookEvent, "polymarket_book"),
            (StampedPriceChangeEvent, "polymarket_price_change"),
            (Book, "book"),
        ],
        out_dir=Path(DATA_DIR),
        flush_rows=args.flush_rows,
    )
    book = ClobBookService(args.assets, bus)
    feed = ClobMarketFeed(args.assets, bus)
    services: list[Service] = [sink, book, feed]
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
