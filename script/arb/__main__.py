"""Entry point: dual-venue book ingest plus arb detection, driven by a superset TOML config.

Loads the TOML config (optional venue sections, ``[arb]`` detector defaults and
``[[pairs]]`` whose legs must reference subscribed instruments), validates it
fail-fast and logs the resolved instruments and pairs. With ``--dry-run`` it
stops there; otherwise it composes the venue feeds/books, the parquet sink, the
telegram sink and the ``ArbDetectService`` on one bus — the sink files books
under ``data/book/`` and fired signals under ``data/arb_signal/`` while
telegram posts a rendered ``ArbSignal`` to the configured chat and the detector
keeps the latest book per pair asset and publishes ``ArbSignal`` when a pair's
long condition fires. Telegram is disabled with a warning when its credentials
are unconfigured. ``--test-alert`` wires the sinks alone, publishes one
synthetic signal, waits for the telegram send to confirm and shuts down with a
flush, so the sink paths verify end-to-end without waiting for a real arb.
"""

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


def make_signal_formatter(resolved: ResolvedArb) -> Callable[[ArbSignal], str]:
    """Build an ``ArbSignal`` formatter with frozen leg names.

    Args:
        resolved: Validated config carrying optional leg names.

    Returns:
        A callable rendering one signal as an HTML table message.
    """
    names = leg_name_map(resolved.pairs)

    def render(event: ArbSignal) -> str:
        return format_signal(event, names)

    return render


def format_signal(event: ArbSignal, names: Mapping[tuple[str, str], str] | None = None) -> str:
    """Format an ``ArbSignal`` as a header plus one leg row per instrument.

    Args:
        event: The fired arb signal to render.
        names: Optional display names; missing legs fall back to id previews.

    Returns:
        The escaped pair summary followed by a fixed-width ``<pre>`` table.
    """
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
    """Wire the telegram sink with the ``ArbSignal`` formatter, or None when unconfigured.

    The sink's credentials module raises ``RuntimeError`` at import when
    ``TELEGRAM_API_TOKEN``/``TELEGRAM_CHAT_ID`` are unset, so the import is
    deferred here: an unconfigured environment disables the sink with a
    warning instead of failing every command, ``--dry-run`` included.

    Args:
        bus: Event bus to subscribe on.
        resolved: Validated config supplying the leg names.

    Returns:
        The wired telegram service, or None when credentials are missing.
    """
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
    """Compose the arb pipeline: one bus, the sinks, the detector and the venues.

    Args:
        resolved: Validated arb inputs; each venue section present becomes a
            feed/book service pair, and every pair leg references one of them.
        flush_rows: Rows per parquet partition before rotation.
        sinks_only: Skip the detector and venue connections (test-alert mode);
            only the sinks are wired (parquet, plus telegram when configured),
            so a single publish verifies the sink paths end-to-end.

    Returns:
        The bus, the services in start order (sinks first, mirroring the
        sink-first ingest wiring; ``run_all`` shuts them down in reverse) and
        the telegram service for the test-alert send confirmation — None when
        telegram is unconfigured.
    """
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
    """Build one synthetic ArbSignal from the first pair for the ``--test-alert`` path.

    Every leg prices at a uniform ask ``cost / Σweight`` with ``cost`` just
    inside the pair's fire boundary (``(target − edge) × _TEST_DISCOUNT``), and
    sizes so ``min_i(size_i / weight_i)`` equals the pair's ``min_size`` — the
    same conventions a real fire reports. Stamps are the local clock. The
    payload exercises the sink schema (Decimal pricing, nested legs), not any
    real market state.

    Args:
        resolved: Validated arb inputs; pairs are non-empty by validation, so
            the first pair supplies the ids, target, edge and legs.

    Returns:
        A synthetic signal mirroring the first pair's legs.
    """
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
    """Start the wired sinks, publish one synthetic signal and shut down with a flush.

    Unlike ``run_all`` there is no fail-fast loop: the driver stops the run
    tasks itself once the sinks have taken the signal, so the sink's shutdown
    flush writes the row and the process exits 0 — one command, one row, one
    message. The telegram send has no completion callback, so the driver
    confirms it via the service's success log line: a loguru watch is installed
    before the publish (so a fast send cannot slip past), awaited with a
    bounded timeout and removed before shutdown. An unconfigured telegram skips
    the wait with a warning; a timeout warns instead of failing, since the
    send error itself is already logged by the service.

    Args:
        bus: The bus the sinks are wired to; the CLI publishes directly since
            it is not itself a service.
        signal: The synthetic signal to publish.
        services: The sinks-only wiring from ``_wire``; run in start order,
            shut down in reverse.
        telegram: The wired telegram service, or None when unconfigured.
    """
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
    """Load and validate the config; then dry-run, run live or fire one test alert.

    Args:
        argv: Config path plus optional flags (usually sys.argv[1:]).

    Raises:
        SystemExit: Exit 1 on a malformed config.
    """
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
