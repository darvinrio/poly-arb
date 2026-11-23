"""Prototype for spec 022: measure the flat column buffer and check every model.

Reads real ``Book`` parquet parts, measures the legacy ``list[dict]`` row size
via the existing row builder, then stores the same events in the production
column buffers (``src/sinks/parquet/columns.py``), assembles Arrow only at the
end, and compares schema, values and bytes per row. Also verifies the
scaled-int64 decimal codec round-trips exactly on at least 10,000 values and
that every parquet model's assembled frame carries exactly ``polars_schema``.

This is measurement code, not production wiring.
"""

import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path

import msgspec
import polars as pl
from loguru import logger

from src.common.models import Book, BookLevel
from src.sinks.parquet.columns import DECIMAL_QUANTUM, compile_column_plan
from src.sinks.parquet.schema import polars_schema, row_builder
from src.strategies.arb.models import ArbSignal, SignalLeg
from src.strategies.arb_exec.models import ExecutionLegReport, ExecutionReport, ExposureReport
from src.venues.hyperliquid.models import (
    DeltaLevel,
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
    WsLevel,
)
from src.venues.polymarket.models import (
    Level,
    PriceChange,
    StampedBookEvent,
    StampedPriceChangeEvent,
)

DATA_DIR: Path = Path("data/book")
"""Real book parts used as the measurement sample."""

MAX_SAMPLES: int = 286
"""Cap on sampled parts; one row is taken from each selected part."""

MIN_DECIMAL_CHECKS: int = 10_000
"""Minimum decimal values the codec check must cover."""

_EDGE_DECIMALS: tuple[Decimal, ...] = (
    Decimal("0"),
    Decimal("0.000001"),
    Decimal("-0.000001"),
    Decimal("1"),
    Decimal("-1"),
    Decimal("999999999999.999999"),
    Decimal("-999999999999.999999"),
)
"""Decimal values spanning zero, negatives and the Decimal(18, 6) bounds."""


def _fmt_bytes(value: float) -> str:
    """Render a byte count for the report.

    Args:
        value: Byte count, possibly fractional when averaged per row.

    Returns:
        Human-readable size with binary units.
    """
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024 or unit == "GB":
            return f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def _deep_size(value: object) -> int:
    """Recursively size a legacy row dict, counting shared references per use.

    Args:
        value: Dict, list, tuple or scalar from a built row.

    Returns:
        Sum of ``sys.getsizeof`` across the value and its containers.
    """
    if isinstance(value, dict):
        return sys.getsizeof(value) + sum(
            _deep_size(key) + _deep_size(item) for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(_deep_size(item) for item in value)
    return sys.getsizeof(value)


def _load_sample(root: Path, limit: int) -> tuple[list[Book], pl.DataFrame]:
    """Read one row from real parquet parts and rebuild msgspec events.

    Args:
        root: Book data root.
        limit: Maximum number of parts to sample.

    Returns:
        Sampled events and the source frame in the same row order.

    Raises:
        FileNotFoundError: If no parts exist under ``root``.
    """
    files = sorted(root.glob("**/part-*.parquet"))
    if not files:
        raise FileNotFoundError(f"no book parquet parts under {root}")
    step = max(1, len(files) // limit)
    selected = files[::step][:limit]
    frames: list[pl.DataFrame] = []
    books: list[Book] = []
    for path in selected:
        frame = pl.read_parquet(path).head(1)
        frames.append(frame)
        books.extend(msgspec.convert(row, Book) for row in frame.to_dicts())
    return books, pl.concat(frames, how="vertical")


def _frame_levels(frame: pl.DataFrame, side: str, field: str) -> list[Decimal]:
    """Extract one level field from a frame's list column.

    Args:
        frame: Assembled frame with ``bids``/``asks`` list-of-struct columns.
        side: Column name, ``bids`` or ``asks``.
        field: Struct field inside the level, ``price`` or ``size``.

    Returns:
        Every non-null level value in row order.
    """
    return frame[side].explode(empty_as_null=True).struct.field(field).drop_nulls().to_list()


def _check_decimals(books: list[Book]) -> tuple[int, int]:
    """Round-trip every sampled decimal through the column decimal codec.

    Args:
        books: Sampled books whose levels are checked.

    Returns:
        Number of checked values and number of exact-match failures.

    Raises:
        RuntimeError: If the sample holds fewer than ``MIN_DECIMAL_CHECKS`` values.
    """
    plan = compile_column_plan(Book)
    buffer = plan.new_buffer()
    for book in books:
        buffer.append(book)
    frame = buffer.frame()
    expected_price = [
        level.price.quantize(DECIMAL_QUANTUM) for book in books for level in book.bids
    ] + [level.price.quantize(DECIMAL_QUANTUM) for book in books for level in book.asks]
    expected_size = [
        level.size.quantize(DECIMAL_QUANTUM) for book in books for level in book.bids
    ] + [level.size.quantize(DECIMAL_QUANTUM) for book in books for level in book.asks]
    got_price = _frame_levels(frame, "bids", "price") + _frame_levels(frame, "asks", "price")
    got_size = _frame_levels(frame, "bids", "size") + _frame_levels(frame, "asks", "size")
    if len(got_price) < MIN_DECIMAL_CHECKS:
        raise RuntimeError(f"need {MIN_DECIMAL_CHECKS} decimals, sample holds {len(got_price)}")
    mismatches = sum(
        1
        for got, want in zip(got_price + got_size, expected_price + expected_size, strict=True)
        if got != want
    )
    return len(got_price) + len(got_size), mismatches


def _check_codec_edges() -> int:
    """Round-trip zero, negatives and Decimal(18, 6) bounds through the codec.

    Returns:
        Number of edge values checked.

    Raises:
        RuntimeError: If any edge value fails to round-trip exactly.
    """
    plan = compile_column_plan(Book)
    buffer = plan.new_buffer()
    for value in _EDGE_DECIMALS:
        buffer.append(
            Book(
                venue="polymarket",
                asset_id="edge",
                bids=[BookLevel(price=value, size=value)],
                asks=[],
                timestamp_ms=0,
                conn_id="edge",
                seq_id=0,
                received_ts_ms=0,
            )
        )
    got = _frame_levels(buffer.frame(), "bids", "price")
    expected = [value.quantize(DECIMAL_QUANTUM) for value in _EDGE_DECIMALS]
    if got != expected:
        raise RuntimeError(f"decimal edge cases failed: {got} != {expected}")
    return len(expected)


def _sample_events() -> list[msgspec.Struct]:
    """Build one representative event for each parquet model.

    Returns:
        Nine events covering every field shape the sink records, including
        null optionals and the ``(bids, asks)`` tuple convention.
    """
    value = Decimal("0.5")
    return [
        Book(
            venue="polymarket",
            asset_id="asset",
            bids=[BookLevel(price=value, size=value)],
            asks=[BookLevel(price=value, size=value)],
            timestamp_ms=1,
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        StampedBookEvent(
            asset_id="asset",
            timestamp="1",
            bids=[Level(price=value, size=value)],
            asks=[],
            market=None,
            hash=None,
            best_bid=None,
            best_ask=None,
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        StampedPriceChangeEvent(
            market="market",
            timestamp="1",
            price_changes=[
                PriceChange(
                    asset_id="asset",
                    price=value,
                    side="BUY",
                    size=value,
                    hash=None,
                    best_bid=None,
                    best_ask=None,
                )
            ],
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        StampedL2Snapshot(
            coin="coin",
            time=1,
            bids=[WsLevel(px=value, sz=value, n=None)],
            asks=[],
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        StampedL2Update(
            coin="coin",
            time=1,
            upserts=([DeltaLevel(p=value, s=value)], []),
            removals=([0], []),
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        StampedL2BookSnapshot(
            coin="coin",
            time=1,
            bids=[],
            asks=[WsLevel(px=value, sz=value, n=3)],
            conn_id="conn",
            seq_id=2,
            received_ts_ms=3,
        ),
        ArbSignal(
            pair_id=1,
            condition="long",
            target=value,
            cost=value,
            edge=value,
            size=value,
            legs=[
                SignalLeg(
                    venue="polymarket",
                    asset_id="asset",
                    weight=value,
                    price=value,
                    size=value,
                    timestamp_ms=1,
                    received_ts_ms=2,
                )
            ],
            detected_ts_ms=3,
        ),
        ExecutionReport(
            pair_id=1,
            status="planned",
            detected_ts_ms=1,
            started_ts_ms=2,
            completed_ts_ms=3,
            requested_size=value,
            cheapest_leg_notional=None,
            total_notional=value,
            legs=[
                ExecutionLegReport(
                    venue="polymarket",
                    asset_id="asset",
                    requested_size=None,
                    price=value,
                    requested_notional=None,
                    status="planned",
                )
            ],
            error=None,
        ),
        ExposureReport(
            pair_id=1,
            trigger_detected_ts_ms=1,
            action="detected",
            status="flat",
            exposure_before=value,
            exposure_after=value,
            started_ts_ms=2,
            completed_ts_ms=3,
            legs=[],
            error=None,
        ),
    ]


def _check_model_parity() -> int:
    """Assemble every parquet model and compare schema and values to the legacy path.

    Returns:
        Number of models checked.

    Raises:
        RuntimeError: If an assembled schema or row diverges from the legacy
            ``polars_schema``/``row_builder`` path.
    """
    checked = 0
    for event in _sample_events():
        model = type(event)
        buffer = compile_column_plan(model).new_buffer()
        buffer.append(event)
        assembled = buffer.frame()
        expected_schema = polars_schema(model)
        if dict(assembled.schema) != expected_schema:
            raise RuntimeError(f"{model.__name__} schema mismatch: {assembled.schema}")
        legacy = pl.DataFrame([row_builder(model)(event)], schema=expected_schema)
        if not legacy.equals(assembled):
            raise RuntimeError(f"{model.__name__} row mismatch: {legacy} != {assembled}")
        checked += 1
    return checked


def _throughput(books: list[Book]) -> tuple[float, float]:
    """Time legacy dict row building against compact column appends.

    Args:
        books: Sampled events to append.

    Returns:
        Legacy rows per second and compact rows per second.
    """
    builder = row_builder(Book)
    start = time.perf_counter()
    rows = [builder(book) for book in books]
    legacy_s = time.perf_counter() - start
    start = time.perf_counter()
    plan = compile_column_plan(Book)
    buffer = plan.new_buffer()
    for book in books:
        buffer.append(book)
    compact_s = time.perf_counter() - start
    rows.clear()
    return len(books) / legacy_s, len(books) / compact_s


def main() -> None:
    """Run the sample, comparison and report.

    Raises:
        RuntimeError: If the assembled frame diverges from the source frame or
            any model fails schema/value parity.
    """
    books, source = _load_sample(DATA_DIR, MAX_SAMPLES)
    levels = sum(len(book.bids) + len(book.asks) for book in books)
    logger.info(
        "sample: {} rows from {} parts, {} levels, {:.1f} levels/row",
        len(books),
        len(list(DATA_DIR.glob("**/part-*.parquet"))),
        levels,
        levels / len(books),
    )

    builder = row_builder(Book)
    legacy_sizes = [_deep_size(builder(book)) for book in books]
    legacy_mean = statistics.fmean(legacy_sizes)

    plan = compile_column_plan(Book)
    buffer = plan.new_buffer()
    for book in books:
        buffer.append(book)
    compact_total = buffer.nbytes()
    compact_mean = compact_total / len(books)

    table = buffer.table()
    assembled = buffer.frame()
    arrow_bytes = table.nbytes

    logger.info(
        "legacy dict row: mean {}, median {}, max {}",
        _fmt_bytes(legacy_mean),
        _fmt_bytes(statistics.median(legacy_sizes)),
        _fmt_bytes(max(legacy_sizes)),
    )
    logger.info(
        "compact buffer: total {}, mean {}, ratio {:.1f}x",
        _fmt_bytes(compact_total),
        _fmt_bytes(compact_mean),
        legacy_mean / compact_mean,
    )
    logger.info(
        "flush Arrow transient: total {}, mean {:.2f} KB/row (decimal128 is 16 B/value)",
        _fmt_bytes(arrow_bytes),
        arrow_bytes / len(books) / 1024,
    )

    schema_ok = source.schema == assembled.schema
    logger.info("polars schema match: {}", schema_ok)
    if not schema_ok:
        logger.error("source schema: {}", source.schema)
        logger.error("assembled schema: {}", assembled.schema)
        raise RuntimeError("assembled Polars schema does not match Book parquet schema")
    if source.height != assembled.height:
        raise RuntimeError(f"row count mismatch: {source.height} != {assembled.height}")
    values_ok = source.equals(assembled)
    logger.info("polars value match on {} rows: {}", source.height, values_ok)
    if not values_ok:
        for column in source.columns:
            logger.error(
                "column {} mismatches: {}",
                column,
                (source[column] != assembled[column]).sum(),
            )
        raise RuntimeError("assembled Polars values do not match the source frame")

    checked, failures = _check_decimals(books)
    edges = _check_codec_edges()
    logger.info(
        "decimal codec: {} sampled values exact ({} mismatches), {} edge values exact",
        checked,
        failures,
        edges,
    )
    if failures:
        raise RuntimeError(f"{failures} decimal round-trip mismatches")

    models = _check_model_parity()
    logger.info("model parity: {} models match polars_schema and the legacy row", models)

    legacy_rps, compact_rps = _throughput(books)
    logger.info(
        "append throughput: legacy {:.0f} rows/s, compact {:.0f} rows/s ({:.2f}x legacy time)",
        legacy_rps,
        compact_rps,
        legacy_rps / compact_rps,
    )

    target_ok = compact_mean <= 2 * 1024
    logger.info(
        "TASK 1 CRITERION: mean compact row {} ({}2 KB), ratio {:.1f}x",
        _fmt_bytes(compact_mean),
        "≤" if target_ok else ">",
        legacy_mean / compact_mean,
    )
    if not target_ok:
        raise RuntimeError(f"compact mean {_fmt_bytes(compact_mean)} exceeds 2 KB")


if __name__ == "__main__":
    main()
