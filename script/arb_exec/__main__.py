"""Entry point: dual-venue observation for the production arbitrage execution demo.

Loads the arb-execution TOML (a strict superset of the detector config: venue
subscriptions, ``[arb]`` detector defaults, ``[[pairs]]``, plus the
``[execution]`` notional target and signal-age limit and one fixed Polymarket
``tick_size``/``neg_risk`` entry per configured asset) and validates it
fail-fast. ``--validate`` logs every resolved input and exits without connecting.

Otherwise the command runs the observation pipeline: both configured venue feeds
and book services, the shared ``ArbDetectService``, the new
``ArbExecutionService`` (one planned report per fired signal, no order and no
venue client), the parquet sink over all stamped venue events plus ``Book``,
``ArbSignal`` and ``ExecutionReport``, and the telegram sink for signals and
reports. Telegram is disabled with a warning when its credentials are
unconfigured. ``--dry-run`` requests that observation pipeline explicitly; it is
also the default. ``--test-alert`` and ``--arm`` arrive in the later staged
tasks of the spec.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb_exec.config import ConfigError, ResolvedArbExec, load_config, resolve
from src.common.logs import setup_logging
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet.service import DATA_DIR, DEFAULT_FLUSH_ROWS, ModelSpec, ParquetSink
from src.strategies.arb.models import ArbSignal
from src.strategies.arb.service import ArbDetectService
from src.strategies.arb_exec.models import ExecutionReport
from src.strategies.arb_exec.service import ArbExecutionService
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

USAGE: Final[str] = (
    "usage: uv run python -m script.arb_exec <config.toml>"
    " [--validate] [--dry-run] [--flush-rows N]"
)

_ID_PREVIEW_CHARS: Final[int] = 16
"""Logged id prefix length; full ids stay in the config, logs stay scannable."""

_NO_VALUE: Final[str] = "-"
"""Telegram placeholder for a field an observation-mode report does not know yet."""

PARQUET_MODELS: Final[tuple[ModelSpec, ...]] = (
    (StampedBookEvent, "polymarket_book"),
    (StampedPriceChangeEvent, "polymarket_price_change"),
    (StampedL2Snapshot, "hyperliquid_l2_snapshot"),
    (StampedL2Update, "hyperliquid_l2_update"),
    (StampedL2BookSnapshot, "hyperliquid_l2_book_snapshot"),
    (Book, "book"),
    (ArbSignal, "arb_signal"),
    (ExecutionReport, "execution_report"),
)
"""Every dataset the observation run records, one folder per event model."""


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


def _text(value: Decimal | None) -> str:
    """Render an optional report quantity for a Telegram line.

    Args:
        value: Quantity from a report, or None when it is not known yet.

    Returns:
        The decimal text, or a dash when the quantity is unknown.
    """
    return _NO_VALUE if value is None else str(value)


def format_signal(event: ArbSignal) -> str:
    """Format an ``ArbSignal`` for Telegram: a pair summary plus one line per leg.

    Args:
        event: The fired arb signal to render.

    Returns:
        The message text: pair id, condition, cost, target, edge and size on
        the header, then each leg's venue, asset preview, ask, weight and size.
    """
    header = (
        f"ARB {event.condition} pair {event.pair_id} fired: cost={event.cost} "
        f"target={event.target} edge={event.edge} size={event.size}"
    )
    legs = [
        f"  {leg.venue} {_preview_id(leg.asset_id)}: ask={leg.price} x{leg.weight} size={leg.size}"
        for leg in event.legs
    ]
    return "\n".join([header, *legs])


def format_report(event: ExecutionReport) -> str:
    """Format an ``ExecutionReport`` for Telegram: the attempt plus one line per leg.

    Args:
        event: The execution report to render.

    Returns:
        The message text: pair id, status, size, notionals and the attempt
        error on the header, then each leg's venue, asset preview, status,
        price, request, fill numbers, normalized order id and own error.
    """
    header = (
        f"EXEC pair {event.pair_id} {event.status}: size={_text(event.requested_size)} "
        f"cheapest={_text(event.cheapest_leg_notional)} total={_text(event.total_notional)}"
    )
    if event.error is not None:
        header = f"{header} error={event.error}"
    legs = []
    for leg in event.legs:
        oid = leg.oid_text or _NO_VALUE
        line = (
            f"  {leg.venue} {_preview_id(leg.asset_id)}: {leg.status} price={_text(leg.price)} "
            f"size={_text(leg.requested_size)} notional={_text(leg.requested_notional)} "
            f"filled={_text(leg.filled_size)}@{_text(leg.avg_price)} oid={oid}"
        )
        legs.append(line if leg.error is None else f"{line} error={leg.error}")
    return "\n".join([header, *legs])


def _telegram(bus: EventBus) -> Service | None:
    """Wire the telegram sink for signals and reports, or None when unconfigured.

    The sink's credentials module raises ``RuntimeError`` at import when
    ``TELEGRAM_API_TOKEN``/``TELEGRAM_CHAT_ID`` are unset, so the import is
    deferred here: an unconfigured environment disables the sink with a
    warning instead of failing every command, ``--validate`` included.

    Args:
        bus: Event bus to subscribe on.

    Returns:
        The wired telegram service, or None when credentials are missing.
    """
    try:
        from src.sinks.telegram.service import TelegramService
    except RuntimeError as exc:
        logger.warning("telegram sink disabled: {}", exc)
        return None
    return TelegramService(bus, {ArbSignal: format_signal, ExecutionReport: format_report})


def _wire(resolved: ResolvedArbExec, flush_rows: int, out_dir: Path = DATA_DIR) -> list[Service]:
    """Compose the observation pipeline: one bus, the sinks, the strategies and the venues.

    No venue execution client is constructed here, so an observation run touches
    no private key, no credential and no order endpoint. A venue section that is
    absent contributes no services, so a Polymarket-only config opens no
    Hyperliquid connection.

    Args:
        resolved: Validated arb-execution inputs; each venue section present
            becomes a feed/book service pair, and every pair leg references one
            of them.
        flush_rows: Rows per parquet partition before rotation.
        out_dir: Root directory for recorded parquet partitions.

    Returns:
        The services in start order; ``run_all`` shuts them down in reverse.
    """
    bus = EventBus()
    sink = ParquetSink(bus, PARQUET_MODELS, out_dir=out_dir, flush_rows=flush_rows)
    telegram = _telegram(bus)
    services: list[Service] = [sink]
    if telegram is not None:
        services.append(telegram)
    services.append(ArbDetectService(bus, resolved.pairs))
    services.append(ArbExecutionService(bus))
    if resolved.polymarket_assets:
        services.append(ClobBookService(list(resolved.polymarket_assets), bus))
        services.append(ClobMarketFeed(resolved.polymarket_assets, bus))
    if resolved.hyperliquid_coins:
        services.append(OutcomeBookService(list(resolved.hyperliquid_coins), bus))
        services.append(L2Feed(resolved.hyperliquid_coins, bus))
    return services


def main(argv: Sequence[str]) -> None:
    """Load and validate the config; then exit on ``--validate`` or run the observation pipeline.

    Args:
        argv: Config path plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: Exit 1 on a malformed config.
    """
    setup_logging("arb_exec")
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the arb-execution TOML config")
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate the config, log every resolved input and exit without connecting",
    )
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Rows per parquet partition before rotation (default {DEFAULT_FLUSH_ROWS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Observation mode (the default): run feeds, detection and sinks, build no orders",
    )
    args = parser.parse_args(argv)
    try:
        resolved = resolve(load_config(args.config))
    except ConfigError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if args.validate:
        _log_validation(resolved)
        return
    logger.info(
        "observation mode{}: feeds, detection, parquet and telegram run; no venue execution client",
        " (--dry-run)" if args.dry_run else "",
    )
    services = _wire(resolved, args.flush_rows)
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
