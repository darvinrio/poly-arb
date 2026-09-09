# spec: 004 — Generic parquet sink — what we doing

## Overall task
Add a generic parquet sink in `src/event_stream/`: pass it a bus stream and a list of msgspec event models — `sink(stream, [event1, event2, event3])` — and it derives everything per model from the type itself: polars schema (via `msgspec.inspect`), row builder, partition keys, and output folder. It buffers rows per `(model, hour, asset_id)` partition and flushes each partition to parquet at 100k rows, flushing partials on shutdown. Wiring in both mains becomes: exchange feeds publish stamped events to the bus, book services subscribe and pump, one sink stream captures whatever models you hand it — so what gets logged is controlled entirely by the model list.

## Adjacent tasks (out of scope, informed by repo)
- Gap detection / replay tooling consuming recorded conn/seq streams — later (spec/002)
- Cross-venue arb detection over recorded books — later
- Kalshi / HIP-3 venues — same sink, new models
- Partition compaction / retention, query CLI over `data/` — later

## Design decisions
- **Bus topology**: feed `on_event=bus.publish` (stamped events hit the bus); book services become bus subscribers — they get a type-filtered queue and an async pump task that drains it into the existing `handle_event`, then publish `Book` to the bus as today. Sink takes an unfiltered stream and filters by exact type against its model registry (the model list is the only thing controlling what is logged)
- **Superseded (task 4): sink takes the bus** — `ParquetSink(bus, models, ...)` subscribes internally, filter derived from the same `models` list (exact-type, matching `_route`); `_route`'s registry drop stays as a safety net for unfiltered/replay/test queues. Rationale: uniform `Service(bus, ...)` signature across services; the model list remains the single control of what's logged
- **Superseded (task 5): uniform service composition** — services conform to a `Service` protocol (`async run()` until cancelled, idempotent `async shutdown()`); both mains become compose-and-run with reverse-order shutdown (sink flushes last, fail-fast on first service exit). Venue services owning their feeds is deferred — not in this spec
- **Generic sink**: `ParquetSink(stream, models, out_dir, flush_rows)` where each model is a msgspec Struct subclass, optionally as `(Model, "label")` for the folder name. Exact-`type(event)` registry routing. Unknown types on the stream are dropped
- **Schema derivation** (`schema.py`): `msgspec.inspect.type_info(Model)` → polars dtype: int → Int64, str → String (nullable stays nullable), Decimal → Decimal(10,6), bool → Boolean, Literal → String, list[T] → List, nested struct → Struct, 2-tuple of same type → Struct{bids, asks} (the repo's only tuple shape is (bids, asks) pairs — documented convention). A matching recursive row builder walks instances to column dicts; Decimal values quantized to 6dp at row build (polars would silently round otherwise — verified)
- **Partition extraction** (conventions, per model): asset = `asset_id` field else `coin`; hour ms = `timestamp_ms` else `time` else `timestamp` (string ms); unparsable/0 → `received_ts_ms` fallback. Hour = UTC floor `%Y-%m-%dT%H`
- **Layout**: `data/{folder}/hour={YYYY-MM-DDTHH}/asset_id={id}/part-{n:06d}.parquet`; `Book` gets `venue={venue}/` after folder. `asset_id`/`coin` stays as a data column; hour not stored (path-only)
- **Flush mechanics**: buffer reset on flush; write via `asyncio.to_thread` (never blocks the ws loop); a partition with a pending write awaits it before the next flush; per-partition file counter seeded by scanning the dir on first flush (restart-safe, no overwrites); shutdown = cancel pump → flush all partials → await pending writes
- **Decimal(18, 6)**: sized for level sizes, not just prices — polymarket sizes routinely exceed 10k and silently null out at precision 10 (max 9,999.999999, verified); precision 18 keeps the parquet backing INT64, max 999,999,999,999.999999

## Key constants / config
| Constant | Value |
|---|---|
| Data root | `data/` |
| Folders (wired labels) | `polymarket_book`, `polymarket_price_change`, `hyperliquid_l2_snapshot`, `hyperliquid_l2_update`, `hyperliquid_l2_book_snapshot`, `book` |
| Default folder name | snake_case of class name, when no label given |
| Flush trigger | 100_000 rows per partition; `--flush-rows` CLI override for verification |
| Decimal | `pl.Decimal(18, 6)`, quantize at row build |
| Compression | zstd (polars default) |
| Hour format | UTC `%Y-%m-%dT%H` from exchange ms |

## Files touched
| File | Change |
|---|---|
| `src/event_stream/schema.py` | new — msgspec→polars schema derivation + row builder |
| `src/event_stream/parquet_sink.py` | new — `ParquetSink` (routing, partitioning, rotation, threaded write, shutdown flush) |
| `src/polymarket/__main__.py`, `src/hyperliquid/__main__.py` | feed→bus publish, sink wiring, `--flush-rows` |
| `src/polymarket/book.py`, `src/hyperliquid/book.py` | subscribe via bus + async pump instead of direct callback |
| `src/polymarket/feed.py`, `src/hyperliquid/feed.py` | none (already take `on_event`) |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Bus routing refactor: feeds publish stamped events, book services become bus subscribers with pump tasks, mains rewired | `uv run python -m src.polymarket <asset>` and `-m src.hyperliquid <enc>` log exactly as before (stamped events + books), no sink yet | 85edb1feff4f77a7fb8ad8d1da23573aa5403e63 |
| 2 | Sink core: schema derivation + row builder, partitioning, 100k rotation, threaded write, shutdown flush; wired into polymarket main with `--flush-rows` | Run PM main ~1 min → Ctrl-C → `data/polymarket_book/hour=.../asset_id=.../part-000001.parquet` (and `book/venue=polymarket/...`) opens via `pl.read_parquet` with nested bids/asks + stamps; `--flush-rows 1000` yields `part-000002` | — (verified: run1 → part-000001 ×3 folders, row counts match log lines; run2 → part-000002, no overwrites) |
| 3 | HL wiring + full event list: sink covers all 6 folders across both mains | Run both mains → all six folders populate with readable parquet whose schemas match the derived types; row counts roughly track live log lines | 8f192f9f0bc869c5044cd3f6282a13277fdd7d1b |
| 4 | Sink takes `EventBus`: subscribes internally with filter derived from `models`; PM main passes bus directly | Run PM main ~1 min → Ctrl-C → same folders/rows as task 2; filtered subscription log line; `ty`/`ruff` clean | c2d52bb1f84457b8ad7b9d6fbc03b7fe97f91aeb |
| 5 | Uniform service composition: `Service` protocol (`run()`/`shutdown()`), sink + book services conform, both mains become compose-and-run, reverse-order shutdown (sink flushes last, fail-fast) | Both mains behave identically to tasks 2–3; each main is ~15 lines of construction + `run_all` | — |
