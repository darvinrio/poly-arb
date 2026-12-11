"""Generic parquet sink: buffer bus events per partition and flush each to parquet files."""

import asyncio
import os
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import msgspec
import polars as pl
from loguru import logger

from src.core.bus import EventBus
from src.core.service import Subscriber
from src.sinks.parquet.columns import ColumnPlan, RowBuffer, compile_column_plan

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
    "ts_ms",
    "detected_ts_ms",
    "trigger_detected_ts_ms",
    "started_ts_ms",
)
"""Model field names consulted in order for the partition bucket; string ms or int ms.

``ts_ms`` is the emission stamp of the lifecycle events, so they bucket at
emission time; no other model carries it. ``detected_ts_ms`` covers signal-style
events whose only stamp is the local detection time (e.g. ``ArbSignal``),
``trigger_detected_ts_ms`` covers an exposure report's originating signal and
``started_ts_ms`` is the fallback for the repair action itself. Without these an
``ExposureReport`` has no usable stamp and lands in the epoch bucket.
"""

_RECEIVED_FIELD: str = "received_ts_ms"
"""Transport arrival stamp used as the bucket fallback when the feed stamp is missing or 0."""

_EPOCH_BUCKET: str = "1970-01-01T00-00"
"""Bucket label for events with no usable timestamp at all."""

type ModelSpec = type[msgspec.Struct] | tuple[type[msgspec.Struct], str]
"""A model as plain ``Model`` or ``(Model, "label")`` for the output folder."""

type _PartitionKey = tuple[type[msgspec.Struct], str | None, str, str]
"""Buffer key: (model type, venue or None, UTC bucket label, partition asset id)."""


class _ModelConfig(msgspec.Struct, frozen=True):
    """Derived per-model state: output folder, column plan and field names."""

    folder: str
    """Output folder name under the data root."""
    names: frozenset[str]
    """Field names of the model, used for partition-key extraction."""
    columns: ColumnPlan
    """Flat column plan holding the model's schema and per-field buffer factories."""


_SNAKE_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _default_folder(model: type[msgspec.Struct]) -> str:
    """Snake-case the model class name for its output folder."""
    return _SNAKE_CASE.sub("_", model.__name__).lower()


def _bucket_label(ms: int, bucket_s: int) -> str:
    """UTC floor-bucket label for epoch milliseconds."""
    try:
        start_ms = (ms // (bucket_s * 1000)) * (bucket_s * 1000)
        return datetime.fromtimestamp(start_ms / 1000, UTC).strftime("%Y-%m-%dT%H-%M")
    except (OSError, OverflowError, ValueError):
        return _EPOCH_BUCKET


def _parse_ms(raw: str) -> int:
    """Parse a millisecond timestamp string."""
    try:
        return int(raw)
    except ValueError:
        logger.debug("unparsable timestamp for partitioning: {}", raw[:50])
        return 0


def _stamp_ms(event: msgspec.Struct, names: frozenset[str]) -> int:
    """Extract the partition stamp in epoch milliseconds from an event."""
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
    """Extract the partition asset key from an event."""
    for name in _ASSET_FIELDS:
        if name in names:
            value = getattr(event, name)
            return value if isinstance(value, str) else ""
    return ""


def _venue(event: msgspec.Struct) -> str | None:
    """Extract the venue path segment from an event."""
    value = getattr(event, "venue", None)
    return value if isinstance(value, str) else None


def _atomic_write(frame: pl.DataFrame, path: Path) -> None:
    """Write a frame to parquet atomically; runs in a worker thread."""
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


def _write_compact(buffer: RowBuffer, path: Path) -> None:
    """Assemble a flat column buffer into a frame and write it atomically."""
    _atomic_write(buffer.frame(), path)


class ParquetSink(Subscriber):
    """Buffer events per (model, venue, bucket, asset) partition; flush each to disk."""

    def __init__(
        self,
        bus: EventBus,
        models: Sequence[ModelSpec],
        out_dir: Path = DATA_DIR,
        flush_rows: int = DEFAULT_FLUSH_ROWS,
        bucket_s: int = DEFAULT_PARTITION_S,
        flush_interval_s: int = DEFAULT_FLUSH_INTERVAL_S,
    ) -> None:
        """Derive per-model state and subscribe to the bus, filtered to the models."""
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
        self._registry: dict[type, _ModelConfig] = {}
        model_types: set[type[msgspec.Struct]] = set()
        for spec in models:
            model, folder = spec if isinstance(spec, tuple) else (spec, _default_folder(spec))
            info = msgspec.inspect.type_info(model)
            if not isinstance(info, msgspec.inspect.StructType):
                raise TypeError(f"event model must be a msgspec Struct: {model}")
            self._registry[model] = _ModelConfig(
                folder=folder,
                names=frozenset(f.name for f in info.fields),
                columns=compile_column_plan(model),
            )
            model_types.add(model)
        self.SUBSCRIBES_TO = tuple(self._registry)
        self._queue: asyncio.Queue[msgspec.Struct] = self.subscribe(model_types)
        logger.info(
            "parquet sink subscribed to bus, filtered to {} model types: {}",
            len(model_types),
            ", ".join(sorted(t.__name__ for t in model_types)),
        )
        self._buffers: dict[_PartitionKey, RowBuffer] = {}
        self._buffered_rows: int = 0
        self._pending: dict[_PartitionKey, asyncio.Task[None]] = {}
        self._counters: dict[Path, int] = {}
        self._write_sem = asyncio.Semaphore(_MAX_CONCURRENT_WRITES)

    async def run(self) -> None:
        """Drain the filtered bus queue and sweep closed buckets until cancelled."""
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
        """Flush every closed-bucket partition once per sweep interval."""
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
        """Return the bucket label containing the current wall-clock instant."""
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        return _bucket_label(now_ms, self._bucket_s)

    async def drain(self) -> None:
        """Consume every event already queued, then flush all buffered rows."""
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
        """Drain queued events, flush partitions, await writes. After run cancelled."""
        await self.drain()
        self._buffers.clear()

    def _route(self, event: object) -> list[tuple[_PartitionKey, _ModelConfig]]:
        """Buffer one event and request flushes when needed."""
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
        self._compact_buffer(key, config.columns).append(event)
        self._buffered_rows += 1
        if self._buffered_rows < self._flush_rows:
            return [(k, self._registry[k[0]]) for k in stale]
        return [(k, self._registry[k[0]]) for k in self._buffers]

    def _compact_buffer(self, key: _PartitionKey, plan: ColumnPlan) -> RowBuffer:
        """Return the partition's flat column buffer, creating it when absent."""
        buffer = self._buffers.get(key)
        if buffer is not None:
            return buffer
        rows = plan.new_buffer()
        self._buffers[key] = rows
        return rows

    def _partition_dir(self, config: _ModelConfig, key: _PartitionKey) -> Path:
        """Build the partition directory path for a buffer key."""
        _, venue, bucket, asset = key
        path = self._out_dir / config.folder
        if venue is not None:
            path /= f"venue={venue}"
        return path / f"bucket={bucket}" / f"asset_id={asset}"

    def _next_part(self, dir_path: Path) -> int:
        """Return the next part number for a partition directory, seeded by existing files."""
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
        """Rotate one partition's buffer to a new parquet file in a worker thread."""
        buffer = self._buffers.pop(key, None)
        if buffer is None:
            return
        rows = len(buffer)
        if not rows:
            return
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
            self._write(buffer, path),
            name=f"parquet-write:{path}",
        )

    async def _write(self, buffer: RowBuffer, path: Path) -> None:
        """Assemble and write one batch under the bounded write semaphore."""
        async with self._write_sem:
            await asyncio.to_thread(_write_compact, buffer, path)
        logger.info("flushed {} rows to {}", len(buffer), path)
