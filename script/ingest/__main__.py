"""Entry point: ingest both venues into one parquet tree, driven by a TOML config.

Loads the TOML config (Polymarket token ids and Hyperliquid outcome encodings as
independent lists), validates it fail-fast, logs the hard-coded limit warnings,
and either stops there (``--dry-run``) or composes the dual-venue services.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

from script.ingest.config import ConfigError, ResolvedIngest, load_config, resolve
from src.sinks.parquet import DEFAULT_FLUSH_ROWS

USAGE = "usage: uv run python -m script.ingest <config.toml> [--flush-rows N] [--dry-run]"

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the config, logs stay scannable."""


def _preview(ids: Sequence[str]) -> str:
    """Format ids for logging, truncating each to ``_ID_PREVIEW_CHARS`` with an ellipsis.

    Args:
        ids: Resolved ids of one venue.

    Returns:
        Comma-joined preview, e.g. ``1054246572445545…, 3494535839969406…``.
    """
    return ", ".join(i if len(i) <= _ID_PREVIEW_CHARS else f"{i[:_ID_PREVIEW_CHARS]}…" for i in ids)


def _log_dry_run(resolved: ResolvedIngest) -> None:
    """Log the resolved ingest inputs so the config state is human-verifiable.

    Args:
        resolved: Validated, deduped and normalized venue id lists.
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
    logger.info("dry-run ok: config valid, no connections made")


def main(argv: list[str]) -> None:
    """Load and validate the config; with ``--dry-run`` log the resolved ids, else run ingest.

    Args:
        argv: Config path plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: Exit 1 on a malformed config or a live run before wiring lands.
    """
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the ingest TOML config")
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Rows per parquet partition before rotation (default {DEFAULT_FLUSH_ROWS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the config, log the resolved ids and exit without connecting",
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
    logger.error("live ingest wiring not implemented yet (spec 006 task 2); use --dry-run")
    raise SystemExit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
