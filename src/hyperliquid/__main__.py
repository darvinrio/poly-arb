"""Entry point: stream Hyperliquid HIP-4 outcome L2 books for the given outcome encodings."""

import asyncio
import sys

from loguru import logger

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


def main(argv: list[str]) -> None:
    """Stream the HIP-4 outcome L2 feed for the given encodings.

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
    feed = L2Feed(coins)
    try:
        asyncio.run(feed.run())
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
