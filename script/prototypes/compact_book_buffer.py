"""Prototype for spec 022 task 1: measure a flat column buffer for ``Book`` rows.

Reads real ``Book`` parquet parts, measures the legacy ``list[dict]`` row size
via the existing row builder, then stores the same events in per-leaf typed
arrays, assembles Arrow only at the end, and compares schema, values and bytes
per row. Also verifies the scaled-int64 decimal codec round-trips exactly on at
least 10,000 values, including negative and int64-boundary cases.

This is measurement code, not production wiring: it is a standalone
implementation of the representation that ``src/sinks/parquet/columns.py`` will
generalise in task 2.
"""

import statistics
import sys
import time
from array import array
from decimal import Decimal
from pathlib import Path
from typing import cast

import msgspec
import numpy as np
import polars as pl
import pyarrow as pa
from loguru import logger

from src.common.models import Book, BookLevel
from src.sinks.parquet.schema import row_builder

DATA_DIR: Path = Path("data/book")
"""Real book parts used as the measurement sample."""

DECIMAL_SCALE: int = 1_000_000
"""int64 storage scale for the ``Decimal(18, 6)`` sink dtype."""

DECIMAL_DTYPE: pa.Decimal128Type = pa.decimal128(18, 6)
"""Arrow dtype matching the parquet contract."""

DECIMAL_QUANTUM: Decimal = Decimal("0.000001")
"""Quantum matching the sink's 6dp scale."""

MAX_SAMPLES: int = 286
"""Cap on sampled parts; one row is taken from each selected part."""

MIN_DECIMAL_CHECKS: int = 10_000
"""Minimum decimal values the codec check must cover."""

INT64_MAX: int = 2**63 - 1
"""Largest scaled decimal representable in the int64 staging array."""

INT64_MIN: int = -(2**63)
"""Smallest scaled decimal representable in the int64 staging array."""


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


def _scale(value: Decimal) -> int:
    """Quantize a decimal to 6dp and scale it to an integer.

    Args:
        value: Decimal field value from a book level.

    Returns:
        The value quantized to 6dp and multiplied by ``DECIMAL_SCALE``.

    Raises:
        OverflowError: If the scaled value does not fit in int64.
    """
    scaled = int(value.quantize(DECIMAL_QUANTUM).scaleb(6))
    if not INT64_MIN <= scaled <= INT64_MAX:
        raise OverflowError(f"scaled decimal outside int64: {value}")
    return scaled


def _decimal_array(values: array[int]) -> pa.Array:
    """Wrap scaled int64 values as a little-endian Arrow decimal128 array.

    Each int64 is sign-extended to 128 bits in a numpy staging buffer: the low
    word is the value and the high word is 0 or -1. Arrow then views the raw
    bytes as ``Decimal(18, 6)`` with no float round trip.

    Args:
        values: Scaled decimal values buffered as int64.

    Returns:
        Arrow decimal128(array) with dtype ``DECIMAL_DTYPE``.
    """
    if sys.byteorder != "little":
        raise RuntimeError("prototype assumes a little-endian host")
    source = np.asarray(values, dtype="<i8")
    words = np.empty((source.shape[0], 2), dtype="<i8")
    words[:, 0] = source
    words[:, 1] = source >> 63
    buffer = pa.py_buffer(words.view(np.uint8).reshape(-1))
    return pa.Array.from_buffers(
        DECIMAL_DTYPE,
        len(values),
        [None, buffer],
        null_count=0,
    )


class _LevelListBuffer:
    """Flat arrays for one ``list[BookLevel]`` column (bids or asks)."""

    def __init__(self) -> None:
        """Create empty price, size and cumulative-offset arrays."""
        self.price: array[int] = array("q")
        """Scaled price per level, across all rows."""
        self.size: array[int] = array("q")
        """Scaled size per level, across all rows."""
        self.offsets: array[int] = array("i", [0])
        """Cumulative level count after each row; starts at zero."""

    def append(self, levels: list[BookLevel]) -> None:
        """Append one row's levels.

        Args:
            levels: Book levels for one side of one book.
        """
        for level in levels:
            self.price.append(_scale(level.price))
            self.size.append(_scale(level.size))
        self.offsets.append(len(self.price))

    def arrow(self) -> pa.ListArray:
        """Assemble the buffered levels as a List(Struct{price, size}) array.

        Returns:
            Arrow list array backed by the buffered arrays.
        """
        child = pa.StructArray.from_arrays(
            [_decimal_array(self.price), _decimal_array(self.size)],
            names=["price", "size"],
        )
        offsets = pa.array(self.offsets, type=pa.int32())
        return cast("pa.ListArray", pa.ListArray.from_arrays(offsets, child))

    def nbytes(self) -> int:
        """Return the resident bytes of this column buffer.

        Returns:
            Sum of the array object sizes, including their amortised capacity.
        """
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.price)
            + sys.getsizeof(self.size)
            + sys.getsizeof(self.offsets)
        )


class _BookBuffers:
    """Flat typed column buffers for all ``Book`` fields in model order."""

    def __init__(self) -> None:
        """Create empty buffers matching ``Book``'s field shapes."""
        self.venue: list[str] = []
        """Venue string references, one per row."""
        self.asset_id: list[str] = []
        """Asset identifier string references, one per row."""
        self.bids = _LevelListBuffer()
        """Bid levels across rows."""
        self.asks = _LevelListBuffer()
        """Ask levels across rows."""
        self.timestamp_ms: array[int] = array("q")
        """Exchange timestamp per row."""
        self.conn_id: list[str] = []
        """Connection identifier string references, one per row."""
        self.seq_id: array[int] = array("q")
        """Venue sequence number per row."""
        self.received_ts_ms: array[int] = array("q")
        """Transport arrival timestamp per row."""

    def append(self, book: Book) -> None:
        """Append one event to every field buffer.

        Args:
            book: Book event being buffered.
        """
        self.venue.append(book.venue)
        self.asset_id.append(book.asset_id)
        self.bids.append(book.bids)
        self.asks.append(book.asks)
        self.timestamp_ms.append(book.timestamp_ms)
        self.conn_id.append(book.conn_id)
        self.seq_id.append(book.seq_id)
        self.received_ts_ms.append(book.received_ts_ms)

    def table(self) -> pa.Table:
        """Assemble the buffered columns as an Arrow table in model field order.

        Returns:
            Arrow table whose schema matches ``polars_schema(Book)``.
        """
        return pa.table(
            {
                "venue": pa.array(self.venue, type=pa.string()),
                "asset_id": pa.array(self.asset_id, type=pa.string()),
                "bids": self.bids.arrow(),
                "asks": self.asks.arrow(),
                "timestamp_ms": pa.array(self.timestamp_ms, type=pa.int64()),
                "conn_id": pa.array(self.conn_id, type=pa.string()),
                "seq_id": pa.array(self.seq_id, type=pa.int64()),
                "received_ts_ms": pa.array(self.received_ts_ms, type=pa.int64()),
            }
        )

    def nbytes(self) -> int:
        """Return the resident bytes retained while this buffer is open.

        String objects referenced by the buffers are counted at full size so
        the comparison is against a legacy row that owns its own copies.

        Returns:
            Sum of buffer storage and referenced string payloads.
        """
        strings = [*self.venue, *self.asset_id, *self.conn_id]
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.venue)
            + sys.getsizeof(self.asset_id)
            + sys.getsizeof(self.conn_id)
            + sum(sys.getsizeof(value) for value in strings)
            + self.bids.nbytes()
            + self.asks.nbytes()
            + sys.getsizeof(self.timestamp_ms)
            + sys.getsizeof(self.seq_id)
            + sys.getsizeof(self.received_ts_ms)
        )


def _deep_size(value: object) -> int:
    """Recursively size a legacy row dict, counting shared references per use.

    Args:
        value: Dict, list, tuple or scalar from a built row.

    Returns:
        Sum of ``sys.getsizeof`` across the value and its containers.
    """
    if isinstance(value, dict):
        mapping = cast("dict[object, object]", value)
        return sys.getsizeof(value) + sum(
            _deep_size(key) + _deep_size(item) for key, item in mapping.items()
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


def _check_decimals(books: list[Book]) -> tuple[int, int]:
    """Round-trip every sampled decimal through the scaled-int64 Arrow codec.

    Args:
        books: Sampled books whose levels are checked.

    Returns:
        Number of checked values and number of exact-match failures.

    Raises:
        RuntimeError: If the sample holds fewer than ``MIN_DECIMAL_CHECKS`` values.
    """
    values = [
        value
        for book in books
        for level in (*book.bids, *book.asks)
        for value in (level.price, level.size)
    ]
    if len(values) < MIN_DECIMAL_CHECKS:
        raise RuntimeError(f"need {MIN_DECIMAL_CHECKS} decimals, sample holds {len(values)}")
    scaled = array("q", (_scale(value) for value in values))
    decoded = _decimal_array(scaled).to_pylist()
    expected = [value.quantize(DECIMAL_QUANTUM) for value in values]
    mismatches = sum(1 for got, want in zip(decoded, expected, strict=True) if got != want)
    return len(values), mismatches


def _check_codec_edges() -> int:
    """Round-trip zero, negatives and int64 boundary values through the codec.

    Returns:
        Number of edge values checked.

    Raises:
        RuntimeError: If any edge value fails to round-trip exactly.
    """
    values = [
        Decimal("0"),
        Decimal("0.000001"),
        Decimal("-0.000001"),
        Decimal("1"),
        Decimal("-1"),
        Decimal("999999999999.999999"),
        Decimal("-999999999999.999999"),
    ]
    decoded = _decimal_array(array("q", (_scale(value) for value in values))).to_pylist()
    if decoded != values:
        raise RuntimeError(f"decimal edge cases failed: {decoded} != {values}")
    return len(values)


def _throughput(books: list[Book]) -> tuple[float, float]:
    """Time legacy dict row building against compact array appends.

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
    buffers = _BookBuffers()
    for book in books:
        buffers.append(book)
    compact_s = time.perf_counter() - start
    rows.clear()
    return len(books) / legacy_s, len(books) / compact_s


def main() -> None:
    """Run the sample, comparison and report.

    Raises:
        RuntimeError: If the assembled frame diverges from the source frame.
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

    buffers = _BookBuffers()
    for book in books:
        buffers.append(book)
    compact_total = buffers.nbytes()
    compact_mean = compact_total / len(books)

    table = buffers.table()
    assembled = cast("pl.DataFrame", pl.from_arrow(table))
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
