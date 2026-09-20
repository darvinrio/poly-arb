"""Entry point: dual-venue book ingest plus arb detection, driven by a superset TOML config.

Loads the TOML config (optional venue sections, ``[arb]`` detector defaults and
``[[pairs]]`` whose legs must reference subscribed instruments), validates it
fail-fast and logs the resolved instruments and pairs. With ``--dry-run`` it
stops there; otherwise it composes the venue feeds/books, the parquet sink and
the ``ArbDetectService`` on one bus — the sink files books under ``data/book/``
and fired signals under ``data/arb_signal/`` while the detector keeps the
latest book per pair asset and publishes ``ArbSignal`` when a pair's long
condition fires. ``--test-alert`` wires the sinks alone, publishes one
synthetic signal and shuts down with a flush, so the sink path verifies
end-to-end without waiting for a real arb.
"""

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final

from loguru import logger

from script.arb.config import ConfigError, ResolvedArb, load_config, resolve
from src.common.logs import setup_logging
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.sinks.parquet.service import DATA_DIR, DEFAULT_FLUSH_ROWS, ParquetSink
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


def _wire(
    resolved: ResolvedArb, flush_rows: int, *, sinks_only: bool
) -> tuple[EventBus, list[Service]]:
    """Compose the arb pipeline: one bus, the parquet sink, the detector and the venues.

    Args:
        resolved: Validated arb inputs; each venue section present becomes a
            feed/book service pair, and every pair leg references one of them.
        flush_rows: Rows per parquet partition before rotation.
        sinks_only: Skip the detector and venue connections (test-alert mode);
            only the parquet sink is wired, so a single publish verifies the
            sink path end-to-end.

    Returns:
        The bus and the services in start order (sink first, mirroring the
        sink-first ingest wiring); ``run_all`` shuts them down in reverse.
    """
    bus = EventBus()
    sink = ParquetSink(
        bus,
        [(Book, "book"), (ArbSignal, "arb_signal")],
        out_dir=DATA_DIR,
        flush_rows=flush_rows,
    )
    services: list[Service] = [sink]
    if sinks_only:
        return bus, services
    services.append(ArbDetectService(bus, resolved.pairs))
    if resolved.polymarket_assets:
        services.append(ClobBookService(list(resolved.polymarket_assets), bus))
        services.append(ClobMarketFeed(resolved.polymarket_assets, bus))
    if resolved.hyperliquid_coins:
        services.append(OutcomeBookService(list(resolved.hyperliquid_coins), bus))
        services.append(L2Feed(resolved.hyperliquid_coins, bus))
    return bus, services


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


async def _run_test_alert(bus: EventBus, signal: ArbSignal, services: Sequence[Service]) -> None:
    """Start the wired sinks, publish one synthetic signal and shut down with a flush.

    Unlike ``run_all`` there is no fail-fast loop: the driver stops the run
    tasks itself once the signal is buffered, so the sink's shutdown flush
    writes the row and the process exits 0 — one command, one row.

    Args:
        bus: The bus the sinks are wired to; the CLI publishes directly since
            it is not itself a service.
        signal: The synthetic signal to publish.
        services: The sinks-only wiring from ``_wire``; run in start order,
            shut down in reverse.
    """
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
        help="Wire the sinks only, publish one synthetic ArbSignal, flush and exit",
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
    bus, services = _wire(resolved, args.flush_rows, sinks_only=args.test_alert)
    run_coro = (
        _run_test_alert(bus, _test_signal(resolved), services)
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
