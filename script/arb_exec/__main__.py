"""Standalone production-demo arbitrage execution command.

This task exposes only the offline configuration validator.  It deliberately
does not construct feeds, book services, execution clients, sinks or Telegram
handlers; later staged tasks add those connections after the operator reviews
this configuration surface.
"""

import argparse
import sys
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb_exec.config import ConfigError, ResolvedArbExec, load_config, resolve
from src.common.logs import setup_logging

USAGE: Final[str] = "usage: uv run python -m script.arb_exec <config.toml> --validate"
_ID_PREVIEW_CHARS: Final[int] = 16


def _preview_id(asset: str) -> str:
    """Shorten a long instrument id for a human-readable log line.

    Args:
        asset: Venue-native instrument id.

    Returns:
        The full id when short, otherwise a prefix and an ellipsis.
    """
    return asset if len(asset) <= _ID_PREVIEW_CHARS else f"{asset[:_ID_PREVIEW_CHARS]}…"


def _log_validation(resolved: ResolvedArbExec) -> None:
    """Log every validated execution input and resolved pair.

    Args:
        resolved: Fully validated offline configuration.
    """
    logger.info(
        "execution: leg_notional_target={} max_signal_age_ms={}",
        resolved.execution.leg_notional_target,
        resolved.execution.max_signal_age_ms,
    )
    logger.info(
        "polymarket: {} asset(s): {}",
        len(resolved.polymarket_assets),
        ", ".join(_preview_id(asset) for asset in resolved.polymarket_assets) or "none",
    )
    logger.info(
        "hyperliquid: {} coin(s): {}",
        len(resolved.hyperliquid_coins),
        ", ".join(resolved.hyperliquid_coins) or "none",
    )
    logger.info("polymarket metadata: {} entr(ies)", len(resolved.polymarket_metadata))
    for market in resolved.polymarket_markets:
        logger.info(
            "polymarket metadata: asset={} tick_size={} neg_risk={}",
            market.asset_id,
            market.tick_size,
            market.neg_risk,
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
    logger.info("validation ok: config valid, no connections made")


def main(argv: list[str]) -> None:
    """Validate one TOML file without opening any network connection.

    Args:
        argv: Config path followed by ``--validate``.

    Raises:
        SystemExit: If arguments are invalid or the config is rejected.
    """
    setup_logging("arb_exec")
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the arb-execution TOML config")
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate the config, log every resolved input and exit without connecting",
    )
    args = parser.parse_args(argv)
    if not args.validate:
        parser.error("task 1 requires --validate; live and observation wiring is not available yet")
    try:
        resolved = resolve(load_config(args.config))
    except ConfigError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    _log_validation(resolved)


if __name__ == "__main__":
    main(sys.argv[1:])
