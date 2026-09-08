"""Entry point: maintain and publish Polymarket CLOB books for the given asset ids."""

import asyncio
import sys

from loguru import logger

from src.event_stream.bus import EventBus
from src.polymarket.book import ClobBookService
from src.polymarket.feed import ClobMarketFeed

USAGE = "usage: uv run python -m src.polymarket <asset_id> [<asset_id> ...]"


def main(argv: list[str]) -> None:
    """Stream the CLOB market feed, maintain books and publish them to the bus.

    Args:
        argv: Asset ids to subscribe to (usually sys.argv[1:]).

    Raises:
        SystemExit: If no asset ids are given.
    """
    if not argv:
        logger.error(USAGE)
        raise SystemExit(1)
    bus = EventBus()
    service = ClobBookService(argv, bus)
    feed = ClobMarketFeed(argv, on_event=service.handle_event)
    try:
        asyncio.run(feed.run())
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
