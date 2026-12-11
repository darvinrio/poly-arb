"""Entry point: dual-venue book ingest plus arb detection, driven by a superset TOML config."""

import argparse
import asyncio
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb.config import ConfigError, ResolvedArb, leg_name_map, load_config, resolve
from src.common.logs import setup_logging
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet.service import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
from src.sinks.telegram.format import LegRow, escape_text, render_leg_table, venue_label
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb.service import ArbDetectService
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.feed import L2Feed
from src.venues.polymarket.book import ClobBookService
from src.venues.polymarket.feed import ClobMarketFeed

USAGE = (
    "usage: uv run python -m script.arb <config.toml> [--flush-rows N] [--dry-run] [--test-alert]"
)

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the config, logs stay scannable."""

_TEST_DISCOUNT: Final = Decimal("0.99")
"""Scales each synthetic leg ask so the signal's cost stays just inside the fire boundary."""

_TEST_ALERT_SETTLE_S: Final = 0.1
"""Seconds the test-alert driver waits after publishing so sinks route the signal into buffers."""

_TEST_ALERT_SEND_TIMEOUT_S: Final = 8.0
"""Bounded wait for the telegram success log before cancelling; the send is otherwise
unobservable from the composition root, and the timeout warns instead of failing."""

_TELEGRAM_SENT_MARK: Final = "telegram sent"
"""Substring of the telegram service's success log that confirms a completed send."""


def _preview_id(asset: str) -> str:
    """Truncate one instrument id to ``_ID_PREVIEW_CHARS`` with an ellipsis."""
    return asset if len(asset) <= _ID_PREVIEW_CHARS else f"{asset[:_ID_PREVIEW_CHARS]}…"


def _preview(ids: Sequence[str]) -> str:
    """Format ids for logging, truncating each to ``_ID_PREVIEW_CHARS``."""
    return ", ".join(_preview_id(i) for i in ids)


def _log_dry_run(resolved: ResolvedArb) -> None:
    """Log the resolved instruments and pairs so the config state is human-verifiable."""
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


def make_signal_formatter(resolved: ResolvedArb) -> Callable[[ArbSignal], str]:
    """Build an ``ArbSignal`` formatter with frozen leg names."""
    names = leg_name_map(resolved.pairs)

    def render(event: ArbSignal) -> str:
        return format_signal(event, names)

    return render


def format_signal(event: ArbSignal, names: Mapping[tuple[str, str], str] | None = None) -> str:
    """Format an ``ArbSignal`` as a header plus one leg row per instrument."""
    known = {} if names is None else names
    rows = [
        LegRow(
            name=known.get((leg.venue, leg.asset_id), _preview_id(leg.asset_id)),
            venue=venue_label(leg.venue),
            price=leg.price,
            shares=event.size * leg.weight,
            usd=event.size * leg.weight * leg.price,
            book_latency_ms=event.detected_ts_ms - leg.received_ts_ms,
        )
        for leg in event.legs
    ]
    latencies = [row.book_latency_ms for row in rows if row.book_latency_ms is not None]
    header = (
        f"ARB #{event.pair_id} {event.condition} | cost {event.cost:.4f} "
        f"< target {event.target:.4f} - edge {event.edge:.4f}"
    )
    table = render_leg_table(
        rows,
        total_shares=event.size,
        total_usd=event.cost * event.size,
        total_latency_ms=max(latencies) if latencies else None,
    )
    return f"{escape_text(header)}\n{table}"


def _telegram(bus: EventBus, resolved: ResolvedArb) -> Service | None:
    """Wire the telegram sink with the ``ArbSignal`` formatter, or None when unconfigured."""
    try:
        from src.sinks.telegram.service import HTML_PARSE_MODE, MessageFormatter, TelegramService
    except RuntimeError as exc:
        logger.warning("telegram sink disabled: {}", exc)
        return None
    return TelegramService(
        bus,
        {
            ArbSignal: MessageFormatter(
                formatter=make_signal_formatter(resolved), parse_mode=HTML_PARSE_MODE
            )
        },
    )


def _wire(
    resolved: ResolvedArb, flush_rows: int, *, sinks_only: bool
) -> tuple[EventBus, list[Service], Service | None]:
    """Compose the arb pipeline: one bus, the sinks, the detector and the venues."""
    bus = EventBus()
    sink = ParquetSink(
        bus,
        [(Book, "book"), (ArbSignal, "arb_signal")],
        out_dir=DATA_DIR,
        flush_rows=flush_rows,
    )
    telegram = _telegram(bus, resolved)
    services: list[Service] = [sink]
    if telegram is not None:
        services.append(telegram)
    if sinks_only:
        return bus, services, telegram
    services.append(ArbDetectService(bus, resolved.pairs))
    if resolved.polymarket_assets:
        services.append(ClobBookService(list(resolved.polymarket_assets), bus))
        services.append(ClobMarketFeed(resolved.polymarket_assets, bus))
    if resolved.hyperliquid_coins:
        services.append(OutcomeBookService(list(resolved.hyperliquid_coins), bus))
        services.append(L2Feed(resolved.hyperliquid_coins, bus))
    return bus, services, telegram


def _test_signal(resolved: ResolvedArb) -> ArbSignal:
    """Build one synthetic ArbSignal from the first pair for the ``--test-alert`` path."""
    pair = resolved.pairs[0]
    now_ms = time.time_ns() // 1_000_000
    cost = (pair.target - pair.edge) * _TEST_DISCOUNT
    price = cost / sum((leg.weight for leg in pair.legs), start=Decimal(0))
    legs = [
        SignalLeg(
            venue=leg.venue,
            asset_id=leg.asset_id,
            weight=leg.weight,
            price=price,
            size=pair.min_size * leg.weight,
            timestamp_ms=now_ms,
            received_ts_ms=now_ms,
        )
        for leg in pair.legs
    ]
    return ArbSignal(
        pair_id=pair.id,
        condition=pair.condition,
        target=pair.target,
        cost=cost,
        edge=pair.edge,
        size=pair.min_size,
        legs=legs,
        detected_ts_ms=now_ms,
    )


async def _run_test_alert(
    bus: EventBus, signal: ArbSignal, services: Sequence[Service], telegram: Service | None
) -> None:
    """Start the wired sinks, publish one synthetic signal and shut down with a flush."""
    tasks: list[asyncio.Task[None]] = []
    confirmed = asyncio.Event()

    def _on_sent(message: str) -> None:
        if _TELEGRAM_SENT_MARK in message:
            confirmed.set()

    watch = logger.add(_on_sent)
    try:
        tasks = [asyncio.create_task(s.run(), name=type(s).__name__) for s in services]
        await asyncio.sleep(0)
        bus.publish(signal)
        logger.info(
            "test alert published: pair_id={} cost={} target={} edge={} size={} legs={}",
            signal.pair_id,
            signal.cost,
            signal.target,
            signal.edge,
            signal.size,
            len(signal.legs),
        )
        await asyncio.sleep(_TEST_ALERT_SETTLE_S)
        if telegram is None:
            logger.warning("test alert: telegram sink disabled, chat check skipped")
        else:
            try:
                await asyncio.wait_for(confirmed.wait(), _TEST_ALERT_SEND_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    "test alert: telegram send not confirmed within {}s; check credentials/network",
                    _TEST_ALERT_SEND_TIMEOUT_S,
                )
    finally:
        logger.remove(watch)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for service in reversed(services):
            await service.shutdown()


def main(argv: list[str]) -> None:
    """Load and validate the config; then dry-run, run live or fire one test alert."""
    setup_logging("arb")
    parser = argparse.ArgumentParser(usage=USAGE)
    parser.add_argument("config", type=Path, help="Path to the arb TOML config")
    parser.add_argument(
        "--flush-rows",
        type=int,
        default=DEFAULT_FLUSH_ROWS,
        help=f"Rows per parquet partition before rotation (default {DEFAULT_FLUSH_ROWS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the config, log the resolved state and exit without connecting",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Wire the sinks only, publish one synthetic ArbSignal, await the send, flush and exit",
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
    bus, services, telegram = _wire(resolved, args.flush_rows, sinks_only=args.test_alert)
    run_coro = (
        _run_test_alert(bus, _test_signal(resolved), services, telegram)
        if args.test_alert
        else run_all(services)
    )
    try:
        ensure_sigint()
        asyncio.run(run_coro)
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
