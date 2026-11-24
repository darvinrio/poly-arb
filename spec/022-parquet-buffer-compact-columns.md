# spec: 022 — parquet buffer memory reduction (compact column buffers) — what we doing

## Overall task

Replace the parquet sink's `list[dict[str, object]]` row buffer with **per-partition
flat typed arrays** so the 100,000-row sink-wide cap fits comfortably on the
2 GB production host without changing the flush policy, the parquet schema or
the on-disk file layout.

The cap stays at `DEFAULT_FLUSH_ROWS = 100_000`. The 5-minute buckets, 300 s
sweep, 4 concurrent writes, bucket-rollover flush and shutdown flush are all
unchanged. This spec changes **only how a buffered row is represented in RAM**.

Target: reduce a buffered Polymarket `Book` row from the measured **~34.6 KB**
to **~1.5 KB** (≈20×), making a full 100k buffer ~150 MB and a peak
140k-row bucket ~210 MB.

## Evidence from the 2026-11-22 run

Run: `logs/arb_exec/2026-11-22_18-49-54.log`, 18:49–20:59 UTC, 24 pairs,
Polymarket + Hyperliquid, 1.24 M rows written.

| Fact | Value |
|---|---|
| Sink-wide cap | 10,000 rows at the time; changed to 100,000 in the working tree |
| Write batches | 268 (105 exactly 10,000 rows; 163 partial bucket flushes) |
| Peak 5-minute bucket (`20:15`) | 140,214 rows total, 92,924 `book` rows |
| `Book` row, mean in-memory dict | **34.6 KB** (120 samples, median 33.0 KB) |
| `Book` row, level shape | mean ~82 levels; sampled deep row had 52 bids + 51 asks |
| One level cost | `dict` 184 B + two `Decimal` 104 B each ≈ **392 B** |
| `Decimal` share of row | **~41%**; per-level dicts **~37%** |
| Server RAM | 1,966 MB total, ~1,605 MB available, 2 vCPU |

At 100k buffered rows with yesterday's mix, roughly 65% are `Book` rows:
**~2.3 GB before Polars frames** — an OOM on this host. The row cap is
currently the only thing keeping RSS bounded.

Replacing `Decimal` with `float` in the existing dict shape only halves the
row (~17 KB), still ~1.7 GB at 100k. The per-level Python object is the real
cost, so the fix is columnar storage, not a scalar type swap.

## Goals

- `Book` buffered row ≤ 2 KB mean, measured by the sink.
- 100k-row buffer ≤ 200 MB; peak 140k-row bucket ≤ 300 MB.
- Parquet output schema, dtypes and values identical to today, including
  `Decimal(18,6)` price/size columns and `List(Struct)` level columns.
- No change to flush triggers, file naming, bucket layout or CLI flags.
- Peak process RSS during a 2 h run at 100k cap **≤ 1 GB**.

## Non-goals

- Changing the cap, bucket width, sweep cadence or flush-all behaviour.
- Reducing the number of one-row part files written by a cap flush-all
  (separate flush-policy spec).
- Compaction of small `part-*.parquet` files.
- Changing stored dtypes to `Float64`.
- Reworking the bus, feed parsers or Polars/analysis layer.
- Rust or any compiled extension of our own.

## Design decisions

### D1 — Flat typed arrays per partition, Arrow assembled only at flush

For every buffer key `(model, venue, bucket, asset)`, the model's compiled
column plan creates one buffer per leaf column, derived from the same
`msgspec.inspect` type that already produces `polars_schema` and
`row_builder`:

- `Decimal` → `array('q')` of `value × 1,000,000`.
- `Int` and `Bool` → `array('q')`; `Bool` uses `bytearray`.
- `String` → Python list of str references (the event already owns the strings).
- `List` → child leaf buffers plus one cumulative-offset `array('i')` per row.
- `Struct` → one child buffer per field.
- `(bids, asks)` tuple → the existing struct convention: two list buffers.
- `Optional` → value buffer plus a validity `bytearray`.
- Top-level row count per partition.

`_route` appends the event's field values directly into the arrays. It does not
build an intermediate row dict, and there is no Python object per level.

At flush, the arrays are wrapped as Arrow arrays and handed to Polars:

- Numeric arrays: `pa.array` accepts `array.array` directly; strings become
  `pa.string()`.
- `List(Struct)` columns: child arrays → `pa.StructArray.from_arrays`, then
  `pa.ListArray.from_arrays(offsets, child)`. Offsets are int32; a partition
  cannot exceed 2^31 levels.
- Top-level `pa.Table` in model field order → `pl.from_arrow` → parquet write.

`pyarrow` is used **only as an array assembler**, not its Python builders.
Nothing is retained as Arrow between flushes; the arrays are the buffer.

### D2 — Decimal is buffered as scaled int64 and rebuilt exactly

`Decimal` values are quantized to 6 dp with the current quantum and rounding
context, then stored as `value × 1,000,000` in a signed int64 array: 8 bytes
instead of a 104-byte `Decimal`.

At flush the int64 array is sign-extended into a little-endian 16-byte int128
buffer and wrapped as `pa.decimal128(18, 6)` with `from_buffers`. This preserves
the current parquet dtype and value exactly, with no float round trip.
`numpy` is used only for that vectorised sign extension.

Guard: `Decimal(18,6)` max is 999,999,999,999.999999; scaled it is
999,999,999,999,999,999, inside int64. Values outside the declared precision
already fail today at quantize/parquet write and keep failing.

### D3 — Strings stay UTF-8 String columns

String columns hold references to the event strings. `asset_id`, `venue` and
`conn_id` repeat per row, so a 100k buffer carries roughly 10–15 MB of
duplicated bytes; that is small relative to the level arrays and keeps the
output dtype `pl.String` unchanged. Dictionary encoding is a later
optimisation, not part of this spec.

### D4 — Schema and values are contract-tested by comparison

The migrated sink must produce, for the same event stream, the same Polars
schema and the same row values as the legacy path. Comparison is a short
baseline run (legacy) and a replay/observation run (new) over the same replay
input or live window, reading both with `pl.read_parquet` and comparing
schemas, row counts and per-column values.

### D5 — Flush and write semantics are unchanged

`_flush` pops the partition's arrays, decrements `_buffered_rows` by the
partition row count, waits for the previous write of the same key and starts a
write task. `_write` assembles the Arrow arrays, builds the Polars frame and
writes the parquet file. Assembly runs in the same worker thread as today's
conversion, so the event loop is not blocked. `_pending`,
`_MAX_CONCURRENT_WRITES`, `part-NNNNNN` naming and dir-scan seeding are
untouched.

### D6 — Migration is per model, legacy path stays until parity

`Book` (folder `book`, the 34.6 KB row) migrates first. The other eight model
types keep the `list[dict]` path behind the existing `_ModelConfig` until each
has a passing parity run. The legacy path is deleted only in the final task.
A constructor-level fallback keeps a single production run revertible without
touching flush logic.

## Memory budget

| Item | Current | New |
|---|---|---|
| `Book` row persistent | 34.6 KB | ~1.5 KB |
| Level payload (82 levels, price+size) | ~32 KB | 82 × 16 B = 1.3 KB |
| Per-row list offsets (int32) | — | 8 B (one per side) |
| Scalar ints | ~200 B | 24 B |
| Strings (`asset_id`, `venue`, `conn_id`) | ~450 B | ~110 B copied |
| 100k rows buffered | ~3.4 GB | **~150 MB** |
| Peak 140k-row bucket | OOM | **~210 MB** |
| Flush transient (Arrow decimal arrays) | ~3.4 GB | **~320 MB** |
| Flush peak (buffer + arrows + writer) | > 2 GB | **~500–600 MB** |
| Process RSS target | > 2 GB | **≤ 1 GB** |

The flush transient is larger than the buffer because Arrow `decimal128` is
16 bytes per value (two per level), while the persistent scaled int64 is
8 bytes per value. That is the price of writing the existing dtype exactly.

## Key constants and config

| Constant | Value | Note |
|---|---|---|
| `DEFAULT_FLUSH_ROWS` | `100_000` | unchanged by this spec |
| `DEFAULT_PARTITION_S` | `300` | 5-minute bucket |
| `DEFAULT_FLUSH_INTERVAL_S` | `300` | closed-bucket sweep |
| `_MAX_CONCURRENT_WRITES` | `4` | unchanged |
| `DECIMAL_DTYPE` | `pl.Decimal(18, 6)` | unchanged on disk |
| Decimal scale | `1_000_000` | int64 storage, int128 output |
| Offset dtype | int32 | cumulative per row, max 2^31 levels |
| Target `Book` row | ≤ 2 KB | ≥17× reduction |
| Target 100k buffer | ≤ 200 MB | budget |
| RSS ceiling | 1 GB | 2 h soak |
| Host RAM | 1,966 MB | srv452195554 |
| New deps | `pyarrow>=26`, `numpy` | runtime; 26 is the verified aarch64 wheel |

## Files expected to change

| File | Change |
|---|---|
| `pyproject.toml`, `uv.lock` | add `pyarrow`, `numpy` |
| `src/sinks/parquet/columns.py` | new: schema-derived column plan, typed leaf buffers, append, Arrow assembly, decimal codec |
| `src/sinks/parquet/service.py` | `_buffers` holds column plans; `_route` appends; `_flush`/`_write` assemble and write |
| `src/sinks/parquet/schema.py` | keep `polars_schema`; `row_builder` retained only as the prototype's dict parity reference |
| `script/prototypes/compact_book_buffer.py` | measured prototype, not production code |
| `spec/022-parquet-buffer-compact-columns.md` | this file |

## TODO list

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 1 | **Prototype and accept the representation.** Read real `Book` parquet rows into the proposed flat arrays, assemble with Arrow, compare bytes/row against the dict row, verify decimal round-trip on ≥10,000 values. No production wiring. | Running `uv run python script/prototypes/compact_book_buffer.py` prints current vs compact bytes/row, ratio, and decimal checks; mean compact row ≤ 2 KB and every sampled value matches the source. | `8ca53e5` |
| 2 | **Add dependencies and the generic column module.** `pyarrow`/`numpy` in `pyproject.toml`; `columns.py` compiles the column plan from `msgspec.inspect` for all field shapes used by the nine models; decimal codec; assemble→`pl.DataFrame`. Sink still on the legacy buffer. | `uv run python -c "import pyarrow, numpy"` succeeds; the prototype rebuilt against `columns.py` produces a `pl.DataFrame` with a schema identical to `polars_schema` for every model; repo checklist passes. | `94be231` |
| 3 | **Wire `Book` only.** `_ModelConfig` gains a column plan; `_route` appends `Book` into arrays and all other models into the legacy list; `_flush` handles both; `_write` assembles in the worker thread. Log buffered bytes and rows per partition at flush. | 10-minute observation run: `data/book` parquet schema and sampled values match a legacy baseline; log shows `Book` bytes/row ≤ 2 KB; process RSS stays under 1 GB; file naming and flush cadence unchanged. | `7d36786` |
| 4 | **Migrate the remaining models**, one commit-sized group at a time: (a) `StampedPriceChangeEvent`, (b) `StampedBookEvent`, (c) `StampedL2Snapshot`, `StampedL2Update`, `StampedL2BookSnapshot`, (d) `ArbSignal`, `ExecutionReport`, `ExposureReport`. Each keeps the legacy path for models not yet migrated. | After each group: the folder's parquet schema, row count and sampled values match baseline; only migrated folders appear in the compact-buffer log; no OOM. | `76922cb`, `2e98745`, `ac6f306`, `a96a155` |
| 5 | **Delete the legacy row path and soak.** Remove `build_row` from `_route`/`_buffers`, remove the fallback flag, run ≥2 h across both venues and ≥24 bucket boundaries at the 100k cap. | Soak log: no OOM, peak RSS ≤ 1 GB, flush lines/parts not worse than the 2026-11-22 baseline, all folders readable by the analytics scan, full verification checklist clean. | `d31b89e` — code landed; soak outstanding |

Tasks 3–5 are permission gates: do not start one until the previous criterion
is reviewed and the human commits it.

## Adjacent tasks (not this spec)

- **Flush-all writes one-row parts.** At cap, every non-empty partition is
  written, including 938 one-row files in the 2026-11-22 run. A flush-selection
  policy (flush only partitions over a floor, or the largest) is its own spec.
- **Compaction** of small `part-*.parquet` files.
- **`Float64` stored prices/sizes** if analytics signs off on dropping the
  `Decimal(18,6)` contract.
- **Cap by bytes** instead of rows; a byte budget would track the real resource
  and remove the model-mix sensitivity.
- **Bounded bus queue/backpressure** if a write stalls.

## Risks and rollback

- **Append CPU.** Per-field Python append plus Decimal scaling may be slower
  than dict building. Task 1 measures rows/s; task 3 records ingest throughput.
- **Flush transient.** Arrow decimal128 doubles the level payload at flush;
  the budget is ~320 MB and must be measured, not assumed.
- **Decimal exactness.** The int128 sign-extension path must be verified on
  negative and large values; a float divide/cast is explicitly rejected.
- **Nested null/empty semantics.** Empty bids/asks and null optional strings
  must round-trip as empty list/null, not as a missing row.
- **Threading.** Arrays are assembled only after the partition leaves
  `_buffers`; no append may race assembly. `_pending` already serialises
  same-key writes.
- **Rollback.** Tasks 3–4 keep the legacy path selectable; reverting means
  flipping the per-model column plan back, with no data-format change.

## Zero code

This spec contains no implementation code. Field shapes, constant names and
measurements only.

## Definition of done

Repo verification checklist passes for every task:

1. `uv run ruff format .`
2. `uv run ruff check . --fix`
3. `uv run ruff check .`
4. `uv run ty check`

Final acceptance: 2 h soak at `DEFAULT_FLUSH_ROWS = 100_000`, both venues, peak
RSS ≤ 1 GB, parquet schema and values unchanged, no regression in flush files
or ingest throughput.

## Prerequisite

The working tree currently carries an uncommitted change from `10_000` to
`100_000` for `DEFAULT_FLUSH_ROWS` (plus untracked `ssh_cred`). The human should
commit the cap change as the baseline for this spec, or state that the cap
stays at 10,000; task 5's RSS criterion assumes 100,000.
