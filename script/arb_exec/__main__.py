"""Entry point: dual-venue observation and mainnet execution for the arbitrage demo."""

import argparse
import asyncio
import fcntl
import importlib
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from itertools import cycle
from pathlib import Path
from typing import Final

from eth_account.signers.local import LocalAccount
from loguru import logger

from script.arb.config import ResolvedPair, leg_name_map
from script.arb_exec.config import ConfigError, ResolvedArbExec, load_config, resolve
from script.prototypes.hyperliquid_exec.config import PRIVATE_KEY_ENV as HL_KEY_ENV
from script.prototypes.hyperliquid_exec.config import load_account as load_hl_account
from script.prototypes.polymarket_exec.config import PRIVATE_KEY_ENV as PM_KEY_ENV
from script.prototypes.polymarket_exec.config import load_account, load_credentials, load_wallet
from src.common.logs import setup_logging
from src.common.models import Book, Venue
from src.core.bus import EventBus
from src.core.service import Service, ensure_sigint, run_all
from src.execution.client import ExecutionClient, ExecutionError
from src.sinks.parquet.service import (
    DATA_DIR,
    DEFAULT_FLUSH_INTERVAL_S,
    DEFAULT_FLUSH_ROWS,
    DEFAULT_PARTITION_S,
    ModelSpec,
    ParquetSink,
)
from src.sinks.telegram.format import LegRow, escape_text, render_leg_table, venue_label
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb.service import ArbDetectService
from src.strategies.arb_exec.lifecycle import LegLifecycleEvent, PairLifecycleEvent
from src.strategies.arb_exec.models import ExecutionReport, ExposureReport
from src.strategies.arb_exec.service import (
    ArbExecutionService,
    BalanceSeedError,
    ExposureNotFlatError,
    ExposureSeedError,
)
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.execution import HyperliquidExecutionClient
from src.venues.hyperliquid.feed import L2Feed
from src.venues.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)
from src.venues.polymarket.book import ClobBookService
from src.venues.polymarket.execution import (
    FixedMetadata,
    PolymarketExecutionClient,
    resolve_signature_type,
)
from src.venues.polymarket.feed import ClobMarketFeed
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent
from src.venues.polymarket.signing import EOA_SIGNATURE_TYPE, POLY_1271_SIGNATURE_TYPE

type EventFormatter = Callable[..., str]
"""Sync formatter that renders one bus event as telegram message text.

Mirrors the telegram sink's own alias, which cannot be imported here: the sink's
credentials module raises at import, and the deferred import below is what keeps
an unconfigured environment from breaking ``--validate``.
"""

type LegNames = Mapping[tuple[str, str], str]
"""Display names captured from the resolved config, keyed by leg instrument."""

USAGE: Final[str] = (
    "uv run python -m script.arb_exec <config.toml>"
    " [--validate] [--dry-run] [--test-alert] [--arm [--pair ID]] [--flush-rows N]"
    " [--bucket-s S] [--flush-interval-s S]"
)

_ID_PREVIEW_CHARS: Final[int] = 16
"""Logged id prefix length; full ids stay in the config, logs stay scannable."""

_NO_VALUE: Final[str] = "-"
"""Telegram placeholder for a field an observation-mode report does not know yet."""

_SENT_PREFIX: Final[str] = "telegram sent: "
"""Telegram sink's confirmed-delivery log line, read by the self-test as the ack."""

_ARM_BANNER: Final[str] = (
    "ARMED mainnet: real buy IOC/FAK orders will be submitted for every fired signal"
)

_ARM_TELEGRAM_HINT: Final[str] = (
    "--arm needs a working telegram sink: set TELEGRAM_API_TOKEN and TELEGRAM_CHAT_ID"
    " — an armed run must be able to report every attempt, so it will not start without it"
)

_EOA_WALLET_WARNING: Final[str] = (
    "polymarket wallet is the signing EOA itself, so orders are signed as signatureType 0"
    " (EOA): a deposit-wallet account rejects every such order — set POLYMARKET_WALLET to"
    " the deposit wallet address unless this account really is a plain EOA"
)

_PM_SIGNATURE_TYPES: Final[dict[int, str]] = {
    EOA_SIGNATURE_TYPE: "EOA wallet",
    POLY_1271_SIGNATURE_TYPE: "deposit wallet",
}
"""Polymarket ``signatureType`` to the wallet flavour it implies, for the arm log."""

_TEST_BANNER: Final[str] = "[TEST] arb_exec self-test: synthetic alert, no venue order was placed"
"""First line of every self-test message, so a test alert is never read as a live signal."""

_SIGNAL_FRAGMENT: Final[str] = "self-test message 1/2: synthetic ArbSignal"
"""Marker present only in the synthetic signal message, so it is confirmed on its own."""

_REPORT_FRAGMENT: Final[str] = "self-test message 2/2: planned ExecutionReport"
"""Marker present only in the synthetic report message, so it is confirmed on its own."""

_TEST_ALERT_TIMEOUT_S: Final[float] = 15.0
"""Bounded wait for both self-test messages; the self-test fails instead of hanging."""

_CONFIRM_POLL_S: Final[float] = 0.05
"""Poll interval while waiting for the telegram sink's delivery confirmations."""

_SYNTHETIC_ASKS: Final[tuple[Decimal, ...]] = (
    Decimal("0.10"),
    Decimal("0.80"),
    Decimal("0.30"),
)
"""Synthetic top asks cycled over a pair's legs, so a test message reads like a real one."""

_SYNTHETIC_SIZE: Final[Decimal] = Decimal("100")
"""Synthetic pair size and per-leg top-of-book size for the self-test signal."""

PARQUET_MODELS: Final[tuple[ModelSpec, ...]] = (
    (StampedBookEvent, "polymarket_book"),
    (StampedPriceChangeEvent, "polymarket_price_change"),
    (StampedL2Snapshot, "hyperliquid_l2_snapshot"),
    (StampedL2Update, "hyperliquid_l2_update"),
    (StampedL2BookSnapshot, "hyperliquid_l2_book_snapshot"),
    (Book, "book"),
    (ArbSignal, "arb_signal"),
    (ExecutionReport, "execution_report"),
    (ExposureReport, "exposure_report"),
    (LegLifecycleEvent, "leg_lifecycle_event"),
    (PairLifecycleEvent, "pair_lifecycle_event"),
)
"""Every dataset the observation run records, one folder per event model."""


class ArmError(Exception):
    """Raised when an armed run cannot start, so no order is ever built or sent."""


def _select_pairs(resolved: ResolvedArbExec, pair_id: int | None) -> tuple[ResolvedPair, ...]:
    """Restrict the configured pairs to one id, or keep every configured pair."""
    if pair_id is None:
        return resolved.pairs
    selected = tuple(pair for pair in resolved.pairs if pair.id == pair_id)
    if not selected:
        configured = ", ".join(str(pair.id) for pair in resolved.pairs)
        raise ArmError(f"pair {pair_id} is not configured; this config declares: {configured}")
    return selected


def _preview_id(asset: str) -> str:
    """Shorten a long instrument id for a human-readable log line."""
    return asset if len(asset) <= _ID_PREVIEW_CHARS else f"{asset[:_ID_PREVIEW_CHARS]}…"


def _log_validation(resolved: ResolvedArbExec) -> None:
    """Log every validated execution input and resolved pair."""
    logger.info(
        "execution: leg_notional_target={} max_signal_age_ms={}",
        resolved.execution.leg_notional_target,
        resolved.execution.max_signal_age_ms,
    )
    logger.info(
        "execution: lifecycle_events={} (audit-only datasets leg_lifecycle_event,"
        " pair_lifecycle_event)",
        resolved.execution.lifecycle_events,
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
    """Render an optional report quantity for a Telegram line."""
    return _NO_VALUE if value is None else str(value)


def _leg_name(venue: Venue, asset_id: str, names: LegNames) -> str:
    """Resolve one leg's display name, falling back to a short id preview."""
    return names.get((venue, asset_id), _preview_id(asset_id))


def _sum_values(values: Sequence[Decimal | None]) -> Decimal | None:
    """Sum the known values of an optional decimal sequence."""
    known = [value for value in values if value is not None]
    return sum(known, Decimal(0)) if known else None


def _leg_names(resolved: ResolvedArbExec, pairs: Sequence[ResolvedPair] | None) -> LegNames:
    """Collect display names for the pairs a run actually uses."""
    return leg_name_map(resolved.pairs if pairs is None else pairs)


def make_signal_formatter(
    resolved: ResolvedArbExec, pairs: Sequence[ResolvedPair] | None = None
) -> EventFormatter:
    """Build an ``ArbSignal`` formatter with frozen leg names."""
    names = _leg_names(resolved, pairs)

    def render(event: ArbSignal) -> str:
        return format_signal(event, names)

    return render


def make_report_formatter(
    resolved: ResolvedArbExec, pairs: Sequence[ResolvedPair] | None = None
) -> EventFormatter:
    """Build an ``ExecutionReport`` formatter with frozen leg names."""
    names = _leg_names(resolved, pairs)

    def render(event: ExecutionReport) -> str:
        return format_report(event, names)

    return render


def make_exposure_formatter(
    resolved: ResolvedArbExec, pairs: Sequence[ResolvedPair] | None = None
) -> EventFormatter:
    """Build an ``ExposureReport`` formatter with frozen leg names."""
    names = _leg_names(resolved, pairs)

    def render(event: ExposureReport) -> str:
        return format_exposure(event, names)

    return render


def format_signal(event: ArbSignal, names: LegNames | None = None) -> str:
    """Format an ``ArbSignal`` as a header plus one leg row per instrument."""
    known = {} if names is None else names
    rows = [
        LegRow(
            name=_leg_name(leg.venue, leg.asset_id, known),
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


def format_report(event: ExecutionReport, names: LegNames | None = None) -> str:
    """Format an ``ExecutionReport`` as a header plus one leg row per instrument."""
    known = {} if names is None else names
    header = (
        f"EXEC pair {event.pair_id} {event.status}: size={_text(event.requested_size)} "
        f"cheapest={_text(event.cheapest_leg_notional)} total={_text(event.total_notional)}"
    )
    if event.error is not None:
        header = f"{header} error={event.error}"
    rows = [
        LegRow(
            name=_leg_name(leg.venue, leg.asset_id, known),
            venue=venue_label(leg.venue),
            price=leg.price,
            shares=leg.requested_size,
            usd=leg.requested_notional,
            book_latency_ms=None,
        )
        for leg in event.legs
    ]
    table = render_leg_table(
        rows,
        total_shares=event.requested_size,
        total_usd=event.total_notional,
    )
    return f"{escape_text(header)}\n{table}"


def format_exposure(event: ExposureReport, names: LegNames | None = None) -> str:
    """Format an ``ExposureReport`` as a header plus one exit-leg row."""
    known = {} if names is None else names
    header = (
        f"EXPOSURE pair {event.pair_id} {event.action}/{event.status}:"
        f" before={event.exposure_before:.2f} after={event.exposure_after:.2f}"
    )
    if event.error is not None:
        header = f"{header} error={event.error}"
    rows = [
        LegRow(
            name=_leg_name(leg.venue, leg.asset_id, known),
            venue=venue_label(leg.venue),
            price=leg.price,
            shares=leg.requested_size,
            usd=leg.requested_notional,
            book_latency_ms=None,
        )
        for leg in event.legs
    ]
    table = render_leg_table(
        rows,
        total_shares=_sum_values([leg.requested_size for leg in event.legs]),
        total_usd=_sum_values([leg.requested_notional for leg in event.legs]),
    )
    return f"{escape_text(header)}\n{table}"


def _test_formatter(fragment: str, formatter: EventFormatter) -> EventFormatter:
    """Wrap a production formatter so its message identifies itself as a test."""

    def render(event: object) -> str:
        return f"{_TEST_BANNER}\n{fragment}\n{formatter(event)}"

    return render


class _DeliveryWatch:
    """Collects the self-test messages that the telegram sink confirms."""

    def __init__(self, fragments: Sequence[str]) -> None:
        """Watch for one confirmation line per expected message fragment."""
        self._fragments = tuple(fragments)
        self._confirmed: set[str] = set()

    def __call__(self, message: str) -> None:
        """Record a confirmed test message whose text carries a watched fragment."""
        if not message.startswith(_SENT_PREFIX):
            return
        text = message.removeprefix(_SENT_PREFIX)
        if not text.startswith(_TEST_BANNER):
            return
        self._confirmed.update(fragment for fragment in self._fragments if fragment in text)

    @property
    def missing(self) -> tuple[str, ...]:
        """Return the fragments no confirmation line has carried yet."""
        return tuple(f for f in self._fragments if f not in self._confirmed)

    async def wait(self) -> tuple[str, ...]:
        """Wait until every fragment is confirmed, or the self-test times out."""
        deadline = time.monotonic() + _TEST_ALERT_TIMEOUT_S
        logged: set[str] = set()
        while True:
            for fragment in self._confirmed - logged:
                logged.add(fragment)
                logger.info("telegram self-test message confirmed: {}", fragment)
            if not self.missing or time.monotonic() >= deadline:
                return self.missing
            await asyncio.sleep(_CONFIRM_POLL_S)


def _telegram_available() -> bool:
    """Report whether the telegram sink's credentials resolve, without wiring it."""
    try:
        importlib.import_module("src.sinks.telegram.service")
    except RuntimeError as exc:
        logger.warning("telegram sink disabled: {}", exc)
        return False
    return True


def _telegram_delivery_probe() -> str:
    """Require the configured Telegram sink to prove it can deliver a message."""
    if not _telegram_available():
        raise ArmError(_ARM_TELEGRAM_HINT)
    from src.sinks.telegram.service import probe_delivery

    try:
        return probe_delivery()
    except RuntimeError as exc:
        raise ArmError(str(exc)) from None


def _telegram(
    bus: EventBus,
    resolved: ResolvedArbExec,
    pairs: Sequence[ResolvedPair] | None = None,
    *,
    test: bool = False,
) -> Service | None:
    """Wire the telegram sink for signals and reports, or None when unconfigured."""
    if not _telegram_available():
        return None
    from src.sinks.telegram.service import HTML_PARSE_MODE, MessageFormatter, TelegramService

    def html(formatter: EventFormatter) -> MessageFormatter:
        """Mark an alert formatter's text as HTML for the sink."""
        return MessageFormatter(formatter=formatter, parse_mode=HTML_PARSE_MODE)

    signal_formatter = make_signal_formatter(resolved, pairs)
    report_formatter = make_report_formatter(resolved, pairs)
    handlers: dict[type[object], MessageFormatter]
    if test:
        handlers = {
            ArbSignal: html(_test_formatter(_SIGNAL_FRAGMENT, signal_formatter)),
            ExecutionReport: html(_test_formatter(_REPORT_FRAGMENT, report_formatter)),
        }
    else:
        handlers = {
            ArbSignal: html(signal_formatter),
            ExecutionReport: html(report_formatter),
            ExposureReport: html(make_exposure_formatter(resolved, pairs)),
        }
    return TelegramService(bus, handlers)


def _acquire_instance_lock() -> int:
    """Take the run-wide single-instance lock, refusing a second armed process."""
    path = DATA_DIR / "runtime" / "arb_exec.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise ArmError(f"cannot create the single-instance lock {path}: {exc}") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise ArmError(
            f"another armed arb_exec already holds {path}:"
            " two processes with the same venue keys would double every order"
        ) from exc
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def _load_account(load: Callable[[], LocalAccount], env: str) -> LocalAccount:
    """Load one venue's signing account, naming its env var when it is unusable."""
    try:
        return load()
    except (RuntimeError, ValueError) as exc:
        raise ArmError(f"{env} is unusable: {exc}") from None


def _arm_polymarket(
    resolved: ResolvedArbExec, *, allow_eoa_wallet: bool = False
) -> PolymarketExecutionClient:
    """Build the live Polymarket client with the fixed metadata map preloaded."""
    account = _load_account(load_account, PM_KEY_ENV)
    try:
        wallet = load_wallet()
        credentials = load_credentials()
    except (RuntimeError, ValueError) as exc:
        raise ArmError(f"polymarket wallet or L2 credentials are unusable: {exc}") from None
    client = PolymarketExecutionClient(account, wallet, credentials)
    entries = [
        FixedMetadata(market.asset_id, market.tick_size, market.neg_risk)
        for market in resolved.polymarket_markets
    ]
    try:
        cache = client.preload_metadata(list(resolved.polymarket_assets), entries)
    except ExecutionError as exc:
        raise ArmError(f"fixed polymarket metadata is unusable: {exc}") from None
    signature_type = resolve_signature_type(account, wallet)
    logger.info(
        "armed polymarket client: eoa={} wallet={} signature_type={} ({}),"
        " fixed metadata preloaded for {} asset(s), L2 credentials {}",
        account.address,
        wallet,
        signature_type,
        _PM_SIGNATURE_TYPES[signature_type],
        len(cache),
        "supplied" if credentials is not None else "derived on first use",
    )
    if signature_type == EOA_SIGNATURE_TYPE:
        if not allow_eoa_wallet:
            raise ArmError(f"{_EOA_WALLET_WARNING} pass --allow-eoa-wallet to override")
        logger.warning(_EOA_WALLET_WARNING)
    return client


def _arm_hyperliquid() -> HyperliquidExecutionClient:
    """Build the live Hyperliquid client from the operator's mainnet key."""
    account = _load_account(load_hl_account, HL_KEY_ENV)
    logger.info("armed hyperliquid client: eoa={}", account.address)
    return HyperliquidExecutionClient(account)


def _arm_clients(
    resolved: ResolvedArbExec,
    pairs: Sequence[ResolvedPair],
    *,
    allow_eoa_wallet: bool = False,
) -> dict[Venue, ExecutionClient]:
    """Build one live execution client per venue the eligible pairs trade."""
    venues = {leg.venue for pair in pairs for leg in pair.legs}
    clients: dict[Venue, ExecutionClient] = {}
    if "polymarket" in venues:
        clients["polymarket"] = _arm_polymarket(resolved, allow_eoa_wallet=allow_eoa_wallet)
    if "hyperliquid" in venues:
        clients["hyperliquid"] = _arm_hyperliquid()
    armed = ", ".join(venue for venue in ("polymarket", "hyperliquid") if venue in clients)
    logger.info("armed venue client(s): {}", armed or "none")
    return clients


def _log_arm(
    resolved: ResolvedArbExec,
    pairs: Sequence[ResolvedPair],
    clients: Mapping[Venue, ExecutionClient],
) -> None:
    """Log exactly what an armed run may trade, before the loop starts."""
    target = resolved.execution.leg_notional_target
    logger.warning(_ARM_BANNER)
    logger.info(
        "armed: {} pair(s) eligible, per-leg size = ceil({} / cheapest leg top ask) rounded up on"
        " the venue size grid; polymarket TIF FAK, hyperliquid TIF Ioc; a latched residual is"
        " repaired by the configured completion/unwind ladder, and no retry, cancel or sell is"
        " issued outside that ladder",
        len(pairs),
        target,
    )
    for pair in pairs:
        legs = ", ".join(
            f"{leg.venue}:{_preview_id(leg.asset_id)} x{leg.weight}" for leg in pair.legs
        )
        logger.info(
            "armed pair {}: legs=[{}] min_size={} max_size={}",
            pair.id,
            legs,
            pair.min_size,
            pair.max_size,
        )
        venues = {leg.venue for leg in pair.legs}
        if len(venues) > 1:
            logger.warning(
                "armed pair {} is cross-venue: this is a basis trade on two venues resolving"
                " the same event, not a mechanical $1 arbitrage; a wrong or divergent"
                " resolution can pay 0 or 2",
                pair.id,
            )
    venues = ", ".join(venue for venue in ("polymarket", "hyperliquid") if venue in clients)
    logger.info(
        "armed venues: {}; every attempt lands in the execution_report dataset and on telegram",
        venues or "none",
    )
    logger.info(
        "armed: lifecycle_events={} (audit only: no decision reads the lifecycle stream)",
        resolved.execution.lifecycle_events,
    )


def _arm_run(
    resolved: ResolvedArbExec,
    pairs: Sequence[ResolvedPair],
    flush_rows: int,
    bucket_s: int = DEFAULT_PARTITION_S,
    flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
    *,
    allow_eoa_wallet: bool = False,
) -> None:
    """Validate every live precondition, then run the mainnet loop with real clients."""
    lock_fd: int | None = None
    try:
        lock_fd = _acquire_instance_lock()
        message_id = _telegram_delivery_probe()
        logger.info("telegram delivery probe confirmed: message_id={}", message_id)
        clients = _arm_clients(resolved, pairs, allow_eoa_wallet=allow_eoa_wallet)
        _log_arm(resolved, pairs, clients)
        ensure_sigint()
        asyncio.run(
            run_all(
                _wire(
                    resolved,
                    flush_rows,
                    bucket_s=bucket_s,
                    flush_interval_s=flush_interval_s,
                    pairs=pairs,
                    clients=clients,
                )
            )
        )
    except (ArmError, BalanceSeedError, ExposureSeedError, ExposureNotFlatError) as exc:
        logger.error("--arm refused before any order: {}", exc)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        logger.info("stopped by user")
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _synthetic_signal(pair: ResolvedPair) -> ArbSignal:
    """Build one synthetic fired signal from a configured pair."""
    now_ms = time.time_ns() // 1_000_000
    prices = cycle(_SYNTHETIC_ASKS)
    legs = [
        SignalLeg(
            venue=leg.venue,
            asset_id=leg.asset_id,
            weight=leg.weight,
            price=next(prices),
            size=_SYNTHETIC_SIZE,
            timestamp_ms=now_ms,
            received_ts_ms=now_ms,
        )
        for leg in pair.legs
    ]
    cost = sum((leg.weight * leg.price for leg in legs), Decimal(0))
    return ArbSignal(
        pair_id=pair.id,
        condition=pair.condition,
        target=pair.target,
        cost=cost,
        edge=pair.edge,
        size=_SYNTHETIC_SIZE,
        legs=legs,
        detected_ts_ms=now_ms,
    )


async def _pump_self_test(
    bus: EventBus,
    services: Sequence[Service],
    signal: ArbSignal,
    watch: _DeliveryWatch,
) -> tuple[str, ...]:
    """Run the self-test services, publish one signal, wait for both confirmations, flush."""
    tasks = [
        asyncio.create_task(service.run(), name=type(service).__name__) for service in services
    ]
    try:
        bus.publish(signal)
        return await watch.wait()
    finally:
        for task in tasks:
            if not task.done() or task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                logger.warning("{} failed during the self-test: {!r}", task.get_name(), exc)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for service in reversed(services):
            await service.shutdown()


def _execution_service(
    bus: EventBus,
    resolved: ResolvedArbExec,
    *,
    pairs: Sequence[ResolvedPair] | None = None,
    clients: Mapping[Venue, ExecutionClient] | None = None,
) -> ArbExecutionService:
    """Compose the execution service with the planner's validated inputs."""
    return ArbExecutionService(
        bus,
        resolved.pairs if pairs is None else pairs,
        resolved.execution,
        resolved.polymarket_metadata,
        clients,
        resolved.polymarket_assets,
        resolved.hyperliquid_coins,
        resolved.risk,
    )


def _self_test(
    resolved: ResolvedArbExec,
    flush_rows: int,
    out_dir: Path = DATA_DIR,
    *,
    bucket_s: int = DEFAULT_PARTITION_S,
    flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
    pairs: Sequence[ResolvedPair] | None = None,
) -> None:
    """Publish one synthetic signal and its planned report, confirm both, then exit."""
    bus = EventBus()
    eligible = resolved.pairs if pairs is None else pairs
    telegram = _telegram(bus, resolved, eligible, test=True)
    if telegram is None:
        logger.error(
            "--test-alert needs a working telegram sink: set TELEGRAM_API_TOKEN and"
            " TELEGRAM_CHAT_ID, then rerun; no message was sent and no row was written"
        )
        raise SystemExit(1)
    signal = _synthetic_signal(eligible[0])
    services: list[Service] = [
        ParquetSink(
            bus,
            PARQUET_MODELS,
            out_dir=out_dir,
            flush_rows=flush_rows,
            bucket_s=bucket_s,
            flush_interval_s=flush_interval_s,
        ),
        telegram,
        _execution_service(bus, resolved, pairs=eligible),
    ]
    logger.info(
        "self-test: publishing 1 synthetic ArbSignal for pair {}; the execution service"
        " answers with 1 planned ExecutionReport",
        signal.pair_id,
    )
    watch = _DeliveryWatch((_SIGNAL_FRAGMENT, _REPORT_FRAGMENT))
    handler_id = logger.add(watch, level="INFO", format="{message}")
    try:
        missing = asyncio.run(_pump_self_test(bus, services, signal, watch))
    finally:
        logger.remove(handler_id)
    if missing:
        logger.error(
            "--test-alert failed: {} of 2 test message(s) not confirmed: {}",
            len(missing),
            "; ".join(missing),
        )
        raise SystemExit(1)
    logger.info("--test-alert ok: 2 synthetic test messages confirmed by the telegram sink")


def _wire(
    resolved: ResolvedArbExec,
    flush_rows: int,
    out_dir: Path = DATA_DIR,
    *,
    bucket_s: int = DEFAULT_PARTITION_S,
    flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
    pairs: Sequence[ResolvedPair] | None = None,
    clients: Mapping[Venue, ExecutionClient] | None = None,
) -> list[Service]:
    """Compose the pipeline: one bus, the sinks, the strategies and the venues."""
    bus = EventBus()
    sink = ParquetSink(
        bus,
        PARQUET_MODELS,
        out_dir=out_dir,
        flush_rows=flush_rows,
        bucket_s=bucket_s,
        flush_interval_s=flush_interval_s,
    )
    telegram = _telegram(bus, resolved, pairs)
    services: list[Service] = [sink]
    if telegram is not None:
        services.append(telegram)
    services.append(ArbDetectService(bus, resolved.pairs if pairs is None else pairs))
    services.append(_execution_service(bus, resolved, pairs=pairs, clients=clients))
    if resolved.polymarket_assets:
        services.append(ClobBookService(list(resolved.polymarket_assets), bus))
        services.append(ClobMarketFeed(resolved.polymarket_assets, bus))
    if resolved.hyperliquid_coins:
        services.append(OutcomeBookService(list(resolved.hyperliquid_coins), bus))
        services.append(L2Feed(resolved.hyperliquid_coins, bus))
    return services


def main(argv: Sequence[str]) -> None:
    """Load and validate the config, then validate, self-test, arm or observe."""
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
        help="Observation mode (the default): run feeds, detection and sinks, build no orders",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Self-test (with --dry-run): send one synthetic signal and one planned report"
        " to telegram, flush the sinks and exit without any venue connection",
    )
    parser.add_argument(
        "--arm",
        action="store_true",
        help="Live mainnet mode: build real Polymarket and Hyperliquid clients and submit"
        " every planned leg as a buy IOC/FAK order; requires every secret, the fixed"
        " Polymarket metadata, a readable USDC balance per armed venue and a working"
        " telegram sink, all checked before any order",
    )
    parser.add_argument(
        "--allow-eoa-wallet",
        action="store_true",
        help="Permit a plain EOA Polymarket signature; the venue normally rejects these"
        " orders, so an armed run refuses the wallet without this explicit override",
    )
    parser.add_argument(
        "--pair",
        type=int,
        default=None,
        metavar="ID",
        help="Restrict the run to one configured pair id; no flag means every pair is eligible",
    )
    args = parser.parse_args(argv)
    if args.test_alert and not args.dry_run:
        parser.error("--test-alert is a dry-run self-test; pass --dry-run with it")
    if args.arm and args.dry_run:
        parser.error("--arm is live mainnet mode; drop --dry-run")
    if args.arm and args.test_alert:
        parser.error("--test-alert is a dry-run self-test; drop --arm")
    try:
        resolved = resolve(load_config(args.config))
    except ConfigError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if args.validate:
        _log_validation(resolved)
        return
    try:
        pairs = _select_pairs(resolved, args.pair)
    except ArmError as exc:
        logger.error("{}", exc)
        raise SystemExit(1) from None
    if args.test_alert:
        _self_test(
            resolved,
            args.flush_rows,
            out_dir=DATA_DIR / "_test" / time.strftime("%Y%m%d-%H%M%S"),
            bucket_s=args.bucket_s,
            flush_interval_s=args.flush_interval_s,
            pairs=pairs,
        )
        return
    if args.arm:
        _arm_run(
            resolved,
            pairs,
            args.flush_rows,
            args.bucket_s,
            args.flush_interval_s,
            allow_eoa_wallet=args.allow_eoa_wallet,
        )
        return
    logger.info(
        "observation mode{}: feeds, detection, parquet and telegram run; no venue execution client",
        " (--dry-run)" if args.dry_run else "",
    )
    services = _wire(
        resolved,
        args.flush_rows,
        bucket_s=args.bucket_s,
        flush_interval_s=args.flush_interval_s,
        pairs=pairs,
    )
    try:
        ensure_sigint()
        asyncio.run(run_all(services))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main(sys.argv[1:])
