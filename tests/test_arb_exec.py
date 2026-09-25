"""Tests for the arb-execution config validator and the observation composition."""

import asyncio
import unittest
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final

import polars as pl

from script.arb_exec.__main__ import PARQUET_MODELS, _wire, format_report, format_signal
from script.arb_exec.config import ConfigError, ResolvedArbExec, load_config, resolve
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Service
from src.sinks.parquet.service import DEFAULT_FLUSH_ROWS, ParquetSink
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb_exec.models import ExecutionLegReport, ExecutionReport
from src.strategies.arb_exec.service import ArbExecutionService
from src.venues.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

_EVENT_DRAIN_S: Final = 1.0
"""Bounded wait for a bus-delivered event so a broken wiring fails instead of hanging."""

_SIGNAL_TS_MS: Final = 1_757_000_000_000
"""Fixed detection stamp shared by the signal and report fixtures."""

_EXPECTED_MODELS: Final = {
    StampedBookEvent,
    StampedPriceChangeEvent,
    StampedL2Snapshot,
    StampedL2Update,
    StampedL2BookSnapshot,
    Book,
    ArbSignal,
    ExecutionReport,
}
"""The eight event models an observation run records."""


def _config_text(
    *,
    target: str = "2",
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
) -> str:
    """Build a complete cross-venue TOML fixture.

    Args:
        target: Execution notional target.
        markets: PM metadata table text.
        extra: Additional TOML text appended to the fixture.

    Returns:
        Complete TOML fixture.
    """
    return f"""
[execution]
leg_notional_target = "{target}"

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
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
]

[[pairs]]
id = 2
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "hyperliquid", asset = "44650", weight = "1" }},
]

[[pairs]]
id = 3
condition = "long"
target = "2.0"
min_size = "1"
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
    {{ venue = "hyperliquid", asset = "#44651", weight = "1" }},
]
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


def _signal() -> ArbSignal:
    """Build one two-leg fired signal mirroring the first config fixture pair.

    Returns:
        A signal priced at 0.10 and 0.80 on a fixed detection stamp.
    """
    return ArbSignal(
        pair_id=1,
        condition="long",
        target=Decimal("1.0"),
        cost=Decimal("0.90"),
        edge=Decimal("0.01"),
        size=Decimal("100"),
        legs=[
            SignalLeg(
                venue="polymarket",
                asset_id="1",
                weight=Decimal("1"),
                price=Decimal("0.10"),
                size=Decimal("100"),
                timestamp_ms=_SIGNAL_TS_MS,
                received_ts_ms=_SIGNAL_TS_MS,
            ),
            SignalLeg(
                venue="hyperliquid",
                asset_id="#44650",
                weight=Decimal("1"),
                price=Decimal("0.80"),
                size=Decimal("100"),
                timestamp_ms=_SIGNAL_TS_MS,
                received_ts_ms=_SIGNAL_TS_MS,
            ),
        ],
        detected_ts_ms=_SIGNAL_TS_MS,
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


class ArbExecConfigTests(unittest.TestCase):
    """Exercise strict decoding, cross-field validation and pair-shape support."""

    def test_seed_is_readable_but_incomplete(self) -> None:
        """Keep the operator asset-only seed explicit about missing execution data."""
        config = load_config(Path("script/arb/arm_v_lat.toml"))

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
        self.assertEqual(resolved.polymarket_assets, ("1", "2"))
        self.assertEqual(resolved.hyperliquid_coins, ("#44650", "#44651"))
        self.assertEqual(len(resolved.polymarket_metadata), 2)
        self.assertEqual([pair.id for pair in resolved.pairs], [1, 2, 3])
        self.assertEqual(len(resolved.pairs[0].legs), 2)
        self.assertEqual(resolved.pairs[1].legs[1].venue, "hyperliquid")
        self.assertEqual(len(resolved.pairs[2].legs), 3)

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

    async def _one_report(self) -> ExecutionReport:
        """Publish one signal through a fresh service and return the report it emits.

        Returns:
            The report published for the synthetic signal.
        """
        bus = EventBus()
        service = ArbExecutionService(bus)
        reports: asyncio.Queue[ExecutionReport] = bus.subscribe({ExecutionReport})
        task = asyncio.create_task(service.run(), name="ArbExecutionService")
        try:
            bus.publish(_signal())
            return await asyncio.wait_for(reports.get(), _EVENT_DRAIN_S)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()

    async def test_fired_signal_produces_one_planned_report(self) -> None:
        """Report every fired signal as a planned report with no derived size."""
        report = await self._one_report()

        self.assertEqual(report.pair_id, 1)
        self.assertEqual(report.status, "planned")
        self.assertEqual(report.detected_ts_ms, _SIGNAL_TS_MS)
        self.assertEqual(report.completed_ts_ms, report.started_ts_ms)
        self.assertIsNone(report.requested_size)
        self.assertIsNone(report.cheapest_leg_notional)
        self.assertIsNone(report.total_notional)
        self.assertEqual([leg.price for leg in report.legs], [Decimal("0.10"), Decimal("0.80")])
        self.assertEqual([leg.status for leg in report.legs], ["planned", "planned"])
        self.assertEqual([leg.venue for leg in report.legs], ["polymarket", "hyperliquid"])

    async def test_planned_report_lands_in_the_execution_report_dataset(self) -> None:
        """Prove the generic sink writes the nested report schema to its own dataset."""
        with TemporaryDirectory() as directory:
            out_dir = Path(directory)
            bus = EventBus()
            sink = ParquetSink(bus, PARQUET_MODELS, out_dir=out_dir)
            service = ArbExecutionService(bus)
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
            self.assertEqual(row["pair_id"], 1)
            self.assertEqual(row["status"], "planned")
            self.assertIsNone(row["requested_size"])
            self.assertEqual(len(row["legs"]), 2)
            self.assertEqual(row["legs"][0]["asset_id"], "1")

    def test_formatters_render_signal_and_report_detail(self) -> None:
        """Render both Telegram messages, including leg status and normalized oid text."""
        signal_text = format_signal(_signal())
        report_text = format_report(_report())

        self.assertIn("ARB long pair 1 fired", signal_text)
        self.assertIn("hyperliquid #44650: ask=0.80", signal_text)
        self.assertIn("EXEC pair 1 partial: size=20", report_text)
        self.assertIn("cheapest=2.00", report_text)
        self.assertIn("total=18.00", report_text)
        self.assertIn("error=pair attempt incomplete", report_text)
        self.assertIn("oid=0xabab", report_text)
        self.assertIn("HTTP 429", report_text)

    async def test_planned_report_formatter_marks_unknown_quantities(self) -> None:
        """Keep an observation-mode report readable with no size and no order ids."""
        text = format_report(await self._one_report())

        self.assertIn("EXEC pair 1 planned: size=-", text)
        self.assertIn("planned price=0.10", text)
        self.assertIn("oid=-", text)
        self.assertNotIn("error=", text)


if __name__ == "__main__":
    unittest.main()
