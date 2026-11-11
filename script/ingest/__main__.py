"""Entry point: ingest both venues into one parquet tree, driven by a TOML config.

Loads the TOML config (Polymarket token ids and Hyperliquid outcome encodings as
independent lists), validates it fail-fast, logs the hard-coded limit warnings,
and either stops there (``--dry-run``) or composes the dual-venue services.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

from script.ingest.config import ConfigError, ResolvedIngest, load_config, resolve
from src.common.logs import setup_logging
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet.service import (
    DATA_DIR,
    DEFAULT_FLUSH_INTERVAL_S,
    DEFAULT_FLUSH_ROWS,
    DEFAULT_PARTITION_S,
    ParquetSink,
)
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.feed import L2Feed
from src.venues.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)
from src.venues.polymarket.book import ClobBookService
from src.venues.polymarket.feed import ClobMarketFeed
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

USAGE = (
    "usage: uv run python -m script.ingest <config.toml> [--flush-rows N]"
    " [--bucket-s S] [--flush-interval-s S] [--dry-run]"
)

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


def _wire(
    resolved: ResolvedIngest,
    flush_rows: int,
    bucket_s: int = DEFAULT_PARTITION_S,
    flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
) -> list[Service]:
    """Compose the dual-venue ingest pipeline: one bus, one sink, four venue services.

    Args:
        resolved: Validated, deduped and normalized venue id lists.
        flush_rows: Sink-wide buffered-row budget before a flush-all.
        bucket_s: Partition bucket width in seconds for the ``bucket=`` folder.
        flush_interval_s: Closed-bucket sweep cadence in seconds.

    Returns:
        Services in start order; ``run_all`` shuts them down in reverse.
    """
    bus = EventBus()
    sink = ParquetSink(
        bus,
        [
            (StampedBookEvent, "polymarket_book"),
            (StampedPriceChangeEvent, "polymarket_price_change"),
            (StampedL2Snapshot, "hyperliquid_l2_snapshot"),
            (StampedL2Update, "hyperliquid_l2_update"),
            (StampedL2BookSnapshot, "hyperliquid_l2_book_snapshot"),
            (Book, "book"),
        ],
        out_dir=Path(DATA_DIR),
        flush_rows=flush_rows,
        bucket_s=bucket_s,
        flush_interval_s=flush_interval_s,
    )
    pm_book = ClobBookService(list(resolved.polymarket_assets), bus)
    pm_feed = ClobMarketFeed(resolved.polymarket_assets, bus)
    hl_book = OutcomeBookService(list(resolved.hyperliquid_coins), bus)
    hl_feed = L2Feed(resolved.hyperliquid_coins, bus)
    return [sink, pm_book, pm_feed, hl_book, hl_feed]


def main(argv: list[str]) -> None:
    """Load and validate the config; with ``--dry-run`` log the resolved ids, else run ingest.

    Args:
        argv: Config path plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: Exit 1 on a malformed config.
    """
    setup_logging("ingest")
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the ingest TOML config")
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Sink-wide rows buffered before a full flush (default {DEFAULT_FLUSH_ROWS})",
    )
    parser.add_argument(
        "--bucket-s",
        type=int,
        default=DEFAULT_PARTITION_S,
        help=f"Partition bucket width in seconds (default {DEFAULT_PARTITION_S})",
    )
    parser.add_argument(
        "--flush-interval-s",
        type=int,
        default=DEFAULT_FLUSH_INTERVAL_S,
        help=f"Closed-bucket sweep cadence in seconds (default {DEFAULT_FLUSH_INTERVAL_S})",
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
    services = _wire(resolved, args.flush_rows, args.bucket_s, args.flush_interval_s)
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
