# spec: 018 — intergame parquet flush (5-minute buckets, sink-wide cap) — what we doing

## Overall task

Make `ParquetSink` release a finished game's buffered rows to disk during the intergame gap instead
of holding them until shutdown. Today the sink flushes a partition only when **that one partition**
reaches 100 000 rows, or at Ctrl-C. A game that goes quiet never reaches the threshold, so its
buffers stay resident forever — the 2026-11-07 run reached **31.19 GB** doing exactly this.

Three changes, one behaviour:

1. **5-minute buckets** — the partition time unit becomes a 300 s window derived from the event
   timestamp: `bucket=YYYY-MM-DDTHH-MM`. A bucket is closed once the clock moves past it and can
   never legitimately receive more writes.
2. **Closed-bucket flush** — a timer sweep flushes every partition whose bucket is older than the
   current bucket, **regardless of row count** (no floor). A newer event for the same
   `(model, venue, asset)` also flushes the older bucket immediately.
3. **Sink-wide row cap** — `flush_rows` defaults to **10 000 rows across all partitions**; on cap,
   flush every non-empty partition. This is the peak-memory bound, independent of bucket width.

Data shape is unchanged: same models, same schemas, same columns. Only the time folder name and the
flush triggers change. Shutdown flush stays as the final backstop.

## Incident record (2026-11-07)

Run window `logs/arb_exec/2026-11-07_*`, one game (6 Polymarket assets, 6 Hyperliquid coins).

- `python3.12` RSS **31.19 GB**, 43 threads, 106 ports (Activity Monitor screenshot).
- Mid-run flushes were only per-partition threshold hits: 2 book partitions at 19:13, 2 more at
  19:21, `price_change` at 18:16 / 18:38 / 19:09 / 19:21.
- Everything else (6 book partitions at 60k–97k rows, `price_change` 84k and 94k) landed at
  **19:39:29** in the shutdown flush.

Measured from the flushed data, not estimated:

| Fact | Value |
|---|---|
| `Book` row, mean depth on disk | 34.0 bids + 47.6 asks (`hour=2026-11-07T13` partition) |
| Same row as the Python dict the sink buffers | **≈ 41 KB** (deep `sys.getsizeof`; every `Decimal` is re-quantized into a new object by `row_builder`) |
| One 100k-row book partition on disk | 1.1 MB parquet |
| One 100k-row book partition in RAM | **≈ 4 GB** |
| Six book partitions at 60k–97k + two large `price_change` buffers | ≈ 30 GB — matches the screenshot |

Root cause chain:

1. `src/sinks/parquet/service.py:289` — flush only when `len(rows) >= self._flush_rows` for the one
   partition that just received the row.
2. `_route`/`run` have no timer, no idle sweep, and no rollover. Between games no partition receives
   rows, so no threshold is reached and nothing is written.
3. `_partition_dir:307` files rows under `hour=...`; the hour label has no flushing semantics at all.
4. Spec 008 implemented both fixes (hour rollover + sink-wide cap) as commits `92e3285` and
   `c1e3104`, but those commits live only on `remotes/sudeep-fork/parquet-flush`; they are **not
   ancestors of `main-fork` or `origin/main`**. The running branch has neither.

## Design (behaviour only — zero code in this spec)

### 1. 5-minute bucket partitioning

- New label: `floor(event_ts_ms / (bucket_s * 1000))`, rendered `%Y-%m-%dT%H-%M`
  (`bucket=2026-11-07T13-25`). Fallback chain unchanged: model timestamp field → `received_ts_ms`
  → epoch bucket.
- `ParquetSink.__init__` gains `bucket_s: int = DEFAULT_PARTITION_S`.
- Directory becomes `{out}/{folder}/[venue={v}/]bucket={label}/asset_id={a}`.
- Existing `hour=` directories stay on disk and are still read, but **not by one scan**: polars
  1.44.1 rejects a single `pl.scan_parquet(..., hive_partitioning=True)` whose matched paths mix the
  `hour` and `bucket` key names (`SchemaFieldNotFoundError`, and an explicit `hive_schema` does not
  help). Analytics therefore scans each time key separately and joins them with
  `pl.concat(..., how="diagonal_relaxed")`; it never selects the time folder, so no migration is
  required.
- Late/out-of-order events with an old exchange stamp re-open that bucket's directory as a new
  `part-NNNNNN.parquet`; nothing is lost.

### 2. Closed-bucket flush

Two triggers, same write path as today (`_flush`, worker thread, `part-{n:06d}` rotation,
dir-scan-seeded counters):

- **Timer sweep** — `run()` owns one drain task and one timer task under `asyncio.TaskGroup`. Every
  `flush_interval_s` (default 300) the sweep flushes every partition whose bucket label is **< the
  current wall-clock bucket**, any row count. The only partitions that may stay resident are in the
  current bucket, which is still writable by definition.
- **Event-driven rollover** — when an event files under bucket B and an existing buffer for the same
  `(model, venue, asset)` sits under an older bucket, flush that older buffer immediately, without
  waiting for the tick.

The `1000`-row floor from earlier discussion is dropped: a closed bucket is closed, so it is flushed
however small.

### 3. Sink-wide row cap

- `_buffered_rows` increments on every buffered row and decrements by the flushed row count in
  `_flush`, so it always reflects actual buffered rows.
- When it reaches `flush_rows` (default **10 000**, sink-wide), flush every non-empty partition,
  including the current bucket. The next row for that bucket starts a new part file.

### 4. Bounded write concurrency

- `asyncio.Semaphore(_MAX_CONCURRENT_WRITES = 4)` guards the buffer → `pl.DataFrame` conversion and
  write, so a cap-triggered flush-all cannot spawn 32 simultaneous conversions (the previous peak
  doubled every partition's memory at once).

### Memory and file expectations

- Busy game at the 2026-11-07 rate (≈ 640k rows/h, ≈ 53k rows per 5 min): the 10k cap governs —
  flush-all roughly every **~1 minute**, buffered rows ≤ 10k ≈ **≤ 0.5 GB** as book rows.
- Quiet game: cap never fires; each 5-minute bucket lands within one sweep of closing, any size.
- Intergame gap: after the last update of the game, the open bucket closes at the next boundary and
  the next sweep writes it; RSS falls toward the baseline within ≤ 5 minutes.
- Files: ~12 buckets/h × ~14 partitions ≈ 170 directories/h, 1–3 part files each. More files than
  hourly partitions; compaction remains future work.

**Definition of done for every task**: repo verification checklist passes —
`uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check`.

## Adjacent tasks

- Compaction of small `part-*.parquet` files created by the 5-minute layout — future
- `Decimal` → `float64` at row build (~5× memory cut; changes stored dtype
  `pl.Decimal(18, 6)` → `pl.Float64`) — deferred; needs schema-contract sign-off
- Bounded bus queue / backpressure if a write stalls — deferred; the 10k cap shrinks the risk
- Per-game process restart as the flush mechanism — rejected; the service stays long-lived
- Migrating old `hour=` directories to `bucket=` — not needed; hive scanning reads both
- Double SIGINT defeats the shutdown flush — found in the task-5 soak: `run_all`'s
  `finally` awaits `service.shutdown()`, so a second `KeyboardInterrupt` cancels the
  sink's final write (reproduced: single SIGINT → 37 flush lines and the current
  bucket on disk, two SIGINTs 100 ms apart → 0 flush lines, bucket dropped). Fix is
  to ignore SIGINT for the duration of the cleanup block in `src/core/service.py` and
  restore the handler afterwards — deferred, recorded rather than changed

## Key constants

| Constant | Value | Note |
|---|---|---|
| `DEFAULT_PARTITION_S` | `300` | 5-minute bucket width |
| `DEFAULT_FLUSH_INTERVAL_S` | `300` | closed-bucket sweep cadence |
| `DEFAULT_FLUSH_ROWS` | `10_000` | sink-wide rows across all partitions |
| `_MAX_CONCURRENT_WRITES` | `4` | semaphore around parquet writes |
| `DATA_DIR` | `data/` | unchanged |
| Folder label | `bucket=YYYY-MM-DDTHH-MM` | replaces `hour=YYYY-MM-DDTHH` |
| Logs | `logs/<entry>/`, 10 MB rotation | flush lines greppable by `flushed` |
| Book row size (Python) | ≈ 41 KB at ~82 levels | basis for the memory estimate |

## Files touched

| File | Change |
|---|---|
| `src/sinks/parquet/service.py` | bucket label + `bucket=` path; `bucket_s`/`flush_interval_s` constructor params; `_buffered_rows` cap; `TaskGroup` timer sweep; event-driven bucket rollover; write semaphore |
| `script/arb_exec/__main__.py` | pass `bucket_s`/`flush_interval_s`; add `--bucket-s`, `--flush-interval-s`; `--flush-rows` help text → sink-wide budget, default 10 000 |
| `script/ingest/__main__.py` | same two new flags; `--flush-rows` help text corrected |
| `analytics/__main__.py` | `_scan_layouts` scans `hour=` and `bucket=` separately and diagonal-concats them, because one hive scan rejects mixed time keys |

## TODO

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 1 | 5-minute bucket partitioning: `bucket_s` param, `_bucket_label`, `bucket=` path segment; hour fallback chain preserved. | `uv run python -m script.ingest <config> --bucket-s 60 --flush-interval-s 30` for a few minutes → new `data/<model>/.../bucket=YYYY-MM-DDTHH-MM/asset_id=.../part-*.parquet` directories appear each minute while the run is live; `uv run python -m analytics` still scans the tree (old `hour=` and new `bucket=` data together) with no schema error. | `8cb02fe` |
| 2 | Sink-wide row cap at 10 000: `_buffered_rows` counter, flush-all at cap, decrement in `_flush`; per-partition threshold removed. | Run with `--flush-rows 2000` during moderate traffic → `grep flushed` shows multi-partition bursts whose row counts sum to ≈ 2000 without any single partition holding 2000; Activity Monitor RSS stays flat over 30+ min. | `ed6f6b0` |
| 3 | Closed-bucket flush: `TaskGroup` with drain + timer tasks; sweep flushes every partition older than the current wall-clock bucket (any size); an event in a newer bucket flushes older buffers for the same `(model, venue, asset)`. | Live run with `--bucket-s 60 --flush-interval-s 30`: a closed minute's partitions land on disk within ≤ 30 s without shutdown; after stopping the feed, the last closed bucket lands on the next tick and RSS drops toward baseline during the gap. | `4de41bb` |
| 4 | Bounded write concurrency: `asyncio.Semaphore(4)` around buffer→frame conversion and write. | During a cap-triggered flush-all, at most 4 `parquet-write` tasks run at once (log/thread count), and RSS peak during the burst stays under ~1.5 GB. | `13571d5` |
| 5 | Soak verification: defaults, ≥ 2 h run covering both venues and multiple 5-minute boundaries, then stop. | Mid-run: data accumulates continuously, RSS ≤ ~1 GB worst case (typically ≤ ~0.5 GB). Intergame gap: RSS falls to the current-bucket baseline within 5 min of the game's last update. Shutdown adds only small partials; full verification checklist clean. | _pending_ |
