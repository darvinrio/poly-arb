# spec: 008 — Parquet hour-rollover + row-cap flush (sink writes continuously, analytics filter fix) — what we doing

## Overall task

Make `ParquetSink` write buffered rows to parquet **continuously during a run** instead of
only when one bucket reaches 100k rows or at shutdown. Two triggers, **no new CLI flags**:

1. **Hour-rollover flush** — when an event arrives for `(model, venue, asset)` stamped with
   hour H, every non-empty buffer for that same `(model, venue, asset)` filed under a
   different hour is flushed. A finished hour's data lands shortly after the hour turns.
2. **Global row cap** — `flush_rows` (default 100k; the `--flush-rows` flag already exists)
   counted across *all* buckets combined; on cap, flush every non-empty bucket.

The shutdown flush stays as the final backstop, unchanged.

## Problem narrative (evidence from two real runs)

| Run | Duration | Buffered rows | Mid-run flushes | Memory | Usable data mid-run |
|---|---|---|---|---|---|
| Sep 10–11 (quiet, 4 ids) | 11h | ~70k | **0** | not measured | none (disk had only older runs) |
| Sep 13 (match, 6 PM assets + 6 HL coins) | 3h45m | ~2.4M | 8 (only `price_change`: one `asset_id=""` bucket per hour at ~170k rows) | **40.64 GB** | none |

Root-cause chain, all verified in logs/data:

1. `_route` (src/sinks/parquet/service.py — flush threshold check) flushes only when **one
   bucket** — keyed `(model, venue, hour, asset)` — reaches `flush_rows` (100_000). Total
   volume fragments across buckets: Sep 13 had 1.39M `Book` rows spread over 24 buckets
   (6 assets x 4 hours) ≈ 58k each → never tripped.
2. The hour in the key is a **filing label only** (it decides the output path
   `.../hour=YYYY-MM-DDTHH/asset_id=.../part-NNNNNN.parquet`). Hour rollover never triggers
   a write — a finished hour's bucket just sits in RAM waiting for more rows.
3. The only other trigger is `shutdown()` (Ctrl-C flush) — in both runs it was the *sole*
   writer (Sep 13: 136 files written at 23:18 on stop).
4. Buffer rows are Python dicts; `Book` rows carry full depth (avg 37 bids + 37 asks) with
   `Decimal` price/size objects (~140 B each in Python) ≈ 20–30 KB/row, vs ~12 B/row on-disk
   parquet. 1.39M fat rows ≈ the observed 40 GB.

## Design (behavior only — zero code in this spec)

- **Hour-rollover flush**: buffers are already keyed `(model, venue, hour, asset)`. After
  buffering an event's row, `_route` additionally collects every non-empty buffer whose key
  matches `(model, venue, asset)` but carries a different hour, and `run()` flushes them
  through the existing flush path (worker-thread write, `part-{n:06d}` rotation,
  dir-scan-seeded counters — all unchanged). No timed wait: the run loop stays a plain
  blocking queue get, simpler than any sweep. Late events stamped with a past hour re-open
  that hour's bucket and are written later as another part file; events with no usable
  timestamp sit in the epoch-hour bucket until a stamped event for the same
  `(model, venue, asset)` arrives or shutdown.
- **Global row cap**: `flush_rows` becomes a sink-wide budget. A counter increments on every
  buffered row and is decremented by every flush (rollover, cap, shutdown) so it always
  reflects actual buffered rows; when it reaches the cap, flush all non-empty buckets. The
  per-bucket threshold check is removed. Default stays 100_000. `--flush-rows` already
  exists on `script/ingest`; only its help text changes ("rows buffered sink-wide", not
  per-partition).
- **Shutdown unchanged**: flush-all then await pending writes; SIGINT (not SIGKILL) remains
  the way to stop ingest so the backstop flush runs.

**Memory and file expectations after the fix:**

- Busy hours (Sep 13 rates, ~640k rows/h): the cap governs — flush-all roughly every 9–10
  min; buffer bounded at 100k rows ≈ 2–3 GB worst case (fat `Book` rows).
- Quiet runs (Sep 10–11, 70k rows over 11h): the cap never fires; rollover governs — each
  hour's data lands within minutes of the hour turning, per `(model, venue, asset)`.
- Residual gap (accepted): a venue that goes permanently quiet holds its tail until
  shutdown — only the rejected sweep would have covered that, and the data involved is
  small by definition (the venue stopped sending).
- Files: busy hours see cap-driven flush-alls fragment hour partitions (~100–150 files/h at
  match rates); quiet hours settle at ~1 part per `(model, venue, asset)` per hour. Both far
  below the sweep design's ~1,400 files/h; compaction stays a future task.

**Definition of done for every task**: repo verification checklist passes —
`uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check`.

## Adjacent tasks

- Interval sweep (timed flush of every non-empty bucket, `--flush-interval` flag) —
  rejected alternative: needs a new CLI parameter, floods disk with small files (~1,400/h at
  match rates), and its only extra coverage over rollover+cap is a permanently-quiet venue's
  small tail
- `Decimal` → `float64` at row build (~5x memory cut; changes stored dtype
  `pl.Decimal(18, 6)` → `pl.Float64`) — deferred; needs explicit schema-contract sign-off
- Bounded bus queue / backpressure if a write stalls — deferred (the cap keeps buffers
  ≤ 100k rows, which shrinks the unbounded-queue risk)
- Compaction of small `part-*.parquet` files after cap-driven flush-alls — future
- Analytics UX (asset/venue selectors, theming) — future

## Key constants

| Constant | Value | Note |
|---|---|---|
| `DEFAULT_FLUSH_ROWS` | 100_000 | semantics change: global rows across all buckets |
| `DATA_DIR` | `data/` | unchanged |
| Logs | `logs/ingest/`, 10 MB rotation | flush lines greppable by `flushed` |
| Analytics output | `analytics/charts/latency.html`, tz `Asia/Kolkata` | unchanged |
| Sep 13 rates (capacity reference) | ~640k rows/h total; `Book` row ≈ 74 levels | basis for memory estimates |

## Files touched

| File | Change |
|---|---|
| `src/sinks/parquet/service.py` | rollover targets in `_route`; global row budget with per-flush decrement; `run()` flushes returned targets; no timed wait |
| `script/ingest/__main__.py` | `--flush-rows` help text: sink-wide budget, not per-partition |
| `analytics/__main__.py` | `since` param; drop hard-coded 16:03 filter |

## TODO

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 1 | Hour-rollover flush: `_route` returns stale-hour targets for the same `(model, venue, asset)`; `run()` flushes them. Rotation, shutdown, partitioning untouched. | Start `uv run python -m script.ingest script/ingest/example.toml` a few minutes before an hour boundary (no flags). Within minutes after the hour turns, `grep flushed logs/ingest/<newest>.log` shows flush lines for previous-hour partitions **while the script is still running**, and new `part-*.parquet` files appear under `data/`. Ctrl-C ends cleanly with a final partial flush. | _pending_ |
| 2 | Global row cap: count `flush_rows` sink-wide; on cap flush all non-empty buckets; remove per-bucket check. | Run with `--flush-rows 5000` during moderate traffic → log shows multi-bucket flush bursts whose row counts sum to ≈ 5000 without any single bucket holding 5000; Activity Monitor memory stays flat over 30+ min. | _pending_ |
| 3 | Analytics: `since` param on `plot_latency`; remove hard-coded filter. | `uv run python -m analytics` against current `data/` → `analytics/charts/latency.html` spans the full range on disk (days, not 2 minutes); passing `since` clips the plot to it. | _pending_ |
| 4 | Soak verification: default flags, ≥ 2 h run covering both venues and at least one hour boundary, then plot. | Mid-run plot shows data accumulating (no shutdown needed); RSS stays ≪ 40 GB (expect ≤ ~3 GB worst case, typically ≤ ~1 GB); shutdown flush adds only small partials; full verification checklist clean. | _pending_ |
