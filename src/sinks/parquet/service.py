"""Generic parquet sink: buffer bus events per partition and flush each to parquet files.

The sink takes an event bus and a list of msgspec event models — optionally as
``(Model, "label")`` pairs for the output folder — and derives everything per
model from the type itself: polars schema, row builder, column plan, partition
keys and output folder. It subscribes to the bus with a type filter derived from
the same model list, buffers rows per ``(model, venue, bucket, asset)`` partition
— flat typed columns for compact models, legacy row dicts for the rest — and
releases them when the sink-wide buffered row count reaches ``flush_rows``,
when a timer sweep finds their bucket closed, when a newer bucket for the same
instrument arrives, or at shutdown. The registry drop on unknown types stays
as a safety net for unfiltered/replay/test queues.

A partition bucket is the event-stamp floor divided by ``bucket_s`` seconds
(default 5 minutes) and rendered ``bucket=YYYY-MM-DDTHH-MM``, replacing the
former ``hour=`` folders. Old data stays readable because readers scan each
time key separately — one hive scan rejects mixed ``hour``/``bucket`` keys.
"""

import asyncio
import os
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import msgspec
import polars as pl
from loguru import logger

from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Subscriber
from src.sinks.parquet.columns import ColumnPlan, RowBuffer, compile_column_plan
from src.sinks.parquet.schema import polars_schema, row_builder
from src.strategies.arb.models import ArbSignal
from src.strategies.arb_exec.models import ExecutionReport, ExposureReport
from src.venues.hyperliquid.models import (
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
)
from src.venues.polymarket.models import StampedBookEvent, StampedPriceChangeEvent

DATA_DIR: Path = Path("data")
"""Root directory for recorded parquet partitions."""

DEFAULT_FLUSH_ROWS: int = 100_000
"""Sink-wide rows buffered across all partitions before a flush-all."""

DEFAULT_PARTITION_S: int = 300
"""Partition bucket width in seconds (5 minutes)."""

DEFAULT_FLUSH_INTERVAL_S: int = 300
"""Closed-bucket sweep cadence in seconds; consumed by the timer sweep."""

_MAX_CONCURRENT_WRITES: int = 4
"""Maximum parquet conversions and writes in flight at once.

A cap-triggered flush-all can request a write per partition; bounding them keeps
the peak memory of the frame conversions (which double each partition's
buffered rows) to a small multiple instead of a simultaneous spike.
"""

_ASSET_FIELDS: tuple[str, ...] = ("asset_id", "coin")
"""Model field names consulted in order for the partition asset key."""

_STAMP_FIELDS: tuple[str, ...] = (
    "timestamp_ms",
    "time",
    "timestamp",
    "detected_ts_ms",
    "trigger_detected_ts_ms",
    "started_ts_ms",
)
"""Model field names consulted in order for the partition bucket; string ms or int ms.

``detected_ts_ms`` covers signal-style events whose only stamp is the local
detection time (e.g. ``ArbSignal``), ``trigger_detected_ts_ms`` covers an
exposure report's originating signal and ``started_ts_ms`` is the fallback for
the repair action itself. Without these an ``ExposureReport`` has no usable
stamp and lands in the epoch bucket.
"""

_RECEIVED_FIELD: str = "received_ts_ms"
"""Transport arrival stamp used as the bucket fallback when the feed stamp is missing or 0."""

_EPOCH_BUCKET: str = "1970-01-01T00-00"
"""Bucket label for events with no usable timestamp at all."""

type ModelSpec = type[msgspec.Struct] | tuple[type[msgspec.Struct], str]
"""A model as plain ``Model`` or ``(Model, "label")`` for the output folder."""

type _PartitionKey = tuple[type[msgspec.Struct], str | None, str, str]
"""Buffer key: (model type, venue or None, UTC bucket label, partition asset id)."""

type _PartitionBuffer = list[dict[str, object]] | RowBuffer
"""Buffered rows for one partition: legacy column dicts or a flat column buffer."""

_COMPACT_MODELS: tuple[type[msgspec.Struct], ...] = (
    Book,
    StampedPriceChangeEvent,
    StampedBookEvent,
    StampedL2Snapshot,
    StampedL2Update,
    StampedL2BookSnapshot,
    ArbSignal,
    ExecutionReport,
    ExposureReport,
)
"""Models buffered as flat typed columns instead of legacy dict rows.

Migrated model by model under spec 022; every other model keeps the legacy
``list[dict]`` path. Pass an empty sequence to the sink to force the legacy
path for a single run.
"""


class _ModelConfig(msgspec.Struct, frozen=True):
    """Derived per-model state: output folder, schema, row builder and field names."""

    folder: str
    """Output folder name under the data root."""
    schema: dict[str, pl.DataType]
    """Polars schema derived from the model's msgspec types."""
    build_row: Callable[[msgspec.Struct], dict[str, object]]
    """Recursive row builder walking an instance to a column dict."""
    names: frozenset[str]
    """Field names of the model, used for partition-key extraction."""
    columns: ColumnPlan | None = None
    """Flat column plan when the model buffers compactly, else None (legacy rows)."""


_SNAKE_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _default_folder(model: type[msgspec.Struct]) -> str:
    """Snake-case the model class name for its output folder.

    Args:
        model: Model whose class name becomes the folder.

    Returns:
        snake_case form of the class name.
    """
    return _SNAKE_CASE.sub("_", model.__name__).lower()


def _bucket_label(ms: int, bucket_s: int) -> str:
    """UTC floor-bucket label for epoch milliseconds.

    Args:
        ms: Epoch milliseconds from the exchange or transport stamp.
        bucket_s: Bucket width in seconds; the stamp is floored to this width.

    Returns:
        Minute-resolution bucket label ``%Y-%m-%dT%H-%M``, or the epoch bucket
        when the value is out of range.
    """
    try:
        start_ms = (ms // (bucket_s * 1000)) * (bucket_s * 1000)
        return datetime.fromtimestamp(start_ms / 1000, UTC).strftime("%Y-%m-%dT%H-%M")
    except (OSError, OverflowError, ValueError):
        return _EPOCH_BUCKET


def _parse_ms(raw: str) -> int:
    """Parse a millisecond timestamp string.

    Args:
        raw: Timestamp expected to be an integer string of epoch milliseconds.

    Returns:
        Parsed epoch milliseconds, or 0 when unparsable.
    """
    try:
        return int(raw)
    except ValueError:
        logger.debug("unparsable timestamp for partitioning: {}", raw[:50])
        return 0


def _stamp_ms(event: msgspec.Struct, names: frozenset[str]) -> int:
    """Extract the partition stamp in epoch milliseconds from an event.

    Args:
        event: Event instance whose fields carry the exchange timestamp.
        names: Field names present on the event model.

    Returns:
        Epoch milliseconds from the first present stamp field, falling back to
        the transport ``received_ts_ms`` stamp, or 0 when nothing parses.
    """
    for name in _STAMP_FIELDS:
        if name not in names:
            continue
        raw = getattr(event, name)
        if isinstance(raw, int):
            if raw:
                return raw
        elif isinstance(raw, str):
            ms = _parse_ms(raw)
            if ms:
                return ms
    if _RECEIVED_FIELD in names:
        return int(getattr(event, _RECEIVED_FIELD, 0))
    return 0


def _asset_id(event: msgspec.Struct, names: frozenset[str]) -> str:
    """Extract the partition asset key from an event.

    Args:
        event: Event instance whose fields carry the instrument identifier.
        names: Field names present on the event model.

    Returns:
        The ``asset_id`` or ``coin`` field value, or an empty string when absent.
    """
    for name in _ASSET_FIELDS:
        if name in names:
            value = getattr(event, name)
            return value if isinstance(value, str) else ""
    return ""


def _venue(event: msgspec.Struct) -> str | None:
    """Extract the venue path segment from an event.

    Args:
        event: Event instance, which may carry a ``venue`` field.

    Returns:
        The venue value when present, else None (no venue path segment).
    """
    value = getattr(event, "venue", None)
    return value if isinstance(value, str) else None


def _atomic_write(frame: pl.DataFrame, path: Path) -> None:
    """Write a frame to parquet atomically; runs in a worker thread.

    A crash mid-write must never leave a truncated ``part-*.parquet`` that the
    next run treats as a valid part. The frame is written to a sibling ``.tmp``
    file, fsynced, atomically renamed into place, and the directory entry is
    fsynced so the rename survives a power loss.

    Args:
        frame: Assembled frame carrying the model's schema.
        path: Destination parquet path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        frame.write_parquet(tmp)
        with tmp.open("rb") as file:
            os.fsync(file.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_parquet(
    rows: list[dict[str, object]], schema: dict[str, pl.DataType], path: Path
) -> None:
    """Build a frame from legacy row dicts and write it atomically.

    Args:
        rows: Column dicts matching the schema.
        schema: Polars schema for the frame.
        path: Destination parquet path.
    """
    _atomic_write(pl.DataFrame(rows, schema=schema), path)


def _write_compact(buffer: RowBuffer, path: Path) -> None:
    """Assemble a flat column buffer into a frame and write it atomically.

    Assembly happens here, in the worker thread, so the event loop never pays
    for the Arrow conversion.

    Args:
        buffer: Flat column buffer holding the partition's rows.
        path: Destination parquet path.
    """
    _atomic_write(buffer.frame(), path)


def _buffer_rows(buffer: _PartitionBuffer) -> int:
    """Return the number of rows held by a partition buffer.

    Args:
        buffer: Legacy row list or flat column buffer.

    Returns:
        Buffered row count.
    """
    return len(buffer)


class ParquetSink(Subscriber):
    """Buffers stamped events per (model, venue, bucket, asset) partition and flushes each to disk.

    The sink subscribes to the bus with an exact-type filter derived from its
    model registry and buffers derived rows per partition. Compact models
    (spec 022) buffer flat typed columns instead of row dicts; every other
    model keeps the legacy dict path until migrated. When the sink-wide
    buffered row count reaches ``flush_rows`` every non-empty partition rotates
    to ``part-{n:06d}.parquet``; a timer sweep and an instrument rollover also
    flush partitions whose bucket has closed. Part numbers are seeded by
    scanning the partition directory on first flush, so restarts never
    overwrite. Writes run in a worker thread so the ws loop never blocks.
    """

    def __init__(
        self,
        bus: EventBus,
        models: Sequence[ModelSpec],
        out_dir: Path = DATA_DIR,
        flush_rows: int = DEFAULT_FLUSH_ROWS,
        bucket_s: int = DEFAULT_PARTITION_S,
        flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
        compact_models: Sequence[type[msgspec.Struct]] = _COMPACT_MODELS,
    ) -> None:
        """Derive per-model state and subscribe to the bus, filtered to the models.

        Args:
            bus: Event bus to subscribe to; the subscription filter is derived
                from ``models``, which stays the single control of what is logged.
            models: Models to log, optionally as ``(Model, "label")`` for the folder;
                the label defaults to the snake-cased class name.
            out_dir: Root directory for recorded partitions.
            flush_rows: Sink-wide buffered-row budget; reaching it flushes every
                non-empty partition, including the current bucket.
            bucket_s: Partition bucket width in seconds; the event stamp is
                floored to this width for the ``bucket=`` folder.
            flush_interval_s: Closed-bucket sweep cadence in seconds; stored for
                the timer sweep.
            compact_models: Models buffered as flat typed columns; every other
                model keeps the legacy row-dict buffer. Pass an empty sequence to
                revert a single run to the legacy path.

        Raises:
            ValueError: If ``flush_rows`` is not positive, ``bucket_s`` is below
                one minute, or ``flush_interval_s`` is not positive.
        """
        super().__init__(bus)
        if flush_rows <= 0:
            raise ValueError(f"flush_rows must be positive, got {flush_rows}")
        if bucket_s < 60:
            raise ValueError(f"bucket_s must be at least 60 seconds, got {bucket_s}")
        if flush_interval_s <= 0:
            raise ValueError(f"flush_interval_s must be positive, got {flush_interval_s}")
        self._out_dir = out_dir
        self._flush_rows = flush_rows
        self._bucket_s = bucket_s
        self._flush_interval_s = flush_interval_s
        compact = frozenset(compact_models)
        self._registry: dict[type, _ModelConfig] = {}
        model_types: set[type[msgspec.Struct]] = set()
        for spec in models:
            model, folder = spec if isinstance(spec, tuple) else (spec, _default_folder(spec))
            info = msgspec.inspect.type_info(model)
            if not isinstance(info, msgspec.inspect.StructType):
                raise TypeError(f"event model must be a msgspec Struct: {model}")
            self._registry[model] = _ModelConfig(
                folder=folder,
                schema=polars_schema(model),
                build_row=row_builder(model),
                names=frozenset(f.name for f in info.fields),
                columns=compile_column_plan(model) if model in compact else None,
            )
            model_types.add(model)
        self.SUBSCRIBES_TO = tuple(self._registry)
        self._queue: asyncio.Queue[msgspec.Struct] = self.subscribe(model_types)
        logger.info(
            "parquet sink subscribed to bus, filtered to {} model types: {}",
            len(model_types),
            ", ".join(sorted(t.__name__ for t in model_types)),
        )
        self._buffers: dict[_PartitionKey, _PartitionBuffer] = {}
        self._buffered_rows: int = 0
        self._pending: dict[_PartitionKey, asyncio.Task[None]] = {}
        self._counters: dict[Path, int] = {}
        self._write_sem = asyncio.Semaphore(_MAX_CONCURRENT_WRITES)

    async def run(self) -> None:
        """Drain the filtered bus queue and sweep closed buckets until cancelled.

        Two tasks run under one ``TaskGroup``: the drain buffers incoming events
        and flushes on the sink-wide row cap or a bucket rollover for the same
        instrument, while the timer sweep flushes every buffer whose bucket the
        wall clock has already left. Cancelling the run task cancels both.
        """
        async with asyncio.TaskGroup() as group:
            group.create_task(self._drain(), name="parquet-drain")
            group.create_task(self._sweep(), name="parquet-sweep")

    async def _drain(self) -> None:
        """Buffer queued events and flush the partitions routing requests."""
        while True:
            event = await self._queue.get()
            for key, config in self._route(event):
                await self._flush(key, config)

    async def _sweep(self) -> None:
        """Flush every closed-bucket partition once per sweep interval.

        A bucket is closed when the wall clock has advanced beyond it; those
        buffers can never legitimately receive more rows, so they are written
        whatever their size. Only current-bucket partitions stay resident.
        """
        while True:
            await asyncio.sleep(self._flush_interval_s)
            current = self._current_bucket()
            closed = [key for key in self._buffers if key[2] < current]
            if not closed:
                continue
            logger.debug("sweep closing {} bucket partitions before {}", len(closed), current)
            for key in closed:
                await self._flush(key, self._registry[key[0]])

    def _current_bucket(self) -> str:
        """Return the bucket label containing the current wall-clock instant.

        Returns:
            UTC bucket label ``%Y-%m-%dT%H-%M`` for the present moment; labels
            are zero-padded, so lexical order is chronological.
        """
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        return _bucket_label(now_ms, self._bucket_s)

    async def drain(self) -> None:
        """Consume every event already queued, then flush all buffered rows.

        ``run_all`` cancels the sink's ``run`` task before it calls this, so the
        queue may still hold reports published by a service that was awaiting an
        in-flight venue answer. Draining here is what puts the final
        ``ExecutionReport``/``ExposureReport`` into parquet instead of a dead
        queue.
        """
        while True:
            try:
                event = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            for key, config in self._route(event):
                await self._flush(key, config)
        for key in list(self._buffers):
            config = self._registry[key[0]]
            await self._flush(key, config)
        for task in list(self._pending.values()):
            await task
        self._pending.clear()

    async def shutdown(self) -> None:
        """Drain queued events, flush partial partitions and await pending writes.

        Idempotent. Called after the run task is cancelled, so no new events
        arrive from the bus; the queue may still hold events published by a
        service that was shutting down, and the buffers hold every row that the
        row cap or a bucket sweep had not yet flushed.
        """
        await self.drain()
        self._buffers.clear()

    def _route(self, event: object) -> list[tuple[_PartitionKey, _ModelConfig]]:
        """Buffer one event and request flushes when needed.

        A compact model's fields are appended straight into its flat column
        buffers; every other model builds a legacy column dict. A row stamped
        into a newer bucket makes every older buffered bucket for the same
        ``(model, venue, asset)`` closed, so those are requested for an immediate
        flush without waiting for the timer sweep.

        Args:
            event: A published event of any type.

        Returns:
            Partitions to flush: older buckets of the same instrument after a
            rollover, or every non-empty buffer once the sink-wide buffered row
            count reaches ``flush_rows``. An unregistered event type yields an
            empty list (safety net for unfiltered/replay/test queues; the bus
            subscription is already type-filtered).
        """
        config = self._registry.get(type(event))
        if config is None or not isinstance(event, msgspec.Struct):
            return []
        model = type(event)
        venue = _venue(event)
        asset = _asset_id(event, config.names)
        bucket = _bucket_label(_stamp_ms(event, config.names), self._bucket_s)
        stale = [
            key
            for key in self._buffers
            if key[0] is model and key[1] == venue and key[3] == asset and key[2] < bucket
        ]
        key: _PartitionKey = (model, venue, bucket, asset)
        if config.columns is None:
            self._legacy_buffer(key).append(config.build_row(event))
        else:
            self._compact_buffer(key, config.columns).append(event)
        self._buffered_rows += 1
        if self._buffered_rows < self._flush_rows:
            return [(k, self._registry[k[0]]) for k in stale]
        return [(k, self._registry[k[0]]) for k in self._buffers]

    def _legacy_buffer(self, key: _PartitionKey) -> list[dict[str, object]]:
        """Return the partition's legacy row list, creating it when absent.

        Args:
            key: Buffer key identifying the partition.

        Returns:
            Mutable list of column dicts for the partition.
        """
        buffer = self._buffers.get(key)
        if buffer is None or isinstance(buffer, RowBuffer):
            rows: list[dict[str, object]] = []
            self._buffers[key] = rows
            return rows
        return buffer

    def _compact_buffer(self, key: _PartitionKey, plan: ColumnPlan) -> RowBuffer:
        """Return the partition's flat column buffer, creating it when absent.

        Args:
            key: Buffer key identifying the partition.
            plan: Column plan compiled for the model being buffered.

        Returns:
            Mutable row buffer for the partition.
        """
        buffer = self._buffers.get(key)
        if isinstance(buffer, RowBuffer):
            return buffer
        rows = plan.new_buffer()
        self._buffers[key] = rows
        return rows

    def _partition_dir(self, config: _ModelConfig, key: _PartitionKey) -> Path:
        """Build the partition directory path for a buffer key.

        Args:
            config: Derived state of the model being flushed.
            key: Buffer key carrying venue, bucket and asset.

        Returns:
            Directory ``{out}/{folder}/[venue={v}/]bucket={b}/asset_id={a}``.
        """
        _, venue, bucket, asset = key
        path = self._out_dir / config.folder
        if venue is not None:
            path /= f"venue={venue}"
        return path / f"bucket={bucket}" / f"asset_id={asset}"

    def _next_part(self, dir_path: Path) -> int:
        """Return the next part number for a partition directory, seeded by existing files.

        Args:
            dir_path: Partition directory whose parquet files are scanned on first use.

        Returns:
            The next part number, continuing from any existing part files.
        """
        if dir_path not in self._counters:
            existing = dir_path.glob("part-*.parquet") if dir_path.is_dir() else ()
            numbers = [
                int(p.stem.removeprefix("part-"))
                for p in existing
                if p.stem.removeprefix("part-").isdigit()
            ]
            self._counters[dir_path] = max(numbers, default=0) + 1
        else:
            self._counters[dir_path] += 1
        return self._counters[dir_path]

    async def _flush(self, key: _PartitionKey, config: _ModelConfig) -> None:
        """Rotate one partition's buffer to a new parquet file in a worker thread.

        The write task acquires the shared write semaphore before converting the
        buffered rows to a frame, so a cap-triggered flush-all keeps at most
        ``_MAX_CONCURRENT_WRITES`` conversions resident at once.

        Args:
            key: Buffer key identifying the partition.
            config: Derived state of the model being flushed.
        """
        buffer = self._buffers.pop(key, None)
        if buffer is None:
            return
        rows = _buffer_rows(buffer)
        if not rows:
            return
        if isinstance(buffer, RowBuffer):
            size = buffer.nbytes()
            logger.info(
                "compact buffer {}: {} rows, {:.1f} KB ({:.0f} B/row)",
                config.folder,
                rows,
                size / 1024,
                size / rows,
            )
        self._buffered_rows -= rows
        pending = self._pending.get(key)
        if pending is not None:
            await pending
        dir_path = self._partition_dir(config, key)
        path = dir_path / f"part-{self._next_part(dir_path):06d}.parquet"
        self._pending[key] = asyncio.create_task(
            self._write(buffer, config.schema, path),
            name=f"parquet-write:{path}",
        )

    async def _write(
        self, buffer: _PartitionBuffer, schema: dict[str, pl.DataType], path: Path
    ) -> None:
        """Convert and write one batch under the bounded write semaphore.

        Args:
            buffer: Buffered rows for the partition, compact or legacy.
            schema: Polars schema for the frame.
            path: Destination parquet path.
        """
        async with self._write_sem:
            if isinstance(buffer, RowBuffer):
                await asyncio.to_thread(_write_compact, buffer, path)
            else:
                await asyncio.to_thread(_write_parquet, buffer, schema, path)
        logger.info("flushed {} rows to {}", _buffer_rows(buffer), path)
