"""Tests for the arb-execution config, the planner gates, the composition and the self-test."""

import asyncio
import base64
import importlib
import io
import json
import time
import unittest
import zlib
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager, redirect_stderr
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import polars as pl
from eth_account import Account
from loguru import logger

from script.arb.config import ResolvedPair
from script.arb_exec import __main__ as entry
from script.arb_exec.__main__ import (
    _REPORT_FRAGMENT,
    _SIGNAL_FRAGMENT,
    _TEST_BANNER,
    PARQUET_MODELS,
    _self_test,
    _wire,
    format_exposure,
    format_report,
    format_signal,
    main,
)
from script.arb_exec.config import (
    ConfigError,
    ResolvedArbExec,
    ResolvedExecution,
    ResolvedPolymarketMarket,
    ResolvedRisk,
    load_config,
    resolve,
)
from src.common.models import Book, BookLevel, IntMessage, Venue
from src.core.bus import EventBus
from src.core.service import Service
from src.execution.client import ExecutionClient, ExecutionError
from src.execution.models import (
    CancelResult,
    ExecutionVenue,
    OrderResult,
    OrderStatus,
    StandardOrder,
)
from src.sinks.parquet.service import DEFAULT_FLUSH_ROWS, ParquetSink
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb.service import ArbDetectService
from src.strategies.arb_exec.exposure import (
    PositionKey,
    aggregate_exposure,
    apply_report,
    pair_exposure,
    pair_is_flat,
    pair_residuals,
)
from src.strategies.arb_exec.models import (
    ExecutionLegReport,
    ExecutionLegStatus,
    ExecutionReport,
    ExposureReport,
)
from src.strategies.arb_exec.plan import ExecutionPlan, PreflightError, plan_signal
from src.strategies.arb_exec.service import (
    ArbExecutionService,
    BalanceSeedError,
    ExposureNotFlatError,
    ExposureSeedError,
)
from src.venues.hyperliquid.book import OutcomeBookService
from src.venues.hyperliquid.feed import L2Feed
from src.venues.hyperliquid.models import (
    DeltaLevel,
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
    WsLevel,
)
from src.venues.polymarket.execution import FixedMetadata
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

_EVENT_DRAIN_S: Final = 1.0
"""Bounded wait for a bus-delivered event so a broken wiring fails instead of hanging."""

_TERMINAL_RUNG_RISK: Final = ResolvedRisk(repair_costs=(Decimal("0.98"),))
"""One-rung ladder: the immediate pass is terminal, so its latched outcome is published."""

_SIGNAL_TS_MS: Final = 1_757_000_000_000
"""Fixed detection stamp shared by the signal and report fixtures."""

_RAW_QUANTITY: Final[Decimal] = Decimal("33.33333333333333333333333333")
"""``1 / 0.03`` before any size grid rounds it up."""

_TARGET_PRICES: Final[tuple[Decimal, Decimal]] = (Decimal("0.10"), Decimal("0.80"))
"""Signal asks whose cheapest leg at the $2 target plans exactly 20 per leg."""

_DEEP_PRICES: Final[tuple[Decimal, Decimal]] = (Decimal("0.03"), Decimal("0.50"))
"""Signal asks whose target-derived quantity needs rounding up onto a size grid."""

_PAIR2_LEGS: Final[tuple[tuple[Venue, str], ...]] = (
    ("polymarket", "1"),
    ("hyperliquid", "#44650"),
)
"""The cross-venue legs of config fixture pair 2, which every synthetic signal mirrors."""

_PM_PAIR_LEGS: Final[tuple[tuple[Venue, str], ...]] = (
    ("polymarket", "1"),
    ("polymarket", "2"),
)
"""The Polymarket-only legs of config fixture pair 1."""

_PAIR3_LEGS: Final[tuple[tuple[Venue, str], ...]] = (
    ("polymarket", "1"),
    ("polymarket", "2"),
    ("hyperliquid", "#44651"),
)
"""The three legs of config fixture pair 3: both Polymarket assets and one Hyperliquid coin."""

_HL_PAIR_LEGS: Final[tuple[tuple[Venue, str], ...]] = (
    ("hyperliquid", "#44650"),
    ("hyperliquid", "#44651"),
)
"""The Hyperliquid-only legs of the ``_HL_ONLY_CONFIG`` fixture pair."""


_HL_ONLY_CONFIG: Final = """
[execution]
leg_notional_target = "2"

[hyperliquid]
coins = ["44650", "44651"]

[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    { venue = "hyperliquid", asset = "44650", weight = "1" },
    { venue = "hyperliquid", asset = "44651", weight = "1" },
]
"""
"""A Hyperliquid-only config whose pair size grid is the integral one."""

_TELEGRAM_ENV: Final[dict[str, str]] = {
    "TELEGRAM_API_TOKEN": "self-test-token",
    "TELEGRAM_CHAT_ID": "0",
}
"""Placeholder credentials: the telegram sink reads them once at import and never uses them here."""


_VENUE_SERVICES: Final[tuple[str, ...]] = (
    "ClobMarketFeed",
    "ClobBookService",
    "L2Feed",
    "OutcomeBookService",
)
"""Venue feed and book services the self-test must never construct."""

_EXPECTED_MODELS: Final = {
    StampedBookEvent,
    StampedPriceChangeEvent,
    StampedL2Snapshot,
    StampedL2Update,
    StampedL2BookSnapshot,
    Book,
    ArbSignal,
    ExecutionReport,
    ExposureReport,
}
"""The nine event models an observation run records."""


def _config_text(
    *,
    target: str = "2",
    max_size: str = "500",
    markets: str = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "2"
tick_size = "0.001"
neg_risk = false
""",
    extra: str = "",
    balance_refresh_ms: str | None = None,
) -> str:
    """Build a complete cross-venue TOML fixture.

    Args:
        target: Execution notional target.
        max_size: Detector size cap every fixture pair declares.
        markets: PM metadata table text.
        extra: Additional TOML text appended to the fixture.
        balance_refresh_ms: Optional explicit balance-ledger TTL in milliseconds.

    Returns:
        Complete TOML fixture.
    """
    refresh = "" if balance_refresh_ms is None else f'\nbalance_refresh_ms = "{balance_refresh_ms}"'
    return f"""
[execution]
leg_notional_target = "{target}"{refresh}

[polymarket]
assets = ["1", "2"]
{markets}
[hyperliquid]
coins = ["44650", "#44651"]
{extra}
[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "{max_size}"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
]

[[pairs]]
id = 2
condition = "long"
target = "1.0"
min_size = "1"
max_size = "{max_size}"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "hyperliquid", asset = "44650", weight = "1" }},
]

[[pairs]]
id = 3
condition = "long"
target = "2.0"
min_size = "1"
max_size = "{max_size}"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
    {{ venue = "hyperliquid", asset = "#44651", weight = "1" }},
]
"""


def _seed_text() -> str:
    """Build the operator's asset-only seed: instruments, no execution data.

    The real seeds are operator-owned and change as new matches are added, so the
    fixture carries the shape rather than the file: subscribed instruments, no
    ``[[pairs]]`` and no ``[[polymarket.markets]]``.
    """
    assets = [str(index) for index in range(1, 7)]
    return f"""
[polymarket]
assets = [{", ".join(f'"{asset}"' for asset in assets)}]

[hyperliquid]
coins = ["44650", "44651", "44660", "44661", "44670", "44671"]
"""


def _resolve_text(text: str) -> ResolvedArbExec:
    """Decode and resolve a TOML fixture in a temporary directory.

    Args:
        text: TOML fixture text.

    Returns:
        The resolved configuration object.
    """
    with TemporaryDirectory() as directory:
        path = Path(directory) / "config.toml"
        path.write_text(text)
        return resolve(load_config(path))


def _execution(
    target: str = "2", max_signal_age_ms: str = "1000", balance_refresh_ms: str = "60000"
) -> ResolvedExecution:
    """Build validated execution settings for a direct planner call.

    Args:
        target: Cheapest-leg notional target in USDC.
        max_signal_age_ms: Signal and leg age limit in milliseconds.
        balance_refresh_ms: Balance-ledger maintenance interval in milliseconds.

    Returns:
        The execution settings the planner reads.
    """
    return ResolvedExecution(
        leg_notional_target=Decimal(target),
        max_signal_age_ms=int(max_signal_age_ms),
        balance_refresh_ms=int(balance_refresh_ms),
    )


def _now_ms() -> int:
    """Return the current epoch milliseconds for a freshness-passing fixture.

    Returns:
        The current local epoch milliseconds.
    """
    return time.time_ns() // 1_000_000


def _signal(
    *,
    ts_ms: int | None = None,
    prices: tuple[Decimal, ...] = _TARGET_PRICES,
    sizes: tuple[Decimal, ...] = (Decimal("100"), Decimal("100")),
    weight: Decimal = Decimal("1"),
    legs: tuple[tuple[Venue, str], ...] = _PAIR2_LEGS,
    pair_id: int = 2,
    leg_age_ms: int = 0,
    latencies_ms: tuple[int, ...] | None = None,
) -> ArbSignal:
    """Build one fired signal for a config fixture pair.

    Args:
        ts_ms: Detection stamp the pair-level freshness gate reads; defaults to
            now, and a stamp left in the past makes that gate fail.
        prices: Per-leg top asks, cheapest leg first in the sizing examples.
        sizes: Per-leg top-of-book sizes the top-size gate reads.
        weight: Weight given to every leg; only a unit weight is executable.
        legs: Venue and venue-native id of each priced leg, in signal order.
        pair_id: Id of the config fixture pair the signal prices.
        leg_age_ms: Extra age stamped onto every leg's book arrival, so the
            per-leg freshness gate can be exercised on an otherwise fresh signal.
        latencies_ms: Per-leg book-to-detection delays, overriding ``leg_age_ms``
            for Telegram latency-table assertions.

    Returns:
        A signal priced at the given asks with a per-leg top-of-book size.
    """
    stamp_ms = _now_ms() if ts_ms is None else ts_ms
    ages = (leg_age_ms,) * len(legs) if latencies_ms is None else latencies_ms
    signal_legs = [
        SignalLeg(
            venue=venue,
            asset_id=asset_id,
            weight=weight,
            price=price,
            size=size,
            timestamp_ms=stamp_ms,
            received_ts_ms=stamp_ms - age,
        )
        for (venue, asset_id), price, size, age in zip(legs, prices, sizes, ages, strict=True)
    ]
    return ArbSignal(
        pair_id=pair_id,
        condition="long",
        target=Decimal("1.0"),
        cost=sum((leg.weight * leg.price for leg in signal_legs), Decimal(0)),
        edge=Decimal("0.01"),
        size=min(sizes),
        legs=signal_legs,
        detected_ts_ms=stamp_ms,
    )


def _report() -> ExecutionReport:
    """Build one filled execution report with venue and transport detail.

    Returns:
        A report whose first leg filled, whose second leg errored, and whose
        attempt carries the error text.
    """
    return ExecutionReport(
        pair_id=1,
        status="partial",
        detected_ts_ms=_SIGNAL_TS_MS,
        started_ts_ms=_SIGNAL_TS_MS + 5,
        completed_ts_ms=_SIGNAL_TS_MS + 9,
        requested_size=Decimal("20"),
        cheapest_leg_notional=Decimal("2.00"),
        total_notional=Decimal("18.00"),
        error="pair attempt incomplete",
        legs=[
            ExecutionLegReport(
                venue="polymarket",
                asset_id="1",
                requested_size=Decimal("20"),
                price=Decimal("0.10"),
                requested_notional=Decimal("2.00"),
                status="filled",
                oid_text="0xabab",
                client_order_id="cloid-1",
                filled_size=Decimal("20"),
                avg_price=Decimal("0.10"),
                submitted_ts_ms=_SIGNAL_TS_MS + 6,
                resolved_ts_ms=_SIGNAL_TS_MS + 8,
            ),
            ExecutionLegReport(
                venue="hyperliquid",
                asset_id="#44650",
                requested_size=Decimal("20"),
                price=Decimal("0.80"),
                requested_notional=Decimal("16.00"),
                status="error",
                oid_text="44650",
                error="HTTP 429",
                submitted_ts_ms=_SIGNAL_TS_MS + 6,
                resolved_ts_ms=_SIGNAL_TS_MS + 7,
            ),
        ],
    )


async def _drain(yields: int = 5) -> None:
    """Yield to the event loop so subscribed services consume published events.

    Args:
        yields: Number of event-loop turns to give the running services.
    """
    for _ in range(yields):
        await asyncio.sleep(0)


def _result(
    status: OrderStatus,
    *,
    oid: int | str | None = None,
    filled_size: Decimal | None = None,
    avg_price: Decimal | None = None,
    error: str | None = None,
    client_order_id: str | None = None,
) -> OrderResult:
    """Build one venue order result for a fake client to answer a leg with.

    Args:
        status: The venue's own per-order status.
        oid: The venue's order id, spelled the way that venue spells it.
        filled_size: The venue's own filled quantity.
        avg_price: The venue's own average fill price.
        error: The venue's rejection text.
        client_order_id: The cloid the submission carried.

    Returns:
        The result the fake client returns for that leg.
    """
    return OrderResult(
        status=status,
        oid=oid,
        filled_size=filled_size,
        avg_price=avg_price,
        error=error,
        client_order_id=client_order_id,
    )


class _FakeExecutionClient(ExecutionClient):
    """Stand in for a venue execution client: scripted outcomes, no transport.

    Every placed order is recorded, so a test can assert that an attempt placed
    exactly one order per leg and issued no cancel, retry or compensating order.
    A scripted outcome that is an exception is raised instead of returned, which
    is how an ambiguous transport failure reaches the service, and an optional
    gate holds the submission open so a test can keep an attempt in flight. It
    also answers ``available_balance`` reads: an optional arm-time seed answers
    exactly one read, then a scripted balance list replies in order (the last
    value repeats), and neither makes the read fail the way an unreadable venue
    does. ``open_positions`` answers from a scripted holding map, defaulting
    every requested asset to zero, and can be made to fail like a venue whose
    position read is unavailable.
    """

    def __init__(
        self,
        venue: Venue,
        outcomes: Mapping[str, OrderResult | Exception],
        gate: asyncio.Event | None = None,
        balance_script: Sequence[Decimal] | None = None,
        positions: Mapping[str, Decimal] | None = None,
        position_error: Exception | None = None,
        sells: Mapping[str, OrderResult | Exception] | None = None,
    ) -> None:
        """Record every order and answer each one from the scripted outcome map.

        Args:
            venue: The venue this fake trades; every order it receives must
                belong to it.
            outcomes: Per-asset scripted answer for a buy; an exception is raised
                instead of returned, and an unscripted asset fails the test.
            gate: When set, ``place_order`` waits for it, holding the attempt in
                flight until the test releases it.
            balance_script: Balances ``available_balance`` answers with, one per
                read until the script is exhausted, then the last repeats;
                ``None`` makes every balance read raise, as an unreadable
                venue would.
            positions: Held quantity per asset ``open_positions`` reports; an
                unlisted requested asset reads zero.
            position_error: When set, every ``open_positions`` read raises it,
                as a venue whose position read cannot be established would.
            sells: Per-asset scripted answer for a sell, falling back to
                ``outcomes`` when absent.
        """
        self._venue = venue
        self._outcomes = dict(outcomes)
        self._sells = dict(sells) if sells is not None else {}
        self._gate = gate
        self._balance_script = list(balance_script) if balance_script is not None else []
        self._seed_balance: Decimal | None = None
        self._positions = dict(positions) if positions is not None else {}
        self._position_error = position_error
        self._queued: dict[str, list[OrderResult | Exception]] = {}
        self.orders: list[StandardOrder] = []
        self.balance_reads = 0
        self.position_reads = 0
        self.position_read_assets: list[tuple[str, ...]] = []
        self.closed = False

    def seed(self, balance: Decimal) -> None:
        """Prime the one arm-time balance answer the service seeds its ledger with.

        Args:
            balance: The venue's answer to the service's seed read, consumed
                once before the scripted refresh answers begin.
        """
        self._seed_balance = balance

    def script(self, asset_id: str, outcome: OrderResult | Exception) -> None:
        """Replace one asset's answer for every later submission.

        Args:
            asset_id: The venue-native instrument to re-script.
            outcome: The next and subsequent answer for that asset.
        """
        self._outcomes[asset_id] = outcome

    def queue(self, asset_id: str, *outcomes: OrderResult | Exception) -> None:
        """Answer an asset's next submissions in order before the standing outcome.

        Args:
            asset_id: The venue-native instrument to script a sequence for.
            outcomes: One answer per submission, consumed in order; the standing
                outcome answers again once the sequence runs out.
        """
        self._queued[asset_id] = list(outcomes)

    async def place_order(self, order: StandardOrder) -> OrderResult:
        """Record one order and answer with the venue result scripted for it.

        Args:
            order: The standardized order the execution service placed.

        Returns:
            The scripted result for the order's asset.

        Raises:
            Exception: The scripted failure for the order's asset, when the
                outcome was scripted as an exception.
        """
        if order.venue != self._venue:
            raise AssertionError(f"order for {order.venue} placed on the {self._venue} client")
        self.orders.append(order)
        if self._gate is not None:
            await self._gate.wait()
        queued = self._queued.get(order.asset_id, [])
        if queued:
            outcome = queued.pop(0)
        else:
            scripts = self._sells if order.direction == "sell" else self._outcomes
            outcome = scripts.get(order.asset_id, self._outcomes.get(order.asset_id))
        if outcome is None:
            raise AssertionError(f"no scripted outcome for {order.venue} {order.asset_id}")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def available_balance(self) -> Decimal:
        """Answer one balance read: the arm-time seed first, then the script.

        Returns:
            The one seeded balance, then the next scripted balance, or the last
            scripted one once the script ran out.

        Raises:
            ExecutionError: When neither a seed nor a balance was scripted, the
                way an unreadable venue or a failing transport would.
        """
        self.balance_reads += 1
        if self._seed_balance is not None:
            seed = self._seed_balance
            self._seed_balance = None
            return seed
        if not self._balance_script:
            raise ExecutionError(f"no scripted USDC balance for {self._venue}")
        if len(self._balance_script) > 1:
            return self._balance_script.pop(0)
        return self._balance_script[0]

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Answer one position read from the scripted holding map.

        Args:
            asset_ids: The venue-native instruments the service asked about.

        Returns:
            The scripted holding per asset, defaulting to zero.

        Raises:
            Exception: The scripted position-read failure, when one was set.
        """
        self.position_reads += 1
        self.position_read_assets.append(tuple(asset_ids))
        if self._position_error is not None:
            raise self._position_error
        return {asset: self._positions.get(asset, Decimal(0)) for asset in asset_ids}

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Fail the test: the strategy must never cancel an order itself.

        Args:
            venue: Venue the order would live on.
            asset_id: Instrument the order would be placed on.
            oid: Order id the service would cancel.

        Raises:
            AssertionError: Always; an application-side cancel is forbidden.
        """
        raise AssertionError(f"arb_exec must not cancel {venue} {asset_id} oid={oid}")

    async def aclose(self) -> None:
        """Mark the fake closed, so a test can prove the service owns its clients."""
        self.closed = True


async def _await_reads(clients: Sequence[_FakeExecutionClient], reads: int) -> None:
    """Wait until every fake client has served the expected number of balance reads.

    The settle path adopts a venue's balance right after its read returns, so
    the extra loop turns after the reads land also let the adoption reach the
    ledger before the test publishes the next signal.

    Args:
        clients: The fake clients whose balance reads are awaited.
        reads: Number of balance reads each fake must have served.

    Raises:
        AssertionError: If the reads do not land within a bounded wait.
    """
    for _ in range(200):
        if all(client.balance_reads >= reads for client in clients):
            break
        await asyncio.sleep(0.005)
    else:
        raise AssertionError(
            f"balance reads did not land: {[client.balance_reads for client in clients]}"
        )
    await _drain(5)


def _filled(
    oid: int | str, price: Decimal, *, size: Decimal = Decimal("20"), cloid: str | None = None
) -> OrderResult:
    """Build a whole filled result for one leg of the pair-2 fixture.

    Args:
        oid: The venue's order id, as that venue spells it.
        price: The leg's top ask the order was placed at.
        size: The venue's own filled quantity.
        cloid: The cloid the submission carried, where the venue supports one.

    Returns:
        A ``filled`` result for that leg.
    """
    return _result("filled", oid=oid, filled_size=size, avg_price=price, client_order_id=cloid)


async def _one_report(
    signal: ArbSignal,
    clients: Mapping[Venue, ExecutionClient] | None = None,
    balances: Mapping[Venue, Decimal] | None = None,
) -> ExecutionReport:
    """Publish one signal through a fresh execution service and return its report.

    Args:
        signal: The signal to publish; it must be freshly stamped to pass the
            planner's own freshness gate.
        clients: Armed venue clients, or None for observation mode. Each fake is
            seeded before the run, because the service now reads its own ledger
            seed; without ``balances`` every armed fake gets a generous 1000.
        balances: Per-venue USDC seed for the balance gate; a fake absent from
            it stays unreadable, as a venue whose balance cannot be read would.

    Returns:
        The single report the service published for the synthetic signal.
    """
    if clients is not None:
        for venue, client in clients.items():
            if isinstance(client, _FakeExecutionClient):
                seed = Decimal("1000") if balances is None else balances.get(venue)
                if seed is not None:
                    client.seed(seed)
    bus = EventBus()
    resolved = _resolve_text(_config_text())
    service = ArbExecutionService(
        bus, resolved.pairs, resolved.execution, resolved.polymarket_metadata, clients
    )
    reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
    task = asyncio.create_task(service.run(), name="ArbExecutionService")
    try:
        bus.publish(signal)
        return await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


@asynccontextmanager
async def _running_armed(
    clients: Mapping[Venue, _FakeExecutionClient],
    risk: ResolvedRisk | None = None,
) -> AsyncIterator[
    tuple[
        ArbExecutionService,
        asyncio.Queue[ExecutionReport],
        asyncio.Queue[ExposureReport],
    ]
]:
    """Run one armed service across several signals, with both report streams.

    Args:
        clients: Armed venue fakes; each is seeded with a generous USDC balance
            before the service reads its ledger.
        risk: Exposure-safety limits; ``None`` uses a single-rung ladder so the
            immediate repair pass is terminal and publishes its outcome.

    Yields:
        The running service and the queues its ``ExecutionReport`` and
        ``ExposureReport`` events land in.
    """
    for client in clients.values():
        client.seed(Decimal("1000"))
    bus = EventBus()
    resolved = _resolve_text(_config_text())
    service = ArbExecutionService(
        bus,
        resolved.pairs,
        resolved.execution,
        resolved.polymarket_metadata,
        clients,
        resolved.polymarket_assets,
        resolved.hyperliquid_coins,
        _TERMINAL_RUNG_RISK if risk is None else risk,
    )
    reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
    exposures: asyncio.Queue[ExposureReport] = bus.subscribe({ExposureReport})
    task = asyncio.create_task(service.run(), name="ArbExecutionService")
    try:
        yield service, reports, exposures
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


async def _next_report(queue: asyncio.Queue[ExecutionReport]) -> ExecutionReport:
    """Wait for the next execution report, failing the test instead of hanging.

    Args:
        queue: The running service's execution-report queue.

    Returns:
        The next published execution report.
    """
    return await asyncio.wait_for(queue.get(), _EVENT_DRAIN_S)


async def _next_exposure(queue: asyncio.Queue[ExposureReport]) -> ExposureReport:
    """Wait for the next exposure report, failing the test instead of hanging.

    Args:
        queue: The running service's exposure-report queue.

    Returns:
        The next published exposure report.
    """
    return await asyncio.wait_for(queue.get(), _EVENT_DRAIN_S)


async def _next_exposure_action(
    queue: asyncio.Queue[ExposureReport], action: str
) -> ExposureReport:
    """Wait for the next exposure report with one action, skipping the rest.

    A latched attempt publishes a ``detected`` report and then, once the repair
    runs, an ``unwound`` or ``failed`` report. Some tests only care about the
    detection that follows a later attempt, so they filter on the action.

    Args:
        queue: The running service's exposure-report queue.
        action: The action the test is waiting for.

    Returns:
        The next exposure report carrying that action.
    """
    while True:
        report = await _next_exposure(queue)
        if report.action == action:
            return report


async def _publish_book(service: ArbExecutionService, book: Book) -> None:
    """Publish one book and wait until the service's exit cache holds it.

    Args:
        service: The running armed service.
        book: The book to publish. Its own ``received_ts_ms`` decides freshness.

    Raises:
        AssertionError: If the book has not reached the cache within a bounded
            wait, which would make an exit test nondeterministic.
    """
    service.bus.publish(book)
    key = (book.venue, book.asset_id)
    for _ in range(200):
        if key in service._books:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"book {key} did not reach the service cache")


@contextmanager
def _captured_logs() -> Iterator[list[str]]:
    """Collect loguru output of a command run, with the command's log setup disabled.

    ``main`` calls ``setup_logging``, which removes every installed handler and
    writes a file under ``logs/``; the command's own setup is replaced so the
    collecting sink survives and no test run leaves a log file behind.

    Yields:
        The list every emitted log line is appended to.
    """
    lines: list[str] = []
    with patch("script.arb_exec.__main__.setup_logging"):
        handler_id = logger.add(lines.append)
        try:
            yield lines
        finally:
            logger.remove(handler_id)


class _FakeTelegramApi:
    """Stand in for ``httpx.AsyncClient.post`` so no test message leaves the process."""

    def __init__(self, status_code: int = 200) -> None:
        """Record every attempted send and answer with a fixed status.

        Args:
            status_code: Status the fake Bot API answers with; non-2xx makes
                the real telegram sink drop the message as it would on an error.
        """
        self.status_code = status_code
        self.texts: list[str] = []
        self.payloads: list[dict[str, object]] = []

    async def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
        """Record the body and text of one ``sendMessage`` call.

        Args:
            url: Bot API endpoint; unused, the fake serves every endpoint.
            json: Request body carrying ``chat_id``, ``text`` and optionally
                ``parse_mode``.

        Returns:
            A response with the configured status code.
        """
        self.payloads.append(dict(json))
        self.texts.append(str(json["text"]))
        return httpx.Response(self.status_code, json={"ok": self.status_code < 300})


def _telegram_sink() -> None:
    """Import the real telegram sink once, with placeholder credentials.

    The sink's credentials module raises at import without credentials and
    ``load_dotenv`` never overrides the environment, so a patched environment is
    enough to cache the production sink for a test that never reaches the
    network. Importing it again with real credentials is a no-op, so this stays
    honest in a configured environment too.
    """
    with patch.dict("os.environ", _TELEGRAM_ENV):
        importlib.import_module("src.sinks.telegram.service")


class ArbExecConfigTests(unittest.TestCase):
    """Exercise strict decoding, cross-field validation and pair-shape support."""

    def test_seed_is_readable_but_incomplete(self) -> None:
        """Keep the operator asset-only seed explicit about missing execution data."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "seed.toml"
            path.write_text(_seed_text())
            config = load_config(path)

        polymarket = config.polymarket
        self.assertIsNotNone(polymarket)
        if polymarket is None:
            self.fail("seed config has no Polymarket section")
        self.assertEqual(len(polymarket.assets), 6)
        with self.assertRaisesRegex(ConfigError, "incomplete arb_exec config"):
            resolve(config)

    def test_complete_config_resolves_all_pair_shapes(self) -> None:
        """Accept same-venue, cross-venue and multi-leg pairs with defaults."""
        resolved = _resolve_text(_config_text())

        self.assertEqual(resolved.execution.leg_notional_target, 2)
        self.assertEqual(resolved.execution.max_signal_age_ms, 1000)
        self.assertEqual(resolved.execution.balance_refresh_ms, 60_000)
        self.assertEqual(resolved.polymarket_assets, ("1", "2"))
        self.assertEqual(resolved.hyperliquid_coins, ("#44650", "#44651"))
        self.assertEqual(len(resolved.polymarket_metadata), 2)
        self.assertEqual([pair.id for pair in resolved.pairs], [1, 2, 3])
        self.assertEqual(len(resolved.pairs[0].legs), 2)
        self.assertEqual(resolved.pairs[1].legs[1].venue, "hyperliquid")
        self.assertEqual(len(resolved.pairs[2].legs), 3)

    def test_balance_refresh_ms_override_is_resolved(self) -> None:
        """Carry an explicit balance-ledger TTL into the resolved execution settings."""
        resolved = _resolve_text(_config_text(balance_refresh_ms="250"))

        self.assertEqual(resolved.execution.balance_refresh_ms, 250)

    def test_non_positive_balance_refresh_ms_is_rejected(self) -> None:
        """Reject a balance-ledger TTL that would never fire."""
        with self.assertRaisesRegex(ConfigError, "balance_refresh_ms must be >= 0"):
            _resolve_text(_config_text(balance_refresh_ms="-1"))
        with self.assertRaisesRegex(ConfigError, "balance_refresh_ms must be > 0"):
            _resolve_text(_config_text(balance_refresh_ms="0"))

    def test_malformed_balance_refresh_ms_is_rejected(self) -> None:
        """Reject a balance-ledger TTL that is not an integer."""
        with self.assertRaisesRegex(ConfigError, "balance_refresh_ms must be a non-negative"):
            _resolve_text(_config_text(balance_refresh_ms="soon"))

    def test_risk_defaults_are_resolved(self) -> None:
        """Default the optional risk section to the operator-confirmed threshold."""
        resolved = _resolve_text(_config_text())

        self.assertEqual(resolved.risk.max_unmatched_usdc, Decimal("20"))

    def test_risk_threshold_override_is_resolved(self) -> None:
        """Carry an explicit unmatched-exposure threshold into the resolved risk limits."""
        resolved = _resolve_text(_config_text(extra='\n[risk]\nmax_unmatched_usdc = "5"\n'))

        self.assertEqual(resolved.risk.max_unmatched_usdc, Decimal("5"))

    def test_non_positive_risk_threshold_is_rejected(self) -> None:
        """Reject a breaker threshold that would never halt trading."""
        with self.assertRaisesRegex(ConfigError, "max_unmatched_usdc must be > 0"):
            _resolve_text(_config_text(extra='\n[risk]\nmax_unmatched_usdc = "0"\n'))

    def test_risk_exit_defaults_are_resolved(self) -> None:
        """Default to complete-first repair with a five-cent floor and 1s book age."""
        resolved = _resolve_text(_config_text())

        self.assertEqual(resolved.risk.exit_mode, "complete_else_unwind")
        self.assertEqual(resolved.risk.max_exit_slippage, Decimal("0.05"))
        self.assertEqual(resolved.risk.exit_book_max_age_ms, 1000)

    def test_risk_exit_overrides_are_resolved(self) -> None:
        """Carry explicit exit-safety limits into the resolved risk settings."""
        extra = (
            '\n[risk]\nexit_mode = "unwind"\nmax_exit_slippage = "0.02"'
            '\nexit_book_max_age_ms = "2500"\n'
        )
        resolved = _resolve_text(_config_text(extra=extra))

        self.assertEqual(resolved.risk.exit_mode, "unwind")
        self.assertEqual(resolved.risk.max_exit_slippage, Decimal("0.02"))
        self.assertEqual(resolved.risk.exit_book_max_age_ms, 2500)

    def test_unknown_exit_mode_is_rejected(self) -> None:
        """Reject a repair mode this stage does not implement."""
        with self.assertRaisesRegex(ConfigError, "exit_mode must be"):
            _resolve_text(_config_text(extra='\n[risk]\nexit_mode = "hold"\n'))

    def test_negative_exit_slippage_is_rejected(self) -> None:
        """Reject a slippage bound that would demand a price above entry."""
        with self.assertRaisesRegex(ConfigError, "max_exit_slippage must be >= 0"):
            _resolve_text(_config_text(extra='\n[risk]\nmax_exit_slippage = "-0.01"\n'))

    def test_non_positive_book_age_is_rejected(self) -> None:
        """Reject a book age that would make every book stale immediately."""
        with self.assertRaisesRegex(ConfigError, "exit_book_max_age_ms must be > 0"):
            _resolve_text(_config_text(extra='\n[risk]\nexit_book_max_age_ms = "0"\n'))

    def test_target_below_confirmed_minimum_is_rejected(self) -> None:
        """Reject a finite target below the confirmed one-USDC minimum."""
        with self.assertRaisesRegex(ConfigError, "leg_notional_target.*>= 1"):
            _resolve_text(_config_text(target="0.99"))

    def test_missing_metadata_is_rejected(self) -> None:
        """Reject an executable pair set without one entry per PM asset."""
        markets = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true
"""
        with self.assertRaisesRegex(ConfigError, "missing.*metadata"):
            _resolve_text(_config_text(markets=markets))

    def test_duplicate_metadata_is_rejected(self) -> None:
        """Reject duplicate metadata even when the values would be compatible."""
        markets = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "2"
tick_size = "0.001"
neg_risk = false
"""
        with self.assertRaisesRegex(ConfigError, "duplicate.*metadata"):
            _resolve_text(_config_text(markets=markets))

    def test_unknown_toml_field_is_rejected(self) -> None:
        """Keep typos in the execution section hard errors."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(_config_text(extra='\n[unknown]\nvalue = "x"\n'))
            with self.assertRaisesRegex(ConfigError, "unknown field"):
                load_config(path)


class ArbExecObservationTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the observation composition: datasets, service wiring and planned reports."""

    async def _shutdown(self, services: Sequence[Service]) -> None:
        """Shut composed services down in reverse order, as the runner does.

        Args:
            services: Services composed by the wiring under test.
        """
        for service in reversed(services):
            await service.shutdown()

    def test_parquet_registry_covers_every_expected_dataset(self) -> None:
        """Keep the recorded datasets and their folders in step with the spec table."""
        specs = [spec for spec in PARQUET_MODELS if isinstance(spec, tuple)]

        self.assertEqual(
            {label for _model, label in specs},
            {
                "polymarket_book",
                "polymarket_price_change",
                "hyperliquid_l2_snapshot",
                "hyperliquid_l2_update",
                "hyperliquid_l2_book_snapshot",
                "book",
                "arb_signal",
                "execution_report",
                "exposure_report",
            },
        )
        self.assertEqual({model for model, _label in specs}, _EXPECTED_MODELS)

    async def test_wire_composes_observation_pipeline_without_execution_clients(self) -> None:
        """Compose sinks, both strategies and both venues, constructing no venue client."""
        services = _wire(_resolve_text(_config_text()), DEFAULT_FLUSH_ROWS)
        try:
            # Telegram is wired only when its credentials resolve, so it is excluded here.
            names = [type(s).__name__ for s in services if type(s).__name__ != "TelegramService"]
            self.assertEqual(
                names,
                [
                    "ParquetSink",
                    "ArbDetectService",
                    "ArbExecutionService",
                    "ClobBookService",
                    "ClobMarketFeed",
                    "OutcomeBookService",
                    "L2Feed",
                ],
            )
            sink = next(s for s in services if isinstance(s, ParquetSink))
            self.assertEqual(set(sink.SUBSCRIBES_TO), _EXPECTED_MODELS)
        finally:
            await self._shutdown(services)

    async def test_absent_venue_section_opens_no_venue_connection(self) -> None:
        """Wire no feed services for a venue the config does not subscribe to."""
        polymarket_only = """
[polymarket]
assets = ["1", "2"]

[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "2"
tick_size = "0.01"
neg_risk = true

[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    { venue = "polymarket", asset = "1", weight = "1" },
    { venue = "polymarket", asset = "2", weight = "1" },
]
"""
        hyperliquid_only = """
[hyperliquid]
coins = ["44650", "44651"]

[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    { venue = "hyperliquid", asset = "44650", weight = "1" },
    { venue = "hyperliquid", asset = "44651", weight = "1" },
]
"""
        for text, absent in (
            (polymarket_only, ("OutcomeBookService", "L2Feed")),
            (hyperliquid_only, ("ClobBookService", "ClobMarketFeed")),
        ):
            services = _wire(_resolve_text(text), DEFAULT_FLUSH_ROWS)
            try:
                names = [type(s).__name__ for s in services]
                for name in absent:
                    self.assertNotIn(name, names)
                self.assertIn("ArbExecutionService", names)
            finally:
                await self._shutdown(services)

    async def test_fired_signal_plans_one_equal_quantity_report(self) -> None:
        """Report every fired signal as a planned report carrying the derived size."""
        signal = _signal()
        report = await _one_report(signal)

        self.assertEqual(report.pair_id, 2)
        self.assertEqual(report.status, "planned")
        self.assertEqual(report.detected_ts_ms, signal.detected_ts_ms)
        self.assertEqual(report.completed_ts_ms, report.started_ts_ms)
        self.assertIsNone(report.error)
        self.assertEqual(report.requested_size, Decimal("20.00"))
        self.assertEqual(report.cheapest_leg_notional, Decimal("2.0000"))
        self.assertEqual(report.total_notional, Decimal("18.0000"))
        self.assertEqual([leg.price for leg in report.legs], [Decimal("0.10"), Decimal("0.80")])
        self.assertEqual([leg.status for leg in report.legs], ["planned", "planned"])
        self.assertEqual([leg.venue for leg in report.legs], ["polymarket", "hyperliquid"])
        self.assertEqual(
            [leg.requested_size for leg in report.legs],
            [Decimal("20.00"), Decimal("20.00")],
        )
        self.assertEqual(
            [leg.requested_notional for leg in report.legs],
            [Decimal("2.0000"), Decimal("16.0000")],
        )

    async def test_refused_signal_publishes_a_skipped_report_with_no_quantity(self) -> None:
        """Turn a gate rejection into one skipped report instead of a plan."""
        report = await _one_report(_signal(ts_ms=_SIGNAL_TS_MS))

        self.assertEqual(report.status, "skipped")
        self.assertIsNotNone(report.error)
        assert report.error is not None
        self.assertIn("pair 2 signal is", report.error)
        self.assertIn("1000ms limit", report.error)
        self.assertIsNone(report.requested_size)
        self.assertIsNone(report.cheapest_leg_notional)
        self.assertIsNone(report.total_notional)
        self.assertEqual([leg.requested_size for leg in report.legs], [None, None])
        self.assertIsNone(report.legs[0].requested_notional)
        self.assertEqual([leg.status for leg in report.legs], ["planned", "planned"])

    async def test_planned_report_lands_in_the_execution_report_dataset(self) -> None:
        """Prove the generic sink writes the nested report schema to its own dataset."""
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            bus = EventBus()
            resolved = _resolve_text(_config_text())
            sink = ParquetSink(bus, PARQUET_MODELS, out_dir=out_dir)
            service = ArbExecutionService(
                bus, resolved.pairs, resolved.execution, resolved.polymarket_metadata
            )
            reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
            tasks = [
                asyncio.create_task(sink.run(), name="ParquetSink"),
                asyncio.create_task(service.run(), name="ArbExecutionService"),
            ]
            try:
                bus.publish(_signal())
                await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
                await _drain()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self._shutdown([sink, service])

            files = sorted((out_dir / "execution_report").rglob("*.parquet"))
            self.assertEqual(len(files), 1)
            frame = pl.read_parquet(files[0])
            self.assertEqual(frame.height, 1)
            row = frame.row(0, named=True)
            self.assertEqual(row["pair_id"], 2)
            self.assertEqual(row["status"], "planned")
            self.assertEqual(row["requested_size"], Decimal("20.000000"))
            self.assertEqual(row["total_notional"], Decimal("18.000000"))
            self.assertEqual(len(row["legs"]), 2)
            self.assertEqual(row["legs"][0]["asset_id"], "1")
            self.assertEqual(row["legs"][1]["requested_notional"], Decimal("16.000000"))

    def test_formatters_render_signal_and_report_detail(self) -> None:
        """Render both Telegram messages as named tables with sizes, USD and latency."""
        names = {
            ("polymarket", "1"): "HOME WIN YES",
            ("hyperliquid", "#44650"): "DRAW NO",
        }
        signal = _signal(
            prices=(Decimal("0.47"), Decimal("0.50")),
            sizes=(Decimal("20"), Decimal("20")),
            latencies_ms=(142, 61),
        )
        signal_text = format_signal(signal, names)
        report_text = format_report(_report(), names)

        self.assertIn("ARB #2 long | cost 0.9700 &lt; target 1.0000 - edge 0.0100", signal_text)
        self.assertIn("<pre>", signal_text)
        self.assertIn("name               v    price   shares      usd book_lat", signal_text)
        self.assertIn("HOME WIN YES", signal_text)
        self.assertIn("DRAW NO", signal_text)
        self.assertIn("PM   0.4700", signal_text)
        self.assertIn("HL   0.5000", signal_text)
        self.assertIn("     9.40", signal_text)
        self.assertIn("    10.00", signal_text)
        self.assertIn("142ms", signal_text)
        self.assertIn("61ms", signal_text)
        self.assertIn("TOTAL", signal_text)
        self.assertIn("19.40", signal_text)
        self.assertIn("EXEC pair 1 partial: size=20", report_text)
        self.assertIn("cheapest=2.00 total=18.00", report_text)
        self.assertIn("error=pair attempt incomplete", report_text)
        self.assertIn("<pre>", report_text)
        self.assertIn("HOME WIN YES", report_text)
        self.assertIn("2.00", report_text)
        self.assertIn("16.00", report_text)
        self.assertIn("18.00", report_text)

    def test_signal_factory_reads_names_from_the_resolved_config(self) -> None:
        """Freeze config leg names into the formatter without any runtime lookup."""
        fixture = (
            _config_text()
            .replace('target = "2.0"', 'target = "1.0"')
            .replace(
                '    { venue = "polymarket", asset = "1", weight = "1" },\n'
                '    { venue = "hyperliquid", asset = "44650", weight = "1" },',
                '    { venue = "polymarket", asset = "1", weight = "1", name = "HOME WIN YES" },\n'
                '    { venue = "hyperliquid", asset = "44650", weight = "1", name = "DRAW NO" },',
            )
        )
        formatter = entry.make_signal_formatter(_resolve_text(fixture))

        text = formatter(_signal())

        self.assertIn("HOME WIN YES", text)
        self.assertIn("DRAW NO", text)
        self.assertNotIn("44650", text)

    def test_signal_table_escapes_and_truncates_long_names(self) -> None:
        """Keep HTML metacharacters escaped without breaking the column layout."""
        names = {("polymarket", "1"): "A <LONG> & UNWIELDY OUTCOME NAME"}

        text = format_signal(_signal(), names)

        self.assertIn("&lt;LONG&gt; &amp; UNWIEL…", text)
        self.assertNotIn("<LONG>", text)
        self.assertEqual(len([line for line in text.splitlines() if " PM " in line]), 1)

    async def test_planned_report_formatter_marks_unknown_fill_numbers(self) -> None:
        """Keep a planned report readable: known notionals, no book latency yet."""
        text = format_report(await _one_report(_signal()))

        self.assertIn("EXEC pair 2 planned: size=20", text)
        self.assertIn("cheapest=2.00 total=18.00", text)
        self.assertIn("0.1000", text)
        self.assertIn("2.00", text)
        self.assertIn("18.00", text)
        self.assertIn("TOTAL", text)
        self.assertNotIn("error=", text)
        self.assertNotIn("ms\n", text)

    async def test_skipped_report_formatter_shows_the_gate_message(self) -> None:
        """Keep a refused signal's reason and unknown amounts on its own message."""
        text = format_report(await _one_report(_signal(ts_ms=_SIGNAL_TS_MS)))

        self.assertIn("EXEC pair 2 skipped: size=- cheapest=- total=-", text)
        self.assertIn("error=", text)
        self.assertIn("1000ms limit", text)
        self.assertIn("<pre>", text)
        self.assertIn("TOTAL", text)
        self.assertIn(" -", text)


class ArbExecAttemptTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the attempted path: per-leg venue outcomes and report-only failures."""

    def _clients(
        self, polymarket: OrderResult | Exception, hyperliquid: OrderResult | Exception
    ) -> tuple[dict[Venue, ExecutionClient], _FakeExecutionClient, _FakeExecutionClient]:
        """Arm the pair-2 fixture with one scripted client per venue.

        Args:
            polymarket: Scripted outcome for the Polymarket leg ``1``.
            hyperliquid: Scripted outcome for the Hyperliquid leg ``#44650``.

        Returns:
            The client mapping to arm the service with, plus both fakes so a test
            can assert what each one was asked to do.
        """
        pm = _FakeExecutionClient("polymarket", {"1": polymarket})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": hyperliquid})
        return {"polymarket": pm, "hyperliquid": hl}, pm, hl

    async def test_filled_attempt_reports_oid_fill_numbers_and_the_buy_ioc_order(self) -> None:
        """Report a clean fill with each venue's own oid form, fills and cloid."""
        clients, pm, hl = self._clients(
            _filled("0xabc123", Decimal("0.10")), _filled(44651, Decimal("0.80"), cloid="0xcloid")
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "filled")
        self.assertIsNone(report.error)
        self.assertEqual(report.requested_size, Decimal("20"))
        self.assertEqual(report.cheapest_leg_notional, Decimal("2.0000"))
        self.assertEqual(report.total_notional, Decimal("18.0000"))
        self.assertEqual([leg.status for leg in report.legs], ["filled", "filled"])
        self.assertEqual([leg.oid_text for leg in report.legs], ["0xabc123", "44651"])
        self.assertEqual([leg.filled_size for leg in report.legs], [Decimal("20"), Decimal("20")])
        self.assertEqual([leg.avg_price for leg in report.legs], [Decimal("0.10"), Decimal("0.80")])
        self.assertEqual([leg.client_order_id for leg in report.legs], [None, "0xcloid"])
        self.assertEqual(
            [leg.requested_notional for leg in report.legs],
            [Decimal("2.0000"), Decimal("16.0000")],
        )
        self.assertLessEqual(report.started_ts_ms, report.completed_ts_ms)
        for leg in report.legs:
            assert leg.submitted_ts_ms is not None
            assert leg.resolved_ts_ms is not None
            self.assertLessEqual(leg.submitted_ts_ms, leg.resolved_ts_ms)
            self.assertLessEqual(leg.submitted_ts_ms, report.completed_ts_ms)

        self.assertEqual(len(pm.orders), 1)
        self.assertEqual(len(hl.orders), 1)
        for order, price in ((pm.orders[0], Decimal("0.10")), (hl.orders[0], Decimal("0.80"))):
            self.assertEqual(order.direction, "buy")
            self.assertEqual(order.order_type, "limit")
            self.assertEqual(order.tif, "ioc")
            self.assertEqual(order.size, Decimal("20"))
            self.assertEqual(order.price, price)
        self.assertTrue(pm.closed)
        self.assertTrue(hl.closed)

    async def test_rejected_leg_is_reported_without_any_compensating_order(self) -> None:
        """Keep a one-leg fill visible as partial exposure and place nothing else."""
        clients, pm, hl = self._clients(
            _filled("0xabc123", Decimal("0.10")),
            _result("error", error="Insufficient margin", client_order_id="0xcloid"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "partial")
        self.assertEqual(report.error, "Insufficient margin")
        self.assertEqual([leg.status for leg in report.legs], ["filled", "error"])
        self.assertEqual(report.legs[1].error, "Insufficient margin")
        self.assertEqual(report.legs[1].client_order_id, "0xcloid")
        self.assertIsNone(report.legs[1].oid_text)
        self.assertEqual(len(pm.orders), 1)
        self.assertEqual(len(hl.orders), 1)

    async def test_every_leg_rejected_reports_one_joined_pair_error(self) -> None:
        """Report a dead attempt as an error carrying each venue's own rejection."""
        clients, _pm, _hl = self._clients(
            _result("error", error="not enough balance"),
            _result("error", error="Insufficient margin"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "error")
        self.assertEqual(report.error, "not enough balance; Insufficient margin")
        self.assertEqual([leg.status for leg in report.legs], ["error", "error"])

    async def test_ambiguous_submission_is_unknown_and_keeps_its_cloid(self) -> None:
        """Report an unestablished submission as unknown, not as a rejection."""
        clients, _pm, hl = self._clients(
            _filled("0xabc123", Decimal("0.10")),
            ExecutionError("exchange transport failure: read timeout", client_order_id="0xcloid"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "partial")
        self.assertEqual([leg.status for leg in report.legs], ["filled", "unknown"])
        self.assertEqual(report.legs[1].client_order_id, "0xcloid")
        self.assertIsNotNone(report.legs[1].error)
        assert report.legs[1].error is not None
        self.assertIn("read timeout", report.legs[1].error)
        self.assertEqual(len(hl.orders), 1)

    async def test_ambiguous_submission_with_no_fill_reports_the_pair_unknown(self) -> None:
        """Let an unestablished leg outrank a definite rejection while nothing filled."""
        clients, _pm, _hl = self._clients(
            _result("error", error="not enough balance"),
            ExecutionError("exchange returned HTTP 500", client_order_id="0xcloid"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "unknown")
        self.assertEqual([leg.status for leg in report.legs], ["error", "unknown"])

    async def test_short_fill_is_reported_as_a_partial_leg(self) -> None:
        """Keep a venue's short fill visible instead of rounding it up to a fill."""
        clients, _pm, _hl = self._clients(
            _filled("0xabc123", Decimal("0.10"), size=Decimal("5")),
            _filled(44651, Decimal("0.80"), cloid="0xcloid"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "partial")
        self.assertEqual([leg.status for leg in report.legs], ["partial", "filled"])
        self.assertEqual(report.legs[0].filled_size, Decimal("5"))
        self.assertEqual(report.legs[0].requested_size, Decimal("20"))
        self.assertIsNone(report.error)

    async def test_unresolved_venue_statuses_report_unknown_and_cancel_nothing(self) -> None:
        """Surface a resting or pending answer to an immediate-or-cancel order."""
        clients, _pm, _hl = self._clients(
            _result("resting", oid="0xabc123"),
            _result("pending", oid=44651, client_order_id="0xcloid"),
        )
        report = await _one_report(_signal(), clients)

        self.assertEqual(report.status, "unknown")
        self.assertIsNone(report.error)
        self.assertEqual([leg.status for leg in report.legs], ["resting", "pending"])
        self.assertEqual([leg.oid_text for leg in report.legs], ["0xabc123", "44651"])

    async def test_leg_venue_without_a_client_is_skipped_before_any_order(self) -> None:
        """Refuse to place half an arb when only one leg's venue is armed."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        report = await _one_report(_signal(), {"polymarket": pm})

        self.assertEqual(report.status, "skipped")
        assert report.error is not None
        self.assertIn("no armed execution client for venue hyperliquid", report.error)
        self.assertEqual(pm.orders, [])
        self.assertTrue(pm.closed)

    async def test_second_signal_for_an_in_flight_pair_is_skipped(self) -> None:
        """Keep one attempt per pair: a signal arriving mid-attempt is reported, not stacked."""
        gate = asyncio.Event()
        pm = _FakeExecutionClient(
            "polymarket", {"1": _filled("0xabc123", Decimal("0.10"))}, gate=gate
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _filled(44651, Decimal("0.80"), cloid="0xcloid")},
            gate=gate,
        )
        pm.seed(Decimal("1000"))
        hl.seed(Decimal("1000"))
        bus = EventBus()
        resolved = _resolve_text(_config_text())
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
        )
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            bus.publish(_signal())
            skipped = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(skipped.status, "skipped")
            assert skipped.error is not None
            self.assertIn("already has an execution in flight", skipped.error)
            self.assertIsNone(skipped.requested_size)
            gate.set()
            report = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(report.status, "filled")
        self.assertEqual(len(pm.orders), 1)
        self.assertEqual(len(hl.orders), 1)

    async def test_observation_mode_still_plans_without_touching_a_venue(self) -> None:
        """Keep the unarmed composition planning: no client is required to report."""
        report = await _one_report(_signal())

        self.assertEqual(report.status, "planned")
        self.assertEqual([leg.status for leg in report.legs], ["planned", "planned"])


class ArbExecExposureMathTests(unittest.TestCase):
    """Exercise the pure ledger, residual and deduplicated exposure helpers."""

    def _pair(self, pair_id: int) -> ResolvedPair:
        """Return one fixture pair by id.

        Args:
            pair_id: The fixture pair to select.

        Returns:
            The resolved pair.
        """
        return next(pair for pair in _resolve_text(_config_text()).pairs if pair.id == pair_id)

    def _leg(
        self,
        venue: Venue,
        asset_id: str,
        status: ExecutionLegStatus,
        *,
        size: str = "2",
        price: str = "0.10",
        filled: str | None = None,
    ) -> ExecutionLegReport:
        """Build one leg report for a hand-rolled attempt.

        Args:
            venue: The leg's venue.
            asset_id: The leg's venue-native instrument.
            status: The venue's leg status.
            size: The requested quantity.
            price: The leg's top ask.
            filled: The venue's filled quantity; defaults to the requested size
                for a filled or partial leg.

        Returns:
            The leg report.
        """
        quantity = Decimal(size)
        if filled is not None:
            filled_size: Decimal | None = Decimal(filled)
        elif status in {"filled", "partial"}:
            filled_size = quantity
        else:
            filled_size = None
        return ExecutionLegReport(
            venue=venue,
            asset_id=asset_id,
            requested_size=quantity,
            price=Decimal(price),
            requested_notional=quantity * Decimal(price),
            status=status,
            filled_size=filled_size,
            avg_price=Decimal(price) if filled_size is not None else None,
        )

    def _report(self, pair_id: int, legs: list[ExecutionLegReport]) -> ExecutionReport:
        """Wrap hand-rolled legs in an execution report.

        Args:
            pair_id: The pair the legs belong to.
            legs: The attempt's legs.

        Returns:
            The execution report.
        """
        return ExecutionReport(
            pair_id=pair_id,
            status="partial",
            detected_ts_ms=_SIGNAL_TS_MS,
            started_ts_ms=_SIGNAL_TS_MS,
            completed_ts_ms=_SIGNAL_TS_MS,
            requested_size=Decimal("2"),
            cheapest_leg_notional=Decimal("0.20"),
            total_notional=Decimal("0.20"),
            legs=legs,
        )

    def test_buys_accumulate_and_a_residual_is_valued_at_entry(self) -> None:
        """Keep a completed pair's position when a later attempt fills one more leg."""
        held: dict[PositionKey, Decimal] = {}
        cost_basis: dict[PositionKey, Decimal] = {}
        pair = self._pair(2)
        first = self._report(
            2,
            [
                self._leg("polymarket", "1", "filled", size="2", price="0.10"),
                self._leg("hyperliquid", "#44650", "filled", size="2", price="0.80"),
            ],
        )
        second = self._report(
            2,
            [
                self._leg("polymarket", "1", "filled", size="2", price="0.10"),
                self._leg("hyperliquid", "#44650", "error", size="2", price="0.80"),
            ],
        )

        apply_report(held, cost_basis, first)
        apply_report(held, cost_basis, second)

        self.assertEqual(held[(2, "1")], Decimal("4"))
        self.assertEqual(held[(2, "#44650")], Decimal("2"))
        self.assertEqual(cost_basis[(2, "1")], Decimal("0.40"))
        self.assertEqual(cost_basis[(2, "#44650")], Decimal("1.60"))
        self.assertEqual(pair_residuals(pair, held), [Decimal("2"), Decimal("0")])
        self.assertFalse(pair_is_flat(pair, held))
        self.assertEqual(pair_exposure(pair, held, cost_basis), Decimal("0.20"))

    def test_equal_quantities_are_flat_and_an_unknown_leg_is_held_whole(self) -> None:
        """Treat a balanced pair as flat and an ambiguous leg conservatively."""
        held: dict[PositionKey, Decimal] = {}
        cost_basis: dict[PositionKey, Decimal] = {}
        pair = self._pair(2)

        apply_report(
            held,
            cost_basis,
            self._report(
                2,
                [
                    self._leg("polymarket", "1", "filled", price="0.10"),
                    self._leg("hyperliquid", "#44650", "filled", price="0.80"),
                ],
            ),
        )
        self.assertTrue(pair_is_flat(pair, held))
        self.assertEqual(pair_exposure(pair, held, cost_basis), Decimal("0"))

        apply_report(
            held,
            cost_basis,
            self._report(
                2,
                [self._leg("hyperliquid", "#44650", "unknown", price="0.80")],
            ),
        )
        self.assertEqual(held[(2, "#44650")], Decimal("4"))
        self.assertFalse(pair_is_flat(pair, held))

    def test_aggregate_counts_one_shared_instrument_once(self) -> None:
        """Deduplicate a shared token across two pairs before summing exposure."""
        held: dict[PositionKey, Decimal] = {}
        cost_basis: dict[PositionKey, Decimal] = {}
        pairs = {pair.id: pair for pair in _resolve_text(_config_text()).pairs}

        apply_report(
            held,
            cost_basis,
            self._report(
                1,
                [
                    self._leg("polymarket", "1", "filled", price="0.10"),
                    self._leg("polymarket", "2", "error", price="0.80"),
                ],
            ),
        )
        apply_report(
            held,
            cost_basis,
            self._report(
                2,
                [
                    self._leg("polymarket", "1", "filled", price="0.10"),
                    self._leg("hyperliquid", "#44650", "error", price="0.80"),
                ],
            ),
        )

        self.assertEqual(pair_exposure(pairs[1], held, cost_basis), Decimal("0.20"))
        self.assertEqual(pair_exposure(pairs[2], held, cost_basis), Decimal("0.20"))
        self.assertEqual(aggregate_exposure(pairs.values(), held, cost_basis), Decimal("0.20"))


class ArbExecExposureServiceTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the ledger, pair latch and breaker on a running armed service."""

    def _clients(
        self,
        *,
        pm_outcomes: Mapping[str, OrderResult | Exception],
        hl_outcomes: Mapping[str, OrderResult | Exception],
        pm_sells: Mapping[str, OrderResult | Exception] | None = None,
        hl_sells: Mapping[str, OrderResult | Exception] | None = None,
    ) -> dict[Venue, _FakeExecutionClient]:
        """Build one fake client per venue with scripted per-asset outcomes.

        Args:
            pm_outcomes: Polymarket buy outcomes keyed by asset id.
            hl_outcomes: Hyperliquid buy outcomes keyed by coin.
            pm_sells: Polymarket sell outcomes keyed by asset id; buys stand in
                when absent.
            hl_sells: Hyperliquid sell outcomes keyed by coin; buys stand in
                when absent.

        Returns:
            The armed client mapping.
        """
        return {
            "polymarket": _FakeExecutionClient("polymarket", pm_outcomes, sells=pm_sells),
            "hyperliquid": _FakeExecutionClient("hyperliquid", hl_outcomes, sells=hl_sells),
        }

    async def test_one_leg_fill_latches_the_pair_and_the_next_signal_is_skipped(self) -> None:
        """Report the exposure, then skip every later signal for the same pair."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={
                "#44650": _result("error", error="Insufficient margin"),
            },
        )
        async with _running_armed(clients) as (service, reports, exposures):
            service.bus.publish(_signal())
            report = await _next_report(reports)
            detected = await _next_exposure(exposures)

            self.assertEqual(report.status, "partial")
            self.assertEqual(detected.action, "detected")
            self.assertEqual(detected.exposure_after, Decimal("2.00"))
            self.assertEqual(service._held[(2, "1")], Decimal("20"))

            service.bus.publish(_signal())
            skipped = await _next_report(reports)

        self.assertEqual(skipped.status, "skipped")
        assert skipped.error is not None
        self.assertIn("pair 2 holds unmatched exposure 2.00 USDC on polymarket 1", skipped.error)
        self.assertIn("attempt skipped until the pair is flat", skipped.error)
        self.assertEqual(len(clients["polymarket"].orders), 1)
        self.assertEqual(len(clients["hyperliquid"].orders), 1)

    async def test_a_second_pair_still_trades_while_one_pair_is_latched(self) -> None:
        """Keep the latch per pair: an unrelated pair still executes."""
        clients = self._clients(
            pm_outcomes={
                "1": _filled("0xabc123", Decimal("0.10")),
                "2": _filled("0xdef456", Decimal("0.80")),
            },
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        async with _running_armed(clients) as (service, reports, _exposures):
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")

            service.bus.publish(_signal(pair_id=1, legs=_PM_PAIR_LEGS))
            second = await _next_report(reports)

        self.assertEqual(second.status, "filled")
        self.assertEqual(len(clients["polymarket"].orders), 3)

    async def test_breaker_halts_every_pair_and_publishes_one_halted_report(self) -> None:
        """Trip once on the threshold, then refuse every later armed attempt."""
        clients = self._clients(
            pm_outcomes={
                "1": _filled("0xabc123", Decimal("0.10")),
                "2": _filled("0xdef456", Decimal("0.80")),
            },
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        risk = ResolvedRisk(max_unmatched_usdc=Decimal("1.50"))
        async with _running_armed(clients, risk) as (service, reports, exposures):
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            self.assertEqual((await _next_exposure(exposures)).action, "detected")
            halted = await _next_exposure(exposures)

            service.bus.publish(_signal(pair_id=1, legs=_PM_PAIR_LEGS))
            skipped = await _next_report(reports)

        self.assertEqual(halted.action, "halted")
        self.assertEqual(halted.exposure_after, Decimal("2.00"))
        assert halted.error is not None
        self.assertIn("circuit breaker", halted.error)
        self.assertEqual(skipped.status, "skipped")
        assert skipped.error is not None
        self.assertIn("circuit breaker: unmatched exposure 2.00", skipped.error)
        self.assertIn("trading halted until the venues confirm flat", skipped.error)
        self.assertTrue(service._breaker_tripped)

    async def test_shared_token_does_not_trip_the_breaker_twice(self) -> None:
        """Count one naked token once, however many sibling pairs name it."""
        clients = self._clients(
            pm_outcomes={
                "1": _filled("0xabc123", Decimal("0.10")),
                "2": _result("error", error="not enough balance"),
            },
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        risk = ResolvedRisk(max_unmatched_usdc=Decimal("2.50"))
        async with _running_armed(clients, risk) as (service, reports, exposures):
            service.bus.publish(_signal(pair_id=1, legs=_PM_PAIR_LEGS))
            self.assertEqual((await _next_report(reports)).status, "partial")
            first = await _next_exposure_action(exposures, "detected")

            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            second = await _next_exposure_action(exposures, "detected")

        self.assertEqual(first.exposure_after, Decimal("2.00"))
        self.assertEqual(second.exposure_after, Decimal("2.00"))
        self.assertFalse(service._breaker_tripped)

    async def test_a_confirmed_one_leg_fill_is_unwound_at_the_live_bid(self) -> None:
        """Sell exactly the confirmed residual once, at the bid, and credit the balance."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"))},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            self.assertEqual((await _next_exposure(exposures)).action, "detected")
            repair = await _next_exposure(exposures)

            self.assertIsNone(service._blocked_reason(2))
            balance = service._ledger["polymarket"].balance

        self.assertEqual(repair.action, "unwound")
        self.assertEqual(repair.status, "flat")
        self.assertEqual(repair.exposure_before, Decimal("2.00"))
        self.assertEqual(repair.exposure_after, Decimal("0"))
        self.assertIsNone(repair.error)
        self.assertEqual(len(repair.legs), 1)
        exit_leg = repair.legs[0]
        self.assertEqual(exit_leg.direction, "sell")
        self.assertEqual(exit_leg.requested_size, Decimal("20"))
        self.assertEqual(exit_leg.price, Decimal("0.09"))
        self.assertEqual(exit_leg.status, "filled")
        sell = clients["polymarket"].orders[-1]
        self.assertEqual(sell.direction, "sell")
        self.assertEqual(sell.size, Decimal("20"))
        self.assertEqual(sell.price, Decimal("0.09"))
        self.assertEqual(sell.tif, "ioc")
        self.assertFalse(sell.reduce_only)
        self.assertEqual(balance, Decimal("999.80"))

    async def test_no_exit_is_submitted_on_a_missing_book(self) -> None:
        """Leave the residual latched when no book can price the exit."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.status, "partial")
        self.assertEqual(repair.exposure_after, Decimal("2.00"))
        assert repair.error is not None
        self.assertIn("no fresh book", repair.error)
        self.assertEqual(len(clients["polymarket"].orders), 1)
        self.assertEqual(len(clients["hyperliquid"].orders), 1)

    async def test_no_exit_is_submitted_on_a_stale_book(self) -> None:
        """Treat a book older than the configured age as missing rather than pricing it."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book(
                    "polymarket",
                    "1",
                    Decimal("0.10"),
                    Decimal("100"),
                    bid=Decimal("0.09"),
                    received_ts_ms=_now_ms() - 5000,
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "failed")
        assert repair.error is not None
        self.assertIn("no fresh book", repair.error)
        self.assertEqual(len(clients["polymarket"].orders), 1)

    async def test_no_exit_is_submitted_below_the_price_floor(self) -> None:
        """Refuse to sell below entry minus the slippage bound."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.04")),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.exposure_after, Decimal("2.00"))
        assert repair.error is not None
        self.assertIn("below exit floor 0.05", repair.error)
        self.assertEqual(len(clients["polymarket"].orders), 1)

    async def test_no_exit_below_the_hyperliquid_minimum_notional(self) -> None:
        """Leave a sub-one-USDC Hyperliquid residual for the operator."""
        clients = self._clients(
            pm_outcomes={"1": _result("error", error="not enough balance")},
            hl_outcomes={"#44650": _filled(44651, Decimal("0.80"), size=Decimal("1"))},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.80"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.exposure_after, Decimal("0.80"))
        assert repair.error is not None
        self.assertIn("USDC minimum", repair.error)
        self.assertEqual(len(clients["hyperliquid"].orders), 1)

    async def test_a_partial_exit_reduces_the_residual_and_keeps_the_latch(self) -> None:
        """Apply the confirmed sell quantity, keep the remainder latched, and skip the pair."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"), size=Decimal("10"))},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)
            held = service._held[(2, "1")]

            service.bus.publish(_signal())
            skipped = await _next_report(reports)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.status, "partial")
        self.assertEqual(repair.exposure_after, Decimal("1.00"))
        self.assertEqual(held, Decimal("10"))
        self.assertIn("left latched", repair.error or "")
        self.assertEqual(skipped.status, "skipped")
        self.assertIn("pair 2 holds unmatched exposure 1.00 USDC", skipped.error or "")

    async def test_an_unknown_leg_is_never_sold(self) -> None:
        """Hold an ambiguous leg conservatively but never build an exit for it."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"), size=Decimal("10"))},
            hl_outcomes={"#44650": ExecutionError("transport timeout")},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.80"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.status, "unknown")
        self.assertEqual(repair.legs, [])
        assert repair.error is not None
        self.assertIn("no confirmed fill", repair.error)
        self.assertEqual(len(clients["hyperliquid"].orders), 1)

    async def test_only_one_exit_is_submitted_per_instrument_per_run(self) -> None:
        """Let the first pair's confirmed exit consume a shared token; leave the second latched."""
        clients = self._clients(
            pm_outcomes={
                "1": _filled("0xabc123", Decimal("0.10")),
                "2": _result("error", error="not enough balance"),
            },
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"))},
        )
        risk = ResolvedRisk(max_unmatched_usdc=Decimal("100"), repair_costs=(Decimal("0.98"),))
        async with _running_armed(clients, risk) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            service.bus.publish(_signal(pair_id=1, legs=_PM_PAIR_LEGS))
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            self.assertEqual((await _next_exposure(exposures)).action, "unwound")

            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            second = await _next_exposure(exposures)

        self.assertEqual(second.action, "failed")
        assert second.error is not None
        self.assertIn("already submitted", second.error)
        sells = [order for order in clients["polymarket"].orders if order.direction == "sell"]
        self.assertEqual(len(sells), 1)

    async def test_a_still_profitable_pair_is_completed_and_never_sold(self) -> None:
        """Buy the missing leg at its live ask and leave the confirmed side untouched."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        clients["hyperliquid"].queue(
            "#44650",
            _result("error", error="Insufficient margin"),
            _filled(44652, Decimal("0.80")),
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.79"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            self.assertEqual((await _next_exposure(exposures)).action, "detected")
            repair = await _next_exposure(exposures)
            held = dict(service._held)
            self.assertIsNone(service._blocked_reason(2))

        self.assertEqual(repair.action, "completed")
        self.assertEqual(repair.status, "flat")
        self.assertEqual(repair.exposure_before, Decimal("2.00"))
        self.assertEqual(repair.exposure_after, Decimal("0"))
        self.assertIsNone(repair.error)
        self.assertEqual(len(repair.legs), 1)
        completion = repair.legs[0]
        self.assertEqual(completion.direction, "buy")
        self.assertEqual(completion.requested_size, Decimal("20"))
        self.assertEqual(completion.price, Decimal("0.80"))
        self.assertEqual(completion.status, "filled")
        self.assertEqual(
            [order.direction for order in clients["hyperliquid"].orders], ["buy", "buy"]
        )
        self.assertEqual(len(clients["polymarket"].orders), 1)
        self.assertEqual(held[(2, "1")], Decimal("20"))
        self.assertEqual(held[(2, "#44650")], Decimal("20"))

    async def test_an_unprofitable_completion_unwinds_instead(self) -> None:
        """Refuse to complete above ``target - edge`` and sell the confirmed side."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"))},
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.95"),
                    Decimal("100"),
                    bid=Decimal("0.94"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "unwound")
        self.assertEqual(repair.status, "flat")
        self.assertEqual([leg.direction for leg in repair.legs], ["sell"])
        self.assertEqual([order.direction for order in clients["hyperliquid"].orders], ["buy"])
        self.assertEqual(
            [order.direction for order in clients["polymarket"].orders], ["buy", "sell"]
        )

    async def test_an_unfunded_completion_falls_back_to_unwinding(self) -> None:
        """Keep the repair inside the balance gate and sell when it cannot be funded."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"))},
        )
        clients["hyperliquid"]._balance_script = [Decimal("1")]
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.79"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "unwound")
        self.assertEqual(repair.status, "flat")
        self.assertEqual([order.direction for order in clients["hyperliquid"].orders], ["buy"])
        sells = [order for order in clients["polymarket"].orders if order.direction == "sell"]
        self.assertEqual(len(sells), 1)

    async def test_a_partial_completion_reduces_the_residual_and_keeps_the_latch(self) -> None:
        """Apply the completed quantity, leave the rest latched when no exit can price it."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
        )
        clients["hyperliquid"].queue(
            "#44650",
            _result("error", error="Insufficient margin"),
            _filled(44652, Decimal("0.80"), size=Decimal("5")),
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.79"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)
            held = dict(service._held)
            blocked = service._blocked_reason(2)

        self.assertEqual(repair.action, "failed")
        self.assertEqual(repair.status, "partial")
        self.assertEqual(repair.exposure_after, Decimal("1.50"))
        assert repair.error is not None
        self.assertIn("completion left residual 1.50 USDC latched", repair.error)
        self.assertEqual(held[(2, "1")], Decimal("20"))
        self.assertEqual(held[(2, "#44650")], Decimal("5"))
        assert blocked is not None
        self.assertIn("pair 2 holds unmatched exposure 1.50 USDC", blocked)

    async def test_a_short_completion_then_unwind_reports_both_legs(self) -> None:
        """Report the completion buy and the unwind sell that together level the pair."""
        clients = self._clients(
            pm_outcomes={"1": _filled("0xabc123", Decimal("0.10"))},
            hl_outcomes={"#44650": _result("error", error="Insufficient margin")},
            pm_sells={"1": _filled("0xsell01", Decimal("0.09"), size=Decimal("10"))},
        )
        clients["hyperliquid"].queue(
            "#44650",
            _result("error", error="Insufficient margin"),
            _filled(44652, Decimal("0.80"), size=Decimal("10")),
        )
        async with _running_armed(clients) as (service, reports, exposures):
            await _publish_book(
                service,
                _book("polymarket", "1", Decimal("0.10"), Decimal("100"), bid=Decimal("0.09")),
            )
            await _publish_book(
                service,
                _book(
                    "hyperliquid",
                    "#44650",
                    Decimal("0.80"),
                    Decimal("100"),
                    bid=Decimal("0.79"),
                ),
            )
            service.bus.publish(_signal())
            self.assertEqual((await _next_report(reports)).status, "partial")
            await _next_exposure(exposures)
            repair = await _next_exposure(exposures)

        self.assertEqual(repair.action, "unwound")
        self.assertEqual(repair.status, "flat")
        self.assertEqual(repair.exposure_after, Decimal("0"))
        self.assertEqual(
            [(leg.direction, leg.requested_size, leg.filled_size) for leg in repair.legs],
            [("buy", Decimal("20"), Decimal("10")), ("sell", Decimal("10"), Decimal("10"))],
        )


class ArbExecBalanceGateTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the per-venue balance ledger and the reserve-on-accept gate."""

    async def test_short_venue_skips_the_whole_attempt_before_any_order(self) -> None:
        """Skip every leg when one venue cannot cover its own legs' notional."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        report = await _one_report(
            _signal(),
            {"polymarket": pm, "hyperliquid": hl},
            balances={"polymarket": Decimal("20"), "hyperliquid": Decimal("4.10")},
        )

        self.assertEqual(report.status, "skipped")
        self.assertEqual(
            report.error,
            "hyperliquid balance 4.10 < required 16.00 for its legs:"
            " attempt skipped until the venue can cover the order",
        )
        self.assertIsNone(report.requested_size)
        self.assertIsNone(report.total_notional)
        self.assertEqual([leg.status for leg in report.legs], ["planned", "planned"])
        self.assertEqual(pm.orders, [])
        self.assertEqual(hl.orders, [])

    async def test_same_venue_legs_sum_into_one_requirement(self) -> None:
        """Gate a two-leg single-venue pair against one summed venue requirement."""
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10")), "2": _filled("0xdef456", Decimal("0.80"))},
        )
        report = await _one_report(
            _signal(
                legs=_PM_PAIR_LEGS,
                prices=(Decimal("0.10"), Decimal("0.80")),
                pair_id=1,
            ),
            {"polymarket": pm},
            balances={"polymarket": Decimal("10")},
        )

        self.assertEqual(report.status, "skipped")
        assert report.error is not None
        self.assertIn("polymarket balance 10 < required 18.0000 for its legs", report.error)
        self.assertEqual(pm.orders, [])

    async def test_available_exactly_at_the_requirement_trades(self) -> None:
        """Let a venue whose balance equals its legs' sum cover the attempt."""
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10")), "2": _filled("0xdef456", Decimal("0.80"))},
        )
        report = await _one_report(
            _signal(
                legs=_PM_PAIR_LEGS,
                prices=(Decimal("0.10"), Decimal("0.80")),
                pair_id=1,
            ),
            {"polymarket": pm},
            balances={"polymarket": Decimal("18.00")},
        )

        self.assertEqual(report.status, "filled")
        self.assertEqual(len(pm.orders), 2)

    async def test_funded_pair_trades_unchanged(self) -> None:
        """Keep a fully funded armed attempt trading as the gate would never touch it."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        report = await _one_report(
            _signal(),
            {"polymarket": pm, "hyperliquid": hl},
            balances={"polymarket": Decimal("20"), "hyperliquid": Decimal("20")},
        )

        self.assertEqual(report.status, "filled")
        self.assertEqual(len(pm.orders), 1)
        self.assertEqual(len(hl.orders), 1)

    async def test_unreadable_venue_refuses_the_run_before_any_report(self) -> None:
        """Refuse an armed run whose venue read fails, before any order or report."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        pm.seed(Decimal("20"))
        resolved = _resolve_text(_config_text())
        bus = EventBus()
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
        )

        with self.assertRaisesRegex(BalanceSeedError, "hyperliquid balance seed failed"):
            await service.run()

        self.assertTrue(reports.empty())
        self.assertEqual(pm.orders, [])
        self.assertEqual(hl.orders, [])
        await service.shutdown()

    async def test_flat_positions_seed_every_asset_then_trade(self) -> None:
        """Read every configured instrument at arm, log each zero, then trade."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        pm.seed(Decimal("1000"))
        hl.seed(Decimal("1000"))
        resolved = _resolve_text(_config_text())
        bus = EventBus()
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
            resolved.polymarket_assets,
            resolved.hyperliquid_coins,
        )
        with _captured_logs() as lines:
            task = asyncio.create_task(service.run(), name="ArbExecutionService")
            try:
                bus.publish(_signal())
                report = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await service.shutdown()

        self.assertEqual(report.status, "filled")
        self.assertEqual(pm.position_read_assets, [("1", "2")])
        self.assertEqual(hl.position_read_assets, [("#44650", "#44651")])
        self.assertTrue(any("armed polymarket: position 1 = 0" in line for line in lines))
        self.assertTrue(any("armed polymarket: position 2 = 0" in line for line in lines))
        self.assertTrue(any("armed hyperliquid: position #44650 = 0" in line for line in lines))
        self.assertTrue(any("armed hyperliquid: position #44651 = 0" in line for line in lines))

    async def test_held_position_refuses_the_run_before_any_order(self) -> None:
        """Refuse an armed run that finds inventory, naming the venue and asset."""
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10"))},
            positions={"1": Decimal("2")},
        )
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        pm.seed(Decimal("20"))
        hl.seed(Decimal("20"))
        resolved = _resolve_text(_config_text())
        bus = EventBus()
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
            resolved.polymarket_assets,
            resolved.hyperliquid_coins,
        )

        with self.assertRaisesRegex(ExposureNotFlatError, "polymarket holds 2 of 1"):
            await service.run()

        self.assertTrue(reports.empty())
        self.assertEqual(pm.orders, [])
        self.assertEqual(hl.orders, [])
        await service.shutdown()

    async def test_unreadable_positions_refuse_the_run_before_any_report(self) -> None:
        """Refuse an armed run whose venue cannot report what it holds."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _filled(44651, Decimal("0.80"))},
            position_error=ExecutionError("position read refused"),
        )
        pm.seed(Decimal("20"))
        hl.seed(Decimal("20"))
        resolved = _resolve_text(_config_text())
        bus = EventBus()
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
            resolved.polymarket_assets,
            resolved.hyperliquid_coins,
        )

        with self.assertRaisesRegex(ExposureSeedError, "hyperliquid position seed failed"):
            await service.run()

        self.assertTrue(reports.empty())
        self.assertEqual(pm.orders, [])
        self.assertEqual(hl.orders, [])
        await service.shutdown()

    async def test_skipped_attempt_latches_nothing(self) -> None:
        """Re-judge every signal: two short-balance signals each get their own skip."""
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        pm.seed(Decimal("1.00"))
        hl.seed(Decimal("20"))
        bus = EventBus()
        resolved = _resolve_text(_config_text())
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
        )
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            bus.publish(_signal())
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        reason = (
            "polymarket balance 1.00 < required 2.00 for its legs:"
            " attempt skipped until the venue can cover the order"
        )
        for report in (first, second):
            self.assertEqual(report.status, "skipped")
            self.assertEqual(report.error, reason)
        self.assertEqual(pm.orders, [])
        self.assertEqual(hl.orders, [])

    async def test_in_flight_reservation_makes_an_overlapping_attempt_skip(self) -> None:
        """Price an in-flight attempt into a second attempt's gate on the same venue.

        Pair 2 reserves 2 USDC on Polymarket and 16 on Hyperliquid while its
        legs sit in flight. Pair 3 needs 18 of Polymarket (both legs sum) and
        16 of Hyperliquid, so with 20 seeded per venue the reservation leaves
        Hyperliquid 4 available and pair 3 is skipped whole — while a third
        signal after pair 2 settles trades normally, proving the reservation
        is released and nothing is latched. The settle re-adopts each venue's
        own balance answer, scripted back to 20 here, so the third attempt is
        judged on the venue's word rather than on the spent estimate.
        """
        gate = asyncio.Event()
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10")), "2": _filled("0xdef456", Decimal("0.80"))},
            gate=gate,
            balance_script=[Decimal("20")],
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {
                "#44650": _filled(44651, Decimal("0.80"), cloid="0xcloid"),
                "#44651": _filled(44661, Decimal("0.80")),
            },
            gate=gate,
            balance_script=[Decimal("20")],
        )
        pm.seed(Decimal("20"))
        hl.seed(Decimal("20"))
        pair3_prices = (Decimal("0.10"), Decimal("0.80"), Decimal("0.80"))
        pair3_sizes = (Decimal("100"), Decimal("100"), Decimal("100"))
        bus = EventBus()
        resolved = _resolve_text(_config_text())
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            {"polymarket": pm, "hyperliquid": hl},
        )
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            while not pm.orders:
                await _drain(1)
            bus.publish(
                _signal(legs=_PAIR3_LEGS, prices=pair3_prices, sizes=pair3_sizes, pair_id=3)
            )
            skipped = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(skipped.pair_id, 3)
            self.assertEqual(skipped.status, "skipped")
            self.assertEqual(
                skipped.error,
                "hyperliquid balance 4.00 < required 16.00 for its legs:"
                " attempt skipped until the venue can cover the order",
            )
            self.assertEqual(len(pm.orders), 1)
            self.assertEqual(len(hl.orders), 1)

            gate.set()
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.pair_id, 2)
            self.assertEqual(first.status, "filled")
            await _await_reads([pm, hl], 2)

            bus.publish(
                _signal(legs=_PAIR3_LEGS, prices=pair3_prices, sizes=pair3_sizes, pair_id=3)
            )
            third = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(third.pair_id, 3)
        self.assertEqual(third.status, "filled")
        self.assertEqual(len(pm.orders), 3)
        self.assertEqual(len(hl.orders), 2)


class ArbExecBalanceRefreshTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the ledger's settle accounting and its refresh triggers, offline.

    Every test drives the real service over the bus with fake clients whose
    ``available_balance`` answers are scripted, so the settle adjustment, the
    settle re-adoption, the evidence-forced re-adoption and the TTL
    maintenance sweep are all observable through the gate's own skip reasons
    without any venue connection.
    """

    def _service(
        self,
        clients: Mapping[Venue, _FakeExecutionClient],
        balances: Mapping[Venue, Decimal],
        balance_refresh_ms: str = "60000",
    ) -> tuple[ArbExecutionService, EventBus, asyncio.Queue[ExecutionReport]]:
        """Build an armed service on a fresh bus and subscribe to its reports.

        Args:
            clients: Armed fake clients, keyed by venue.
            balances: The per-venue USDC seed the service reads at the start of
                its run; the fakes answer it.
            balance_refresh_ms: The ledger's maintenance interval.

        Returns:
            The service, its bus and the queue its reports are published to.
        """
        for venue, client in clients.items():
            client.seed(balances[venue])
        bus = EventBus()
        resolved = _resolve_text(_config_text(balance_refresh_ms=balance_refresh_ms))
        service = ArbExecutionService(
            bus,
            resolved.pairs,
            resolved.execution,
            resolved.polymarket_metadata,
            clients,
        )
        return service, bus, bus.subscribe({ExecutionReport})

    async def test_settle_adopts_the_venue_answer_over_the_estimate(self) -> None:
        """Charge the actual spend at settle, then replace the estimate with the venue's.

        Pair 2 spends 2 USDC on Polymarket and 16 on Hyperliquid, so the
        adjusted estimates are 18.00 and 4.00; the venues answer 17.50 and
        3.40, and the next signals are gated on those adopted numbers —
        pair 3 misses Polymarket by 0.50 and pair 2 misses Hyperliquid, each
        with the venue's own figure in its skip reason.
        """
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10"))},
            balance_script=[Decimal("17.50")],
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _filled(44651, Decimal("0.80"))},
            balance_script=[Decimal("3.40")],
        )
        service, bus, reports = self._service(
            {"polymarket": pm, "hyperliquid": hl},
            {"polymarket": Decimal("20"), "hyperliquid": Decimal("20")},
        )
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.status, "filled")
            await _await_reads([pm, hl], 2)

            bus.publish(
                _signal(
                    legs=_PAIR3_LEGS,
                    prices=(Decimal("0.10"), Decimal("0.80"), Decimal("0.80")),
                    sizes=(Decimal("100"), Decimal("100"), Decimal("100")),
                    pair_id=3,
                )
            )
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            bus.publish(_signal())
            third = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(second.status, "skipped")
        assert second.error is not None
        self.assertIn("polymarket balance 17.50 < required 18.00 for its legs", second.error)
        self.assertEqual(third.status, "skipped")
        assert third.error is not None
        self.assertIn("hyperliquid balance 3.40 < required 16.00 for its legs", third.error)
        self.assertEqual(len(pm.orders), 1)
        self.assertEqual(len(hl.orders), 1)

    async def test_settle_keeps_the_adjusted_estimate_when_the_refresh_fails(self) -> None:
        """Gate on the spend-adjusted estimate when the venue cannot be re-read.

        Pair 2 spends 2 USDC on Polymarket out of a 19.00 seed, so the adjusted
        estimate is 17.00; the balance re-read fails (no scripted answer), the
        estimate stays, and pair 3 — which needs 18.0000 of Polymarket — is
        skipped on it rather than on the stale 19.00 seed.
        """
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": _filled(44651, Decimal("0.80"))})
        service, bus, reports = self._service(
            {"polymarket": pm, "hyperliquid": hl},
            {"polymarket": Decimal("19.00"), "hyperliquid": Decimal("20")},
        )
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.status, "filled")
            await _await_reads([pm, hl], 2)

            bus.publish(
                _signal(
                    legs=_PAIR3_LEGS,
                    prices=(Decimal("0.10"), Decimal("0.80"), Decimal("0.80")),
                    sizes=(Decimal("100"), Decimal("100"), Decimal("100")),
                    pair_id=3,
                )
            )
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(second.status, "skipped")
        assert second.error is not None
        self.assertIn("polymarket balance 17.00 < required 18.00 for its legs", second.error)

    async def test_unknown_leg_is_charged_its_full_requested_notional(self) -> None:
        """Reserve the conservative cost of a leg whose outcome stayed unknown.

        Pair 2's Hyperliquid leg dies ambiguously, so the settle charges its
        full 16.00 requested notional against the 17.00 seed and the next
        signal finds only 1.00 available there — the conservative interim
        accounting before any venue answer can correct it.
        """
        pm = _FakeExecutionClient("polymarket", {"1": _filled("0xabc123", Decimal("0.10"))})
        hl = _FakeExecutionClient("hyperliquid", {"#44650": RuntimeError("transport hiccup")})
        service, bus, reports = self._service(
            {"polymarket": pm, "hyperliquid": hl},
            {"polymarket": Decimal("20"), "hyperliquid": Decimal("17.00")},
        )
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.status, "partial")
            await _await_reads([pm, hl], 2)

            bus.publish(
                _signal(
                    legs=_PAIR3_LEGS,
                    prices=(Decimal("0.10"), Decimal("0.80"), Decimal("0.80")),
                    sizes=(Decimal("100"), Decimal("100"), Decimal("100")),
                    pair_id=3,
                )
            )
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(second.status, "skipped")
        assert second.error is not None
        self.assertIn("hyperliquid balance 1.00 < required 16.00 for its legs", second.error)

    async def test_insufficient_balance_evidence_forces_a_venue_refresh(self) -> None:
        """Re-adopt a venue whose leg was rejected for insufficient funds.

        Neither leg fills, so the pair is not latched. Pair 2's Hyperliquid leg
        is rejected with ``Insufficient margin`` and nothing was spent there, so
        only the evidence trigger re-reads it; the venue answers 10.00 and the
        next signal for the pair is skipped on that answer instead of trading
        against the stale 20.00 seed. Polymarket, whose leg the venue also
        rejected, is re-adopted by the same evidence trigger.
        """
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _result("error", error="Insufficient margin")},
            balance_script=[Decimal("17.50")],
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _result("error", error="Insufficient margin")},
            balance_script=[Decimal("10.00")],
        )
        service, bus, reports = self._service(
            {"polymarket": pm, "hyperliquid": hl},
            {"polymarket": Decimal("20"), "hyperliquid": Decimal("20")},
        )
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.status, "error")
            await _await_reads([pm, hl], 2)

            bus.publish(_signal())
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            bus.publish(
                _signal(legs=_PM_PAIR_LEGS, prices=(Decimal("0.10"), Decimal("0.80")), pair_id=1)
            )
            third = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(second.status, "skipped")
        assert second.error is not None
        self.assertIn("hyperliquid balance 10.00 < required 16.00 for its legs", second.error)
        self.assertEqual(third.status, "skipped")
        assert third.error is not None
        self.assertIn("polymarket balance 17.50 < required 18.0000 for its legs", third.error)

    async def test_maintenance_loop_adopts_a_topped_up_balance(self) -> None:
        """Make an operator top-up visible within one TTL interval.

        Polymarket is seeded at 1.00, so pair 1 is skipped whole; the
        maintenance loop then re-adopts the venue's 25.00 answer, and the very
        next signal for the pair trades. The sweep covers every ledger venue,
        so Hyperliquid is re-adopted to 5.00 in the same pass.
        """
        pm = _FakeExecutionClient(
            "polymarket",
            {"1": _filled("0xabc123", Decimal("0.10")), "2": _filled("0xdef456", Decimal("0.80"))},
            balance_script=[Decimal("25.00")],
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _filled(44651, Decimal("0.80"))},
            balance_script=[Decimal("5.00")],
        )
        service, bus, reports = self._service(
            {"polymarket": pm, "hyperliquid": hl},
            {"polymarket": Decimal("1.00"), "hyperliquid": Decimal("20")},
            balance_refresh_ms="20",
        )
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(
                _signal(legs=_PM_PAIR_LEGS, prices=(Decimal("0.10"), Decimal("0.80")), pair_id=1)
            )
            first = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            self.assertEqual(first.status, "skipped")
            assert first.error is not None
            self.assertIn("polymarket balance 1.00 < required 18.00", first.error)
            await _await_reads([pm, hl], 2)

            bus.publish(
                _signal(legs=_PM_PAIR_LEGS, prices=(Decimal("0.10"), Decimal("0.80")), pair_id=1)
            )
            second = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
            bus.publish(_signal())
            third = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

        self.assertEqual(second.status, "filled")
        self.assertEqual(third.status, "skipped")
        assert third.error is not None
        self.assertIn("hyperliquid balance 5.00 < required 16.00 for its legs", third.error)
        self.assertEqual(len(pm.orders), 2)


class ArbExecAttemptSinkTests(unittest.IsolatedAsyncioTestCase):
    """Prove one attempted report reaches its parquet dataset and the telegram sink."""

    @classmethod
    def setUpClass(cls) -> None:
        """Make the production telegram sink importable without a real bot token."""
        _telegram_sink()

    def test_exposure_formatter_carries_the_action_values_and_exit_leg(self) -> None:
        """Render an exposure report with its values, error and self-describing leg."""
        report = ExposureReport(
            pair_id=2,
            trigger_detected_ts_ms=_SIGNAL_TS_MS,
            action="unwound",
            status="flat",
            exposure_before=Decimal("2.00"),
            exposure_after=Decimal("0"),
            started_ts_ms=_SIGNAL_TS_MS + 10,
            completed_ts_ms=_SIGNAL_TS_MS + 20,
            legs=[
                ExecutionLegReport(
                    venue="polymarket",
                    asset_id="1",
                    requested_size=Decimal("20"),
                    price=Decimal("0.10"),
                    requested_notional=Decimal("2.00"),
                    status="filled",
                    direction="sell",
                    filled_size=Decimal("20"),
                    avg_price=Decimal("0.10"),
                )
            ],
        )

        message = format_exposure(report, {("polymarket", "1"): "HOME WIN YES"})

        self.assertIn("EXPOSURE pair 2 unwound/flat: before=2.00 after=0.00", message)
        self.assertIn("HOME WIN YES", message)
        self.assertIn("0.1000", message)
        self.assertIn("2.00", message)
        self.assertIn("TOTAL", message)
        self.assertIn("<pre>", message)

    async def test_attempt_report_lands_in_parquet_and_telegram_with_normalized_oid(self) -> None:
        """Record one partial attempt as a row and one message carrying its oid."""
        api = _FakeTelegramApi()
        pm = _FakeExecutionClient(
            "polymarket", {"1": _filled("0xabc123", Decimal("0.10"), size=Decimal("5"))}
        )
        hl = _FakeExecutionClient(
            "hyperliquid",
            {"#44650": _result("error", error="Insufficient margin", client_order_id="0xcloid")},
        )
        pm.seed(Decimal("1000"))
        hl.seed(Decimal("1000"))
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            bus = EventBus()
            resolved = _resolve_text(_config_text())
            sink = ParquetSink(bus, PARQUET_MODELS, out_dir=out_dir)
            telegram = entry._telegram(bus, resolved)
            assert telegram is not None
            service = ArbExecutionService(
                bus,
                resolved.pairs,
                resolved.execution,
                resolved.polymarket_metadata,
                {"polymarket": pm, "hyperliquid": hl},
            )
            reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
            with patch.object(httpx.AsyncClient, "post", api.post):
                tasks = [
                    asyncio.create_task(sink.run(), name="ParquetSink"),
                    asyncio.create_task(telegram.run(), name="TelegramService"),
                    asyncio.create_task(service.run(), name="ArbExecutionService"),
                ]
                try:
                    bus.publish(_signal())
                    report = await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
                    await _drain()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    for composed in (service, telegram, sink):
                        await composed.shutdown()

            self.assertEqual(report.status, "partial")
            files = sorted((out_dir / "execution_report").rglob("*.parquet"))
            self.assertEqual(len(files), 1)
            frame = pl.read_parquet(files[0])
            self.assertEqual(frame.height, 1)
            row = frame.row(0, named=True)
            self.assertEqual(row["pair_id"], 2)
            self.assertEqual(row["status"], "partial")
            self.assertEqual(row["requested_size"], Decimal("20.000000"))
            self.assertEqual(row["error"], "Insufficient margin")
            self.assertEqual(
                [(leg["status"], leg["oid_text"]) for leg in row["legs"]],
                [("partial", "0xabc123"), ("error", None)],
            )
            self.assertEqual(row["legs"][0]["filled_size"], Decimal("5.000000"))

            exec_messages = [text for text in api.texts if text.startswith("EXEC pair 2")]
            self.assertEqual(len(exec_messages), 1)
            message = exec_messages[0]
            self.assertIn("EXEC pair 2 partial: size=20", message)
            self.assertIn("error=Insufficient margin", message)
            self.assertIn("0.1000", message)
            self.assertIn("0.8000", message)
            self.assertIn("18.00", message)
            self.assertIn("TOTAL", message)
            self.assertIn("<pre>", message)
            self.assertEqual(len(pm.orders), 1)
            self.assertEqual(len(hl.orders), 1)
            self.assertTrue(all(p.get("parse_mode") == "HTML" for p in api.payloads))

    async def test_plain_callable_handler_sends_no_parse_mode(self) -> None:
        """Keep the sample main's plain-callable registry valid and unmarked."""
        from src.sinks.telegram.service import TelegramService

        api = _FakeTelegramApi()
        bus = EventBus()
        with patch.object(httpx.AsyncClient, "post", api.post):
            telegram = TelegramService(bus, {IntMessage: lambda event: f"int: {event.value}"})
            bus.publish(IntMessage(7))
            await telegram.drain()
            await telegram.shutdown()

        self.assertEqual(api.payloads, [{"chat_id": "0", "text": "int: 7"}])

    async def test_wired_signal_alert_is_html_marked(self) -> None:
        """Prove the production signal formatter goes out as an HTML table."""
        api = _FakeTelegramApi()
        bus = EventBus()
        resolved = _resolve_text(_config_text().replace('target = "2.0"', 'target = "1.0"'))
        telegram = entry._telegram(bus, resolved)
        assert telegram is not None
        with patch.object(httpx.AsyncClient, "post", api.post):
            bus.publish(_signal())
            await telegram.drain()
            await telegram.shutdown()

        self.assertEqual(len(api.payloads), 1)
        self.assertEqual(api.payloads[0].get("parse_mode"), "HTML")
        self.assertIn("<pre>", str(api.payloads[0]["text"]))

    async def test_marked_formatter_sets_html_parse_mode(self) -> None:
        """Send an HTML-marked formatter's text with ``parse_mode`` set."""
        from src.sinks.telegram.service import HTML_PARSE_MODE, MessageFormatter, TelegramService

        api = _FakeTelegramApi()
        bus = EventBus()
        with patch.object(httpx.AsyncClient, "post", api.post):
            telegram = TelegramService(
                bus,
                {
                    IntMessage: MessageFormatter(
                        formatter=lambda event: f"<pre>{event.value}</pre>",
                        parse_mode=HTML_PARSE_MODE,
                    )
                },
            )
            bus.publish(IntMessage(3))
            await telegram.drain()
            await telegram.shutdown()

        self.assertEqual(
            api.payloads,
            [{"chat_id": "0", "text": "<pre>3</pre>", "parse_mode": "HTML"}],
        )


class ArbExecPlannerTests(unittest.TestCase):
    """Exercise the equal-quantity planner and every preflight gate it applies."""

    def _plan(
        self,
        signal: ArbSignal,
        *,
        resolved: ResolvedArbExec | None = None,
        execution: ResolvedExecution | None = None,
        markets: Mapping[str, ResolvedPolymarketMarket] | None = None,
    ) -> ExecutionPlan:
        """Plan one signal against its config fixture pair.

        Args:
            signal: The fired signal to plan; its pair must exist in the config.
            resolved: Validated config supplying the pair and the Polymarket
                metadata; defaults to the complete cross-venue fixture.
            execution: Execution settings; default to the fixture's $2 target
                and 1000ms age limit.
            markets: Polymarket metadata override, to price a leg whose asset the
                config no longer pins; defaults to the fixture's own map.

        Returns:
            The plan for the signal.

        Raises:
            PreflightError: If any preflight gate refuses the signal, which is
                what the gate tests assert on.
        """
        config = resolved if resolved is not None else _resolve_text(_config_text())
        pair = next(pair for pair in config.pairs if pair.id == signal.pair_id)
        return plan_signal(
            signal,
            pair,
            execution if execution is not None else config.execution,
            now_ms=_now_ms(),
            markets=markets if markets is not None else config.polymarket_metadata,
        )

    def test_target_prices_plan_the_same_quantity_on_every_leg(self) -> None:
        """Size 0.10 and 0.80 legs for a $2 cheapest-leg target as 20 and 18 USDC out."""
        plan = self._plan(_signal(prices=_TARGET_PRICES))

        self.assertEqual(plan.size, Decimal("20.00"))
        self.assertEqual(plan.cheapest_leg_notional, Decimal("2.0000"))
        self.assertEqual(plan.total_notional, Decimal("18.0000"))
        self.assertEqual(
            [(leg.venue, leg.asset_id, leg.size) for leg in plan.legs],
            [
                ("polymarket", "1", Decimal("20.00")),
                ("hyperliquid", "#44650", Decimal("20.00")),
            ],
        )
        self.assertEqual(
            [leg.notional for leg in plan.legs], [Decimal("2.0000"), Decimal("16.0000")]
        )

    def test_quantity_rounds_up_onto_the_coarsest_venue_size_grid(self) -> None:
        """Round the target-derived quantity up so every venue can place it whole."""
        cross_venue = self._plan(_signal(prices=_DEEP_PRICES), execution=_execution("1"))
        polymarket_only = self._plan(
            _signal(pair_id=1, legs=_PM_PAIR_LEGS, prices=_DEEP_PRICES),
            execution=_execution("1"),
        )
        hyperliquid_only = self._plan(
            _signal(pair_id=1, legs=_HL_PAIR_LEGS, prices=_DEEP_PRICES),
            resolved=_resolve_text(_HL_ONLY_CONFIG),
            execution=_execution("1"),
        )

        self.assertLess(_RAW_QUANTITY, cross_venue.size)
        self.assertEqual(polymarket_only.size, Decimal("33.34"))
        self.assertEqual(cross_venue.size, Decimal("34"))
        self.assertEqual(hyperliquid_only.size, Decimal("34"))

    def test_top_size_below_the_derived_quantity_is_refused(self) -> None:
        """Refuse a leg that cannot absorb the whole quantity at its own top ask."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(prices=_TARGET_PRICES, sizes=(Decimal("100"), Decimal("19.99"))))

        self.assertIn("hyperliquid #44650 offers 19.99", str(raised.exception))
        self.assertIn("less than the required 20", str(raised.exception))

    def test_top_size_exactly_at_the_derived_quantity_is_accepted(self) -> None:
        """Accept the boundary: a leg offering exactly the planned quantity is enough."""
        plan = self._plan(
            _signal(prices=_TARGET_PRICES, sizes=(Decimal("20.00"), Decimal("20.00")))
        )

        self.assertEqual(plan.size, Decimal("20.00"))

    def test_quantity_above_max_size_is_refused_instead_of_capped(self) -> None:
        """Report a target that outgrows the pair's cap rather than shrinking the order."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(
                _signal(prices=_TARGET_PRICES),
                resolved=_resolve_text(_config_text(max_size="5")),
            )

        self.assertIn("above its max_size 5", str(raised.exception))
        self.assertIn("the order is not shrunk", str(raised.exception))

    def test_stale_signal_is_refused(self) -> None:
        """Refuse a signal detected longer ago than the configured age limit."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(ts_ms=_SIGNAL_TS_MS))

        self.assertIn("pair 2 signal is", str(raised.exception))
        self.assertIn("above the 1000ms limit", str(raised.exception))

    def test_stale_leg_is_refused_on_an_otherwise_fresh_signal(self) -> None:
        """Refuse a fresh signal whose one leg's book arrival is old."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(leg_age_ms=1500))

        self.assertRegex(str(raised.exception), r"book is 150[01]ms old")
        self.assertIn("above the 1000ms limit", str(raised.exception))

    def test_non_unit_weight_is_refused(self) -> None:
        """Refuse a weighted pair instead of treating it as an equal-quantity order."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(weight=Decimal("2")))

        self.assertIn("has weight 2", str(raised.exception))
        self.assertIn("unit weights only", str(raised.exception))

    def test_target_below_the_confirmed_minimum_is_refused(self) -> None:
        """Refuse a target under the operator-confirmed $1 venue minimum."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(prices=_TARGET_PRICES), execution=_execution("0.99"))

        self.assertIn("below the confirmed 1 USDC minimum", str(raised.exception))

    def test_polymarket_leg_without_fixed_metadata_is_refused(self) -> None:
        """Refuse to size a Polymarket leg whose size grid the config does not pin."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(prices=_TARGET_PRICES), markets={})

        self.assertIn("no fixed polymarket metadata for asset 1", str(raised.exception))

    def test_signal_pricing_a_different_leg_set_is_refused(self) -> None:
        """Refuse a signal whose legs do not match the pair the config declared."""
        with self.assertRaises(PreflightError) as raised:
            self._plan(_signal(pair_id=1))

        self.assertIn(
            "pair 1 leg polymarket 2 is not priced by the fired signal", str(raised.exception)
        )


_TEST_PK: Final[str] = "0x" + "11" * 32
"""Throwaway signing key for the arm tests; no test ever reaches an exchange with it."""

_TEST_EOA: Final[str] = Account.from_key(_TEST_PK).address
"""Address of :data:`_TEST_PK`, used to prove the arm log never prints the key itself."""

_TEST_WALLET: Final[str] = "0x2222222222222222222222222222222222222222"
"""A wallet distinct from the throwaway EOA, so it classifies as a deposit wallet."""

_ARM_ENV: Final[dict[str, str]] = {
    **_TELEGRAM_ENV,
    "POLYMARKET_PK": _TEST_PK,
    "POLYMARKET_WALLET": _TEST_WALLET,
    "POLYMARKET_API_KEY": "",
    "POLYMARKET_API_SECRET": "",
    "POLYMARKET_API_PASSPHRASE": "",
    "DOSAI_PK": _TEST_PK,
}
"""Every secret an armed run reads, so ``load_dotenv`` and the OS env never supply one."""


class _RunRecorder:
    """Stand in for ``run_all``: record the composed services and return at once.

    Composition is the part of an armed run the tests can inspect safely: the
    real runner would start the venue feeds and, with armed clients, place
    orders, so a test records the pipeline instead of running it. ``main`` owns
    the event loop, so the recorded services are driven afterwards from a fresh
    one, which is safe because no composed service was ever started in it.
    """

    def __init__(self) -> None:
        """Start with an empty record of composed services."""
        self.services: list[Service] = []

    async def __call__(self, services: Sequence[Service]) -> None:
        """Record the composed pipeline and return immediately.

        Args:
            services: The services the run would have started, in start order.
        """
        self.services = list(services)

    def of(self, kind: type[Service]) -> Service:
        """Return the one composed service of a type.

        Args:
            kind: The service class to look for.

        Returns:
            The composed service.

        Raises:
            AssertionError: If the pipeline does not hold exactly one of them.
        """
        found = [service for service in self.services if isinstance(service, kind)]
        if len(found) != 1:
            raise AssertionError(f"expected one {kind.__name__}, composed {self.services}")
        return found[0]

    def shutdown(self) -> None:
        """Shut the recorded pipeline down in reverse order, as the runner does."""

        async def drain() -> None:
            for service in reversed(self.services):
                await service.shutdown()

        asyncio.run(drain())


async def _drive_execution_service(services: Sequence[Service]) -> None:
    """Drive only the composed execution service so its arm-time seed runs.

    The refused-seed tests exercise the real service refusing inside
    ``run_all`` without starting the venue feeds. This stand-in awaits that one
    service and lets its :class:`BalanceSeedError` propagate, exactly as the
    real runner would after cancelling its siblings.

    Args:
        services: The services ``main`` composed, in start order.

    Raises:
        BalanceSeedError: If the execution service cannot seed its ledger.
    """
    service = next(service for service in services if isinstance(service, ArbExecutionService))
    await service.run()


def _client_mock(assets: Sequence[str] = ()) -> MagicMock:
    """Build a stand-in venue client whose awaited methods resolve cleanly.

    Args:
        assets: Asset ids the fixed-metadata preload should appear to have
            cached, so the arm log can count them.

    Returns:
        A mock client: ``preload_metadata`` returns a cache of that size,
        ``available_balance`` answers a 20 USDC seed, ``open_positions`` reports
        every requested asset flat, and ``aclose`` is awaitable, so the execution
        service can own and close it.
    """
    client = MagicMock()
    client.preload_metadata.return_value = dict.fromkeys(assets)
    client.available_balance = AsyncMock(return_value=Decimal("20"))
    client.open_positions = AsyncMock(
        side_effect=lambda asset_ids: dict.fromkeys(asset_ids, Decimal(0))
    )
    client.aclose = AsyncMock()
    return client


def _book(
    venue: Venue,
    asset_id: str,
    ask: Decimal,
    size: Decimal,
    *,
    bid: Decimal | None = None,
    received_ts_ms: int | None = None,
) -> Book:
    """Build a standardized top-of-book snapshot for one instrument.

    Args:
        venue: Instrument's venue.
        asset_id: Venue-native instrument id.
        ask: Price of the top ask level.
        size: Size offered at that level.
        bid: Price of the top bid level; absent makes the book bidless.
        received_ts_ms: Local arrival stamp; defaults to now, and an older stamp
            makes the book stale for exit pricing.

    Returns:
        A book with one ask level and, when given, one bid level.
    """
    stamp_ms = _now_ms() if received_ts_ms is None else received_ts_ms
    return Book(
        venue=venue,
        asset_id=asset_id,
        bids=[] if bid is None else [BookLevel(price=bid, size=size)],
        asks=[BookLevel(price=ask, size=size)],
        timestamp_ms=stamp_ms,
        conn_id="test",
        seq_id=1,
        received_ts_ms=stamp_ms,
    )


async def _detector_fires(recorder: _RunRecorder, books: Sequence[Book]) -> ArbSignal | None:
    """Run only the composed detector and return the first signal it publishes.

    Args:
        recorder: Holds the pipeline composed by a recorded run.
        books: Standardized books to publish, in order.

    Returns:
        The first fired signal, or None when the published books price no fire.
    """
    detector = recorder.of(ArbDetectService)
    bus = detector.bus
    signals: asyncio.Queue[ArbSignal] = bus.subscribe({ArbSignal})
    task = asyncio.create_task(detector.run(), name="ArbDetectService")
    try:
        for book in books:
            bus.publish(book)
        await _drain()
        if signals.empty():
            return None
        return await asyncio.wait_for(signals.get(), _EVENT_DRAIN_S)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _single_report(recorder: _RunRecorder, signal: ArbSignal) -> ExecutionReport:
    """Run only the composed execution service and return the one report it publishes.

    Args:
        recorder: Holds the pipeline composed by a recorded run.
        signal: The signal to publish onto the pipeline's bus.

    Returns:
        The execution service's single report for that signal.
    """
    service = recorder.of(ArbExecutionService)
    bus = service.bus
    reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
    task = asyncio.create_task(service.run(), name="ArbExecutionService")
    try:
        bus.publish(signal)
        return await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class ArbExecArmTests(unittest.TestCase):
    """Exercise the ``--arm`` preflight: nothing is armed until everything validates."""

    def _config(self, directory: str, text: str | None = None) -> Path:
        """Write a config fixture into a directory.

        Args:
            directory: Directory the config is written to.
            text: TOML fixture text; defaults to the complete cross-venue fixture.

        Returns:
            The written config path.
        """
        path = Path(directory) / "config.toml"
        path.write_text(_config_text() if text is None else text)
        return path

    def test_observation_never_constructs_an_authenticated_client(self) -> None:
        """Never read a secret or build a venue client without the explicit arm flag."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "run_all", recorder),
                patch.object(entry, "load_account") as pm_account,
                patch.object(entry, "load_wallet") as pm_wallet,
                patch.object(entry, "load_credentials") as pm_credentials,
                patch.object(entry, "load_hl_account") as hl_account,
                patch.object(entry, "PolymarketExecutionClient") as pm_client,
                patch.object(entry, "HyperliquidExecutionClient") as hl_client,
            ):
                main([str(path), "--dry-run"])
            recorder.shutdown()

        for loader in (pm_account, pm_wallet, pm_credentials, hl_account):
            loader.assert_not_called()
        pm_client.assert_not_called()
        hl_client.assert_not_called()
        self.assertIn("observation mode (--dry-run)", "\n".join(lines))
        self.assertIsInstance(recorder.of(ArbExecutionService), ArbExecutionService)

    def test_arm_refuses_a_missing_private_key_before_building_a_client(self) -> None:
        """Exit non-zero on an unset key, naming the env var, with nothing armed."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                _captured_logs() as lines,
                patch.object(
                    entry,
                    "load_account",
                    side_effect=RuntimeError("execution is unconfigured: set POLYMARKET_PK"),
                ),
                patch.object(entry, "PolymarketExecutionClient") as pm_client,
                patch.object(entry, "run_all") as run_all,
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("--arm refused before any order", "\n".join(lines))
        self.assertIn("POLYMARKET_PK is unusable", "\n".join(lines))
        pm_client.assert_not_called()
        run_all.assert_not_called()

    def test_arm_refuses_a_malformed_private_key(self) -> None:
        """Exit non-zero on a key the signer rejects, naming the env var and the reason."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                _captured_logs() as lines,
                patch.object(
                    entry, "load_account", side_effect=ValueError("invalid private key bytes")
                ),
                patch.object(entry, "HyperliquidExecutionClient") as hl_client,
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm", "--pair", "2"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("POLYMARKET_PK is unusable: invalid private key bytes", "\n".join(lines))
        hl_client.assert_not_called()

    def test_arm_refuses_an_unconfigured_telegram_before_any_client(self) -> None:
        """Exit non-zero on an unconfigured sink before a single client is built."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                _captured_logs() as lines,
                patch.object(entry, "_telegram_available", return_value=False),
                patch.object(entry, "PolymarketExecutionClient") as pm_client,
                patch.object(entry, "HyperliquidExecutionClient") as hl_client,
                patch.object(entry, "run_all") as run_all,
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("--arm needs a working telegram sink", "\n".join(lines))
        pm_client.assert_not_called()
        hl_client.assert_not_called()
        run_all.assert_not_called()

    def test_arm_refuses_a_broken_fixed_metadata_map(self) -> None:
        """Exit non-zero when the configured Polymarket metadata cannot be preloaded."""
        broken = _client_mock()
        broken.preload_metadata.side_effect = ExecutionError(
            "missing fixed polymarket metadata for 1 asset(s): 2"
        )
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=broken),
                patch.object(entry, "HyperliquidExecutionClient") as hl_client,
                patch.object(entry, "run_all") as run_all,
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("fixed polymarket metadata is unusable", "\n".join(lines))
        self.assertIn("missing fixed polymarket metadata", "\n".join(lines))
        hl_client.assert_not_called()
        run_all.assert_not_called()

    def test_arm_wires_both_clients_and_preloads_the_fixed_metadata(self) -> None:
        """Arm one client per traded venue, preloading every configured asset entry."""
        pm = _client_mock(("1", "2"))
        hl = _client_mock()
        recorder = _RunRecorder()
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=pm) as pm_class,
                patch.object(entry, "HyperliquidExecutionClient", return_value=hl) as hl_class,
                patch.object(entry, "run_all", recorder),
            ):
                main([str(path), "--arm"])
            recorder.shutdown()

        self.assertEqual(pm_class.call_args.args[0].address, _TEST_EOA)
        self.assertEqual(pm_class.call_args.args[1], _TEST_WALLET)
        self.assertEqual(hl_class.call_args.args[0].address, _TEST_EOA)
        assets, entries = pm.preload_metadata.call_args.args
        self.assertEqual(assets, ["1", "2"])
        self.assertEqual(
            entries,
            [
                FixedMetadata("1", Decimal("0.01"), True),
                FixedMetadata("2", Decimal("0.001"), False),
            ],
        )
        logged = "\n".join(lines)
        self.assertIn("ARMED mainnet", logged)
        self.assertIn("signature_type=3 (deposit wallet)", logged)
        self.assertIn("fixed metadata preloaded for 2 asset(s)", logged)
        self.assertIn("armed venue client(s): polymarket, hyperliquid", logged)
        self.assertNotIn(_TEST_PK, logged)
        self.assertIsInstance(recorder.of(ArbExecutionService), ArbExecutionService)

    def test_arm_warns_when_the_wallet_is_the_signing_eoa(self) -> None:
        """Say plainly which signature type an EOA wallet produces, and warn about it."""
        env = {**_ARM_ENV, "POLYMARKET_WALLET": _TEST_EOA}
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", env),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=_client_mock()),
                patch.object(entry, "HyperliquidExecutionClient", return_value=_client_mock()),
                patch.object(entry, "run_all", recorder),
            ):
                main([str(path), "--arm"])
            recorder.shutdown()

        logged = "\n".join(lines)
        self.assertIn("signature_type=0 (EOA wallet)", logged)
        self.assertIn("deposit-wallet account rejects every such order", logged)

    def test_arm_builds_a_client_only_for_a_venue_the_pair_trades(self) -> None:
        """Leave a venue unarmed when no selected pair trades it, reading no key either."""
        with TemporaryDirectory() as directory:
            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                patch.object(
                    entry, "PolymarketExecutionClient", return_value=_client_mock(("1", "2"))
                ) as pm_class,
                patch.object(entry, "HyperliquidExecutionClient") as hl_class,
                patch.object(entry, "load_hl_account") as hl_account,
                patch.object(entry, "run_all", recorder),
            ):
                main([str(self._config(directory)), "--arm", "--pair", "1"])
            recorder.shutdown()
            self.assertTrue(pm_class.called)
            hl_class.assert_not_called()
            hl_account.assert_not_called()

            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                patch.object(entry, "PolymarketExecutionClient") as pm_class,
                patch.object(entry, "load_wallet") as pm_wallet,
                patch.object(
                    entry, "HyperliquidExecutionClient", return_value=_client_mock()
                ) as hl_class,
                patch.object(entry, "run_all", recorder),
            ):
                main([str(self._config(directory, _HL_ONLY_CONFIG)), "--arm"])
            recorder.shutdown()
            self.assertTrue(hl_class.called)
            pm_class.assert_not_called()
            pm_wallet.assert_not_called()

    def test_arm_refuses_when_a_venue_balance_cannot_be_seeded(self) -> None:
        """Exit non-zero when an armed venue's USDC balance read fails."""
        pm = _client_mock(("1", "2"))
        pm.available_balance = AsyncMock(side_effect=ExecutionError("CLOB transport failure"))
        hl = _client_mock()
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=pm),
                patch.object(entry, "HyperliquidExecutionClient", return_value=hl),
                patch.object(entry, "run_all", _drive_execution_service),
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm"])
        self.assertEqual(raised.exception.code, 1)
        logged = "\n".join(lines)
        self.assertIn("--arm refused before any order", logged)
        self.assertIn("polymarket balance seed failed", logged)
        self.assertIn("CLOB transport failure", logged)
        hl.available_balance.assert_not_awaited()

    def test_arm_refuses_a_client_that_cannot_report_a_balance(self) -> None:
        """Exit non-zero when an armed client's balance read raises.

        A client that lacks ``available_balance`` altogether now fails through
        the read itself (``AttributeError``) rather than a capability probe;
        the seed's try/except turns either failure into ``BalanceSeedError``.
        """
        pm = _client_mock(("1", "2"))
        del pm.available_balance
        hl = _client_mock()
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=pm),
                patch.object(entry, "HyperliquidExecutionClient", return_value=hl),
                patch.object(entry, "run_all", _drive_execution_service),
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm"])
        self.assertEqual(raised.exception.code, 1)
        logged = "\n".join(lines)
        self.assertIn("--arm refused before any order", logged)
        self.assertIn("polymarket balance seed failed", logged)
        self.assertIn("available_balance", logged)
        hl.available_balance.assert_not_awaited()

    def test_arm_seeds_each_venue_balance_and_gates_the_ledger(self) -> None:
        """Log one seeded balance line per venue and gate the armed run on them."""
        pm = _client_mock(("1", "2"))
        pm.available_balance = AsyncMock(return_value=Decimal("20"))
        hl = _client_mock()
        hl.available_balance = AsyncMock(return_value=Decimal("4.10"))
        recorder = _RunRecorder()
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient", return_value=pm),
                patch.object(entry, "HyperliquidExecutionClient", return_value=hl),
                patch.object(entry, "run_all", recorder),
            ):
                main([str(path), "--arm"])
                report = asyncio.run(_single_report(recorder, _signal()))
            logged = "\n".join(lines)
            self.assertIn("armed polymarket: seeded USDC balance 20", logged)
            self.assertIn("armed hyperliquid: seeded USDC balance 4.10", logged)
            pm.available_balance.assert_awaited_once()
            hl.available_balance.assert_awaited_once()
            recorder.shutdown()

        self.assertEqual(report.status, "skipped")
        self.assertEqual(
            report.error,
            "hyperliquid balance 4.10 < required 16.00 for its legs:"
            " attempt skipped until the venue can cover the order",
        )

    def test_unknown_pair_is_rejected_before_anything_is_armed(self) -> None:
        """Exit non-zero for an unconfigured pair id, listing the ids that exist."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with (
                _captured_logs() as lines,
                patch.object(entry, "PolymarketExecutionClient") as pm_client,
                patch.object(entry, "run_all") as run_all,
                self.assertRaises(SystemExit) as raised,
            ):
                main([str(path), "--arm", "--pair", "99"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("pair 99 is not configured", "\n".join(lines))
        self.assertIn("1, 2, 3", "\n".join(lines))
        pm_client.assert_not_called()
        run_all.assert_not_called()

    def test_pair_filter_narrows_the_detector_to_the_selected_pair(self) -> None:
        """Fire only the selected pair: books that price an unselected pair stay silent."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                patch.object(entry, "PolymarketExecutionClient", return_value=_client_mock()),
                patch.object(entry, "HyperliquidExecutionClient", return_value=_client_mock()),
                patch.object(entry, "run_all", recorder),
            ):
                main([str(path), "--arm", "--pair", "2"])
            recorder.shutdown()

            unselected = asyncio.run(
                _detector_fires(
                    recorder,
                    [
                        _book("polymarket", "1", Decimal("0.10"), Decimal("100")),
                        _book("polymarket", "2", Decimal("0.80"), Decimal("100")),
                    ],
                )
            )
            self.assertIsNone(unselected, "the unselected pair 1 must not fire")
            fired = asyncio.run(
                _detector_fires(
                    recorder, [_book("hyperliquid", "#44650", Decimal("0.80"), Decimal("100"))]
                )
            )
        self.assertIsNotNone(fired)
        assert fired is not None
        self.assertEqual(fired.pair_id, 2)

    def test_pair_filter_narrows_the_execution_service_to_the_selected_pair(self) -> None:
        """Refuse a fired signal for a pair this run was not armed to execute."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            recorder = _RunRecorder()
            with (
                patch.dict("os.environ", _ARM_ENV, clear=True),
                patch.object(entry, "PolymarketExecutionClient", return_value=_client_mock()),
                patch.object(entry, "HyperliquidExecutionClient", return_value=_client_mock()),
                patch.object(entry, "run_all", recorder),
            ):
                main([str(path), "--arm", "--pair", "2"])
            recorder.shutdown()
            report = asyncio.run(_single_report(recorder, _signal(pair_id=1, legs=_PM_PAIR_LEGS)))

        self.assertEqual(report.status, "skipped")
        self.assertIsNotNone(report.error)
        assert report.error is not None
        self.assertIn("pair 1 fired but is not configured for execution", report.error)
        self.assertIsNone(report.requested_size)

    def test_arm_cannot_be_combined_with_a_dry_run_flag(self) -> None:
        """Keep the live gate unambiguous: --arm is live, --dry-run and --test-alert are not."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            for argv in ([str(path), "--arm", "--dry-run"], [str(path), "--arm", "--test-alert"]):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    main(argv)
                self.assertEqual(raised.exception.code, 2)


class ArbExecSelfTestTests(unittest.TestCase):
    """Exercise the no-connection ``--test-alert`` self-test end to end."""

    @classmethod
    def setUpClass(cls) -> None:
        """Make the production telegram sink importable without a real bot token."""
        _telegram_sink()

    def _config(self, directory: str) -> Path:
        """Write the complete cross-venue fixture into a directory.

        Args:
            directory: Directory the config is written to.

        Returns:
            The written config path.
        """
        path = Path(directory) / "config.toml"
        path.write_text(_config_text())
        return path

    def test_test_alert_without_dry_run_is_rejected(self) -> None:
        """Keep the self-test gated behind the explicit observation flag."""
        with TemporaryDirectory() as directory:
            path = self._config(directory)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main([str(path), "--test-alert"])
        self.assertEqual(raised.exception.code, 2)

    def test_test_alert_validates_the_config_before_anything_else(self) -> None:
        """Reject the asset-only seed before any sink, message or row exists."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "seed.toml"
            path.write_text(_seed_text())
            with (
                _captured_logs() as lines,
                self.assertRaises(SystemExit) as raised,
                patch.object(entry, "_self_test") as self_test,
            ):
                main([str(path), "--dry-run", "--test-alert"])
        self.assertEqual(raised.exception.code, 1)
        self_test.assert_not_called()
        self.assertIn("incomplete arb_exec config", "\n".join(lines))

    def test_self_test_confirms_two_messages_and_writes_two_rows(self) -> None:
        """Publish one synthetic signal, get its planned report, confirm both messages."""
        api = _FakeTelegramApi()
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            with ExitStack() as stack:
                for name in _VENUE_SERVICES:
                    stack.enter_context(patch.object(entry, name))
                stack.enter_context(patch.object(httpx.AsyncClient, "post", api.post))
                with _captured_logs() as lines:
                    _self_test(_resolve_text(_config_text()), DEFAULT_FLUSH_ROWS, out_dir)
                for name in _VENUE_SERVICES:
                    getattr(entry, name).assert_not_called()

            self.assertEqual(len(api.texts), 2)
            signal_text, report_text = api.texts
            self.assertTrue(all(p.get("parse_mode") == "HTML" for p in api.payloads))
            for text in api.texts:
                self.assertTrue(text.startswith(_TEST_BANNER))
            self.assertIn(_SIGNAL_FRAGMENT, signal_text)
            self.assertIn("ARB long pair 1 fired", signal_text)
            self.assertIn(_REPORT_FRAGMENT, report_text)
            self.assertIn("EXEC pair 1 planned: size=20.00", report_text)
            self.assertIn("total=18.0000", report_text)
            self.assertEqual(len(set(api.texts)), 2)

            logged = "\n".join(lines)
            self.assertEqual(logged.count(f"telegram sent: {_TEST_BANNER}"), 2)
            self.assertIn("--test-alert ok", logged)

            self.assertEqual(
                {path.name for path in out_dir.iterdir()}, {"arb_signal", "execution_report"}
            )
            frames: dict[str, pl.DataFrame] = {}
            for dataset in ("arb_signal", "execution_report"):
                files = sorted((out_dir / dataset).rglob("*.parquet"))
                self.assertEqual(len(files), 1, dataset)
                frames[dataset] = pl.read_parquet(files[0])
                self.assertEqual(frames[dataset].height, 1, dataset)
            report_row = frames["execution_report"].row(0, named=True)
            self.assertEqual(report_row["status"], "planned")
            self.assertEqual(report_row["pair_id"], 1)
            self.assertEqual(report_row["requested_size"], Decimal("20.000000"))
            self.assertEqual(report_row["total_notional"], Decimal("18.000000"))
            self.assertEqual(len(report_row["legs"]), 2)

    def test_self_test_fails_when_a_message_is_not_confirmed(self) -> None:
        """Exit non-zero when the sink drops a test message, writing the row anyway."""
        api = _FakeTelegramApi(status_code=500)
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            with (
                patch.object(httpx.AsyncClient, "post", api.post),
                patch.object(entry, "_TEST_ALERT_TIMEOUT_S", 0.2),
                _captured_logs() as lines,
                self.assertRaises(SystemExit) as raised,
            ):
                _self_test(_resolve_text(_config_text()), DEFAULT_FLUSH_ROWS, out_dir)
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(len(api.texts), 2)
            self.assertIn(
                "--test-alert failed: 2 of 2 test message(s) not confirmed", "\n".join(lines)
            )
            self.assertTrue(sorted((out_dir / "execution_report").rglob("*.parquet")))

    def test_self_test_without_telegram_credentials_exits_one(self) -> None:
        """Exit non-zero with a clear message and write nothing when telegram is unconfigured."""
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            with (
                patch.object(entry, "_telegram", return_value=None),
                _captured_logs() as lines,
                self.assertRaises(SystemExit) as raised,
            ):
                _self_test(_resolve_text(_config_text()), DEFAULT_FLUSH_ROWS, out_dir)
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("--test-alert needs a working telegram sink", "\n".join(lines))
            self.assertEqual(list(out_dir.iterdir()), [])


_CAPTURED_COMPRESSED_L2: Final = (
    '{"channel":"l2","data":{"c":"Vc0xDsIwDAXQu3xWq7KTOE5ylcoTKwMCtip3xyBK1cn6erb/'
    'hisGLiVVNQbhhSHWVZW7tV6EcMNY1w33WOOFreUEwjOStMiYTn+VWrX9NH+R9kOxsoMsjHlA1xO4Ex6fykRCHM85ZiZ1n28="}}'
)
"""One compressed ``l2`` delta captured from production for ``#426570`` (DRAW YES)."""


def _compressed_l2(body: str) -> str:
    """Wrap one JSON body as the venue's base64 + raw-DEFLATE ``data.c`` message.

    Args:
        body: The JSON text the venue compresses.

    Returns:
        A complete ``l2`` channel message whose ``data.c`` carries ``body``.
    """
    deflater = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = deflater.compress(body.encode()) + deflater.flush()
    return f'{{"channel":"l2","data":{{"c":"{base64.b64encode(raw).decode()}"}}}}'


class L2FeedTests(unittest.TestCase):
    """Compressed HIP-4 l2 bodies are inflated and routed like their plain variants."""

    def _feed(self) -> tuple[L2Feed, EventBus]:
        """Build a feed for the captured coin with no connection attached.

        Returns:
            The feed and the bus it publishes stamped events to.
        """
        bus = EventBus()
        return L2Feed(["#426570"], bus), bus

    def test_captured_compressed_delta_is_applied(self) -> None:
        """Inflate the production blob into the delta it carries, not a drop."""
        feed, bus = self._feed()
        updates: asyncio.Queue[StampedL2Update] = bus.subscribe({StampedL2Update})
        feed._handle(_CAPTURED_COMPRESSED_L2, 1_795_550_978_900)
        self.assertEqual(updates.qsize(), 1)
        update = updates.get_nowait()
        self.assertEqual(update.coin, "#426570")
        self.assertEqual(update.time, 1_795_550_978_941)
        self.assertEqual(
            update.upserts,
            (
                [DeltaLevel(p=Decimal("0.07832"), s=Decimal("180.0"))],
                [
                    DeltaLevel(p=Decimal("0.16658"), s=Decimal("30.0")),
                    DeltaLevel(p=Decimal("0.174"), s=Decimal("31.0")),
                    DeltaLevel(p=Decimal("0.195"), s=Decimal("31.0")),
                ],
            ),
        )
        self.assertEqual(update.removals, ([2, 1, 0], [0, 1, 3, 5]))
        self.assertEqual(update.received_ts_ms, 1_795_550_978_900)
        self.assertEqual(feed.last_book_ts_ms, 1_795_550_978_941)
        self.assertEqual(feed._malformed_messages, 0)
        self.assertEqual(feed._undecodable_messages, 0)
        self.assertEqual(feed._compressed_messages, 1)

    def test_compressed_snapshot_is_routed_as_a_snapshot(self) -> None:
        """A compressed ``{"s": {...}}`` body primes the book instead of being dropped."""
        feed, bus = self._feed()
        snapshots: asyncio.Queue[StampedL2Snapshot] = bus.subscribe({StampedL2Snapshot})
        body = (
            '{"s":{"coin":"#426570","time":1795550980000,"levels":['
            '[{"px":"0.44","sz":"12.0","n":1}],[{"px":"0.45","sz":"7.0","n":1}]]}}'
        )
        feed._handle(_compressed_l2(body), 1_795_550_980_050)
        self.assertEqual(snapshots.qsize(), 1)
        snapshot = snapshots.get_nowait()
        self.assertEqual(snapshot.coin, "#426570")
        self.assertEqual(snapshot.time, 1_795_550_980_000)
        self.assertEqual(
            [(level.px, level.sz) for level in snapshot.bids],
            [(Decimal("0.44"), Decimal("12.0"))],
        )
        self.assertEqual(
            [(level.px, level.sz) for level in snapshot.asks],
            [(Decimal("0.45"), Decimal("7.0"))],
        )

    def test_truncated_compressed_body_is_undecodable_and_publishes_nothing(self) -> None:
        """Fail closed on a truncated blob instead of publishing a half-decoded book."""
        feed, bus = self._feed()
        updates: asyncio.Queue[StampedL2Update] = bus.subscribe({StampedL2Update})
        snapshots: asyncio.Queue[StampedL2Snapshot] = bus.subscribe({StampedL2Snapshot})
        truncated = json.loads(_CAPTURED_COMPRESSED_L2)["data"]["c"][:60]
        with _feed_logs() as lines:
            feed._handle(f'{{"channel":"l2","data":{{"c":"{truncated}"}}}}', 1_795_550_978_900)
        self.assertEqual(updates.qsize(), 0)
        self.assertEqual(snapshots.qsize(), 0)
        self.assertEqual(feed._undecodable_messages, 1)
        self.assertIn("dropped 1 l2 message(s)", "\n".join(lines))

    def test_garbage_compressed_body_counts_one_undecodable_and_reports_health(self) -> None:
        """One garbage ``data.c`` increments ``undecodable`` once and publishes nothing."""
        feed, bus = self._feed()
        updates: asyncio.Queue[StampedL2Update] = bus.subscribe({StampedL2Update})
        snapshots: asyncio.Queue[StampedL2Snapshot] = bus.subscribe({StampedL2Snapshot})
        with _feed_logs() as lines:
            feed._handle('{"channel":"l2","data":{"c":"bm90LWRlZmxhdGU="}}', 1_795_550_979_000)
        self.assertEqual(feed._undecodable_messages, 1)
        self.assertEqual(feed._malformed_messages, 0)
        self.assertEqual(feed._compressed_messages, 0)
        self.assertEqual(feed._reconnects, 0)
        self.assertEqual(updates.qsize(), 0)
        self.assertEqual(snapshots.qsize(), 0)
        joined = "\n".join(lines)
        self.assertIn("dropped 1 l2 message(s)", joined)
        self.assertIn(
            "feed_health venue=hyperliquid coins=1 compressed=0 undecodable=1 malformed=0"
            " reconnects=0",
            joined,
        )


class OutcomeBookTests(unittest.TestCase):
    """A removal index outside the maintained side fails the book closed."""

    def _service(self) -> tuple[OutcomeBookService, asyncio.Queue[Book]]:
        """Build a book service for the test coin and the queue its books reach.

        Returns:
            The service and the queue subscribed to its published ``Book`` events.
        """
        bus = EventBus()
        return OutcomeBookService(["#426570"], bus), bus.subscribe({Book})

    def _snapshot(self, time_ms: int, seq_id: int) -> StampedL2Snapshot:
        """Build a stamped l2 snapshot with two levels per side.

        Args:
            time_ms: Venue timestamp of the snapshot.
            seq_id: Per-connection sequence number.

        Returns:
            A snapshot for the test coin carrying two bids and two asks.
        """
        return StampedL2Snapshot(
            coin="#426570",
            time=time_ms,
            bids=[
                WsLevel(px=Decimal("0.40"), sz=Decimal("10")),
                WsLevel(px=Decimal("0.39"), sz=Decimal("20")),
            ],
            asks=[
                WsLevel(px=Decimal("0.60"), sz=Decimal("10")),
                WsLevel(px=Decimal("0.61"), sz=Decimal("20")),
            ],
            conn_id="conn-a",
            seq_id=seq_id,
            received_ts_ms=time_ms,
        )

    def test_out_of_range_removal_clears_and_waits_for_a_snapshot(self) -> None:
        """A removal index equal to the side length empties the book and unprimes the coin."""
        service, books = self._service()
        service.handle_event(self._snapshot(1_795_550_978_000, 1))
        self.assertEqual(books.qsize(), 1)
        self.assertEqual(len(books.get_nowait().asks), 2)
        with _feed_logs() as lines:
            service.handle_event(
                StampedL2Update(
                    coin="#426570",
                    time=1_795_550_979_000,
                    upserts=([], []),
                    removals=([], [2]),
                    conn_id="conn-a",
                    seq_id=2,
                    received_ts_ms=1_795_550_979_100,
                )
            )
        self.assertEqual(books.qsize(), 0)
        self.assertIn("#426570", service.stale_assets)
        self.assertEqual(service._bids["#426570"], {})
        self.assertEqual(service._asks["#426570"], {})
        self.assertIn("out-of-range removal index 2", "\n".join(lines))
        service.handle_event(
            StampedL2Update(
                coin="#426570",
                time=1_795_550_979_500,
                upserts=([DeltaLevel(p=Decimal("0.41"), s=Decimal("5"))], []),
                removals=([], []),
                conn_id="conn-a",
                seq_id=3,
                received_ts_ms=1_795_550_979_600,
            )
        )
        self.assertEqual(books.qsize(), 0)
        service.handle_event(self._snapshot(1_795_550_980_000, 4))
        self.assertEqual(books.qsize(), 1)
        self.assertNotIn("#426570", service.stale_assets)


@contextmanager
def _feed_logs() -> Iterator[list[str]]:
    """Collect loguru output from the feed's drop paths.

    Yields:
        The list every emitted log line is appended to.
    """
    lines: list[str] = []
    handler_id = logger.add(lines.append, format="{message}")
    try:
        yield lines
    finally:
        logger.remove(handler_id)


if __name__ == "__main__":
    unittest.main()
