# spec: Polymarket CLOB Book Service — what we doing

## Overall task
Add a Polymarket service that connects to the public CLOB market websocket, maintains per-asset order book state from `book` snapshots + `price_change` deltas, and publishes the **full updated book** to the `EventBus` on every update. Consumers of the bus stay dumb — they just read complete books.

## Adjacent tasks (out of scope, informed by repo)
- Parquet sink revival (`src/event_stream/` pycache shows a former `parquet_sink.py` + `schema.py`) — future bus subscriber
- Other venue services (Kalshi, HIP3) → arbitrage detection (README goal)
- `last_trade_price` / `tick_size_change` / `best_bid_ask` events — ignored for now
- Dynamic subscribe/unsubscribe mid-connection — later

## Design decisions
- **Models** in `src/polymarket/models.py` (msgspec Structs): wire structs for subscription request, `book`, `price_change`; bus event `ClobBook` (bids/asks as sorted `(price, size)` Decimal pairs, bids desc / asks asc, `timestamp_ms` int)
- **Book state**: per `asset_id`, bids/asks as `dict[Decimal, Decimal]`. On `book` → replace. On `price_change` → set new size, delete level when size == 0 (side from `BUY`/`SELL`)
- **Publish**: after every applied update, publish full `ClobBook` to bus; service logs it via loguru (top few levels)
- **Feed parsing**: typed `msgspec.json` decoding; handle plain-text `PONG`; accept both single-object and array-wrapped event payloads (verified: `book` arrives array-wrapped, `event_type` is the last key). Verified `price_change` shape (flat, not nested `changes`): `{event_type: "price_change", market, timestamp, price_changes: [{asset_id, price, side, size, hash, best_bid, best_ask}]}` — each entry applies one level change; events cover **both tokens of the market**, so consumers must filter by subscribed `asset_id`. Observed `book` has no usable `best_bid`/`best_ask` (null) — compute top-of-book from levels. `last_trade_price` confirmed arriving on the same connection → decoded to an `IgnoredEvent` envelope, logged at debug; a failed `book`/`price_change` decode still warns
- **Asset ids**: passed from `main` into the service; `__main__` takes them from `sys.argv`
- **Wiring**: `ClobMarketFeed` takes an optional `on_event` sink called with each decoded event; `ClobBookService` (`src/polymarket/book.py`) holds the per-asset dict state, filters `price_change` entries by subscribed `asset_id` (both tokens arrive), and publishes one `ClobBook` per affected asset per event before logging top-of-book
- **Reconnect**: `run` loops forever; on `WebSocketException`/`OSError` it backs off and reconnects, resubscribing each time; backoff resets to 1s after a connection stable >=60s; fresh `book` snapshots rebuild state (no explicit reset needed — snapshot replaces)

## Key constants / config
| Constant | Value |
|---|---|
| WS URL | `wss://ws-subscriptions-clob.polymarket.com/ws/market` |
| Subscribe payload | `{"assets_ids": [...], "type": "market"}` (initial_dump defaults true) |
| Ping interval | 10s, text `PING` (server replies `PONG`) |
| Delta semantics | `size` is new aggregate size; `"0"` removes the level |
| Reconnect backoff | 1s start, x2, 30s cap; resubscribe on reconnect (fresh `book` rebuilds state) |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Feed client + wire models: connect, subscribe, PING keepalive, log raw `book`/`price_change` events | `uv run python -m src.polymarket <asset_id>` streams raw feed logs for >60s without dying | baae677 |
| 2 | Book state + bus publishing: maintain book from snapshot→deltas→next snapshot, publish `ClobBook`, log top-of-book | Logs show top-of-book changing after each delta; levels appear/disappear correctly around a `book` snapshot | 56a2203 |
| 3 | Resilience: reconnect with backoff + resubscribe, state rebuild via initial snapshot | Simulated disconnect (e.g. network toggle / server close) → service reconnects and book rebuilds from fresh `book` log | 34fadf5 |
