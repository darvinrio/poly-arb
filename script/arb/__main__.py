"""Entry point: dual-venue book ingest plus arb detection, driven by a superset TOML config.

Loads the TOML config (optional venue sections, ``[arb]`` detector defaults and
``[[pairs]]`` whose legs must reference subscribed instruments), validates it
fail-fast and logs the resolved instruments and pairs so the config state is
human-verifiable. This step is validation-only; the detector and sink wiring
are composed here once they land.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb.config import ConfigError, ResolvedArb, load_config, resolve
from src.common.logs import setup_logging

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


def main(argv: list[str]) -> None:
    """Load and validate the config and log the resolved instruments and pairs.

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
    _log_dry_run(resolved)
    if not args.dry_run:
        logger.info("detector wiring not wired yet — this run validated the config only")


if __name__ == "__main__":
    main(sys.argv[1:])
