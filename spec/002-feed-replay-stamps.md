# spec: 002 — Feed replay stamps (conn_id / seq_id / received_ts) — what we doing

## Overall task
Stamp every decoded feed event and every published `ClobBook` with transport metadata — `conn_id`, `seq_id`, `received_ts_ms` — as **flat, non-nullable** fields. Purpose: replay (conn_id identifies the connection, seq_id orders events within it) and latency analysis (`received_ts_ms` vs the exchange `timestamp_ms`).

## Adjacent tasks (out of scope, informed by repo)
- Parquet sink revival (`src/event_stream/` — first consumer of these fields; recorded rows keyed by conn/seq)
- Gap detection / replay tooling that consumes recorded conn/seq streams — later
- Other venue services (Kalshi, HIP3) — same stamping pattern will apply there
- Dynamic subscribe/unsubscribe mid-connection — later

## Design decisions
- **Flat fields, non-nullable** (user decision): stamps are plain fields on the events and on `ClobBook` — no envelope wrapper, no `| None`.
- **Wire vs stamped split**: the exchange never sends the stamp fields, so the decode-target wire structs (`BookEvent`, `PriceChangeEvent`) stay pure exchange payloads. New msgspec subclasses `StampedBookEvent(BookEvent)` / `StampedPriceChangeEvent(PriceChangeEvent)` add the three required fields; msgspec supports subclass field extension and the inherited `event_type` tag keeps recorded stamped events round-trippable through the wire decode. `FeedEvent = StampedBookEvent | StampedPriceChangeEvent` (published downstream); `WireEvent = BookEvent | PriceChangeEvent` (feed-internal decode only)
- **`conn_id`**: `uuid4().hex[:8]`, generated per successful connection in the `run()` loop. UUID (not a per-process counter) so ids stay unique across process restarts in recorded data
- **`seq_id`**: per-connection counter starting at 0, incremented **per decoded event** (an array-wrapped payload with 2 events consumes 2 seqs). Text `PONG`s and undecodable messages consume no seq
- **`received_ts_ms`**: epoch milliseconds, captured at message arrival in `_stream` as close to the websocket read as possible (before decode), via `time.time_ns() // 1_000_000`. Naming follows the existing `timestamp_ms` convention
- **Latency analysis**: `received_ts_ms - timestamp_ms` (exchange epoch ms)
- **Reconnect**: new `conn_id` per connection, `seq_id` resets to 0; fresh `book` snapshots rebuild state (existing behaviour, unchanged)
- **ClobBook**: gains the three fields as required fields, propagated from the triggering stamped event (a multi-asset `price_change` shares one stamp across its published books)
- **Logging**: event and `clob_book` log lines include `conn=`, `seq=`, `received_ts=` so stamps are human-verifiable without a sink

## Key constants / config
| Constant | Value |
|---|---|
| `conn_id` | `uuid4().hex[:8]` — new per connection |
| `seq_id` | int, starts 0 per connection, +1 per decoded event |
| `received_ts_ms` | epoch ms int, `time.time_ns() // 1_000_000`, captured at arrival |
| Field types | `conn_id: str`, `seq_id: int`, `received_ts_ms: int` — required everywhere (wire structs excluded) |
| Type split | wire: `BookEvent` / `PriceChangeEvent` (pure); stamped: `StampedBookEvent` / `StampedPriceChangeEvent` (subclasses) |

## Files touched
| File | Change |
|---|---|
| `src/polymarket/models.py` | Stamped subclasses + `FeedEvent`/`WireEvent` unions + `ClobBook` stamp fields |
| `src/polymarket/feed.py` | conn_id generation, seq counter, arrival timestamp capture, stamping, log lines |
| `src/polymarket/book.py` | Propagate stamps into `ClobBook` + log lines |
| `src/polymarket/__main__.py` | None (callback signature flows through) |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Models + feed stamping: stamped subclasses, wire/stamped unions, conn_id per connection, seq counter, arrival capture, feed log lines | `uv run python -m src.polymarket <asset_id>` raw feed logs show `conn=<8-hex> seq=<n> received_ts=<ms>`; seq increments from 0; network toggle → new conn, seq restarts at 0 | d5e9304e0d0ff6c0097eca711999d895e25878ed |
| 2 | Book propagation: `ClobBook` gains required stamps, book service passes them through, `clob_book` log line shows them | `clob_book` logs show the same `conn=`/`seq=`/`received_ts=` as the triggering event; reconnect rebuilds book with fresh conn + seq 0 | 42999dbdd1fca20bcba43c060a160423da4004b1 |
