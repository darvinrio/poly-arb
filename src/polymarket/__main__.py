"""Entry point: stream raw Polymarket CLOB market events for given asset ids."""

import asyncio
import sys

from loguru import logger

from src.polymarket.feed import ClobMarketFeed

USAGE = "usage: uv run python -m src.polymarket <asset_id> [<asset_id> ...]"


def main(argv: list[str]) -> None:
    """Run the CLOB market feed for the asset ids given on the command line.

    Args:
        argv: Asset ids to subscribe to (usually sys.argv[1:]).

    Raises:
        SystemExit: If no asset ids are given.
    """
    if not argv:
        logger.error(USAGE)
        raise SystemExit(1)
    try:
        asyncio.run(ClobMarketFeed(argv).run())
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
