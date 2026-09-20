"""Entry point: dual-venue book ingest plus arb detection, driven by a superset TOML config.

Loads the TOML config (optional venue sections, ``[arb]`` detector defaults and
``[[pairs]]`` whose legs must reference subscribed instruments), validates it
fail-fast and logs the resolved instruments and pairs. With ``--dry-run`` it
stops there; otherwise it composes the venue feeds/books and the
``ArbDetectService`` on one bus — the detector keeps the latest book per pair
asset and publishes ``ArbSignal`` when a pair's long condition fires.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb.config import ConfigError, ResolvedArb, load_config, resolve
from src.common.logs import setup_logging
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.strategies.arb.service import ArbDetectService
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.feed import L2Feed
from src.venues.polymarket.book import ClobBookService
from src.venues.polymarket.feed import ClobMarketFeed

USAGE = "usage: uv run python -m script.arb <config.toml> [--dry-run]"

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the config, logs stay scannable."""


def _preview_id(asset: str) -> str:
    """Truncate one instrument id to ``_ID_PREVIEW_CHARS`` with an ellipsis.

    Args:
        asset: Instrument id to log.

    Returns:
        The id, or its prefix with an ellipsis when longer than the preview length.
    """
    return asset if len(asset) <= _ID_PREVIEW_CHARS else f"{asset[:_ID_PREVIEW_CHARS]}…"


def _preview(ids: Sequence[str]) -> str:
    """Format ids for logging, truncating each to ``_ID_PREVIEW_CHARS``.

    Args:
        ids: Resolved ids of one venue.

    Returns:
        Comma-joined preview, e.g. ``1054246572445545…, 3494535839969406…``.
    """
    return ", ".join(_preview_id(i) for i in ids)


def _log_dry_run(resolved: ResolvedArb) -> None:
    """Log the resolved instruments and pairs so the config state is human-verifiable.

    Args:
        resolved: Validated arb inputs with ``[arb]`` defaults applied.
    """
    logger.info(
        "polymarket: {} asset(s): {}",
        len(resolved.polymarket_assets),
        _preview(resolved.polymarket_assets),
    )
    logger.info(
        "hyperliquid: {} coin(s): {}",
        len(resolved.hyperliquid_coins),
        _preview(resolved.hyperliquid_coins),
    )
    for pair in resolved.pairs:
        legs = ", ".join(
            f"{leg.venue}:{_preview_id(leg.asset_id)} x{leg.weight}" for leg in pair.legs
        )
        logger.info(
            "pair {}: {} target={} edge={} cooldown_ms={} min_size={} max_size={} legs=[{}]",
            pair.id,
            pair.condition,
            pair.target,
            pair.edge,
            pair.cooldown_ms,
            pair.min_size,
            pair.max_size,
            legs,
        )
    logger.info("dry-run ok: config valid, no connections made")


def _wire(resolved: ResolvedArb) -> list[Service]:
    """Compose the arb pipeline: one bus, the detector and the configured venues' services.

    Args:
        resolved: Validated arb inputs; each venue section present becomes a
            feed/book service pair, and every pair leg references one of them.

    Returns:
        Services in start order (detector first, mirroring the sink-first
        ingest wiring); ``run_all`` shuts them down in reverse.
    """
    bus = EventBus()
    detector = ArbDetectService(bus, resolved.pairs)
    services: list[Service] = [detector]
    if resolved.polymarket_assets:
        services.append(ClobBookService(list(resolved.polymarket_assets), bus))
        services.append(ClobMarketFeed(resolved.polymarket_assets, bus))
    if resolved.hyperliquid_coins:
        services.append(OutcomeBookService(list(resolved.hyperliquid_coins), bus))
        services.append(L2Feed(resolved.hyperliquid_coins, bus))
    return services


def main(argv: list[str]) -> None:
    """Load and validate the config; with ``--dry-run`` log the resolved state, else run.

    Args:
        argv: Config path plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: Exit 1 on a malformed config.
    """
    setup_logging("arb")
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the arb TOML config")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the config, log the resolved state and exit without connecting",
    )
    args = parser.parse_args(argv)
    try:
        resolved = resolve(load_config(args.config))
    except ConfigError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if args.dry_run:
        _log_dry_run(resolved)
        return
    services = _wire(resolved)
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
