"""Entry point: HIP-4 outcome market discovery — venue counts and market listing."""

import argparse
import asyncio
import sys

import httpx
import msgspec
from loguru import logger

from src.hip4.meta import (
    ALL_VENUES,
    DEFAULT_VENUES,
    ENV_MAINNET,
    ENV_TESTNET,
    MarketMeta,
    OutcomeMeta,
    fetch_outcome_meta,
    select_markets,
    venue_counts,
)


def _parse_venues(spec: str) -> frozenset[str] | None:
    """Parse a comma-separated venue list into a filter set.

    Args:
        spec: Comma-separated venue names, or ``all`` for every venue.

    Returns:
        The venue set, or None when ``all`` is requested.

    Raises:
        SystemExit: If the list contains no venue names.
    """
    names = frozenset(name.strip() for name in spec.split(",") if name.strip())
    if not names:
        logger.error("no venue names in '{}'", spec)
        raise SystemExit(1)
    if ALL_VENUES in names:
        return None
    return names


def _expiry_label(market: MarketMeta) -> str:
    """Return the raw expiry/time description field, or ``-`` when absent.

    Args:
        market: The resolved market to label.

    Returns:
        The raw ``YYYYMMDD-HHMM`` string from the description, or ``-``.
    """
    return market.description_fields.get("time") or market.description_fields.get("expiry") or "-"


def _list_venues(meta: OutcomeMeta) -> None:
    """Log outcome counts per venue, largest first.

    Args:
        meta: The full outcomeMeta discovery response.
    """
    counts = venue_counts(meta)
    logger.info("venue counts across {} outcome(s):", len(meta.outcomes))
    for venue, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        logger.info("  {}: {}", venue, count)


def _list_markets(meta: OutcomeMeta, venues: frozenset[str] | None) -> None:
    """Log every market matching the venue filter with its sides.

    Args:
        meta: The full outcomeMeta discovery response.
        venues: Venue names to keep, or None for every venue.
    """
    markets = select_markets(meta, venues)
    label = "all venues" if venues is None else ", ".join(sorted(venues))
    logger.info("{} outcome(s) for venue(s): {}", len(markets), label)
    for market in markets:
        sides = ", ".join(f"{side.side_index}:{side.name}({side.coin})" for side in market.sides)
        logger.info(
            "outcome={} venue={} quote={} sides=[{}] name={} expiry={}",
            market.outcome_id,
            market.venue,
            market.quote_token,
            sides,
            market.name,
            _expiry_label(market),
        )


def main(argv: list[str]) -> None:
    """Discover HIP-4 markets: list venue counts or list filtered outcomes.

    Args:
        argv: Command line arguments (usually sys.argv[1:]).

    Raises:
        SystemExit: On invalid arguments or a failed discovery fetch.
    """
    parser = argparse.ArgumentParser(prog="src.hip4", description="HIP-4 outcome market discovery")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--list-venues", action="store_true", help="print outcome counts per venue")
    group.add_argument(
        "--venues",
        default=DEFAULT_VENUES,
        help='comma-separated venue filter, e.g. "out", "out,skew" or "all" (default: out)',
    )
    parser.add_argument("--env", choices=(ENV_MAINNET, ENV_TESTNET), default=ENV_MAINNET)
    args = parser.parse_args(argv)

    try:
        meta = asyncio.run(fetch_outcome_meta(args.env))
    except (httpx.HTTPError, msgspec.DecodeError) as exc:
        logger.error("discovery failed: {}", exc)
        raise SystemExit(1) from exc

    if args.list_venues:
        _list_venues(meta)
    else:
        _list_markets(meta, _parse_venues(args.venues))


if __name__ == "__main__":
    main(sys.argv[1:])
