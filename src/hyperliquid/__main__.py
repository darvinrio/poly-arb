"""Entry point: maintain and publish HIP-4 outcome books for the given outcome encodings."""

import asyncio
import sys
from contextlib import suppress

from loguru import logger

from src.event_stream.bus import EventBus
from src.hyperliquid.book import OutcomeBookService
from src.hyperliquid.feed import L2Feed

USAGE = "usage: uv run python -m src.hyperliquid <outcome_encoding> [<outcome_encoding> ...]"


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


async def _run(feed: L2Feed, service: OutcomeBookService) -> None:
    """Run the feed while the book service pumps stamped events off the bus.

    Args:
        feed: L2 feed that publishes stamped events to the bus.
        service: Book service subscribed to stamped feed events on the bus.
    """
    pump = asyncio.create_task(service.pump())
    try:
        await feed.run()
    finally:
        pump.cancel()
        with suppress(asyncio.CancelledError):
            await pump


def main(argv: list[str]) -> None:
    """Stream the HIP-4 outcome feed, maintain books and publish them to the bus.

    Args:
        argv: Outcome encodings to subscribe to (usually sys.argv[1:]).

    Raises:
        SystemExit: If no encodings are given or an encoding is invalid.
    """
    if not argv:
        logger.error(USAGE)
        raise SystemExit(1)
    try:
        coins = [_normalize_coin(arg) for arg in argv]
    except ValueError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    bus = EventBus()
    service = OutcomeBookService(coins, bus)
    feed = L2Feed(coins, on_event=bus.publish)
    try:
        asyncio.run(_run(feed, service))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
