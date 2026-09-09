# spec: 003 — HIP-4 outcome L2 book service — what we doing

## Overall task
Add a Hyperliquid service (`src/hyperliquid/`) mirroring the polymarket structure: connect to the HL websocket, subscribe to the HIP-4 `l2` channel for outcome coins (encoding passthrough, e.g. `19251` → `#19251`), maintain per-coin book state from the initial snapshot + `l`/`r` deltas, use the `l2Book` channel as recurring full-snapshot drift prevention (replace + drift-diff warn), and publish full books to the `EventBus`. `__main__` endstate: `uv run python -m src.hyperliquid <outcome> [<outcome> ...]` streams and publishes books.

## Adjacent tasks (out of scope, informed by repo)
- Parquet sink as bus subscriber (spec/002 replay stamps feed into it)
- Both-sides subscription (outcome id → `#10N` + `#10N+1`) — later, arg semantics decided as encoding passthrough
- `outcomeMetaUpdates` channel, `outcomeMeta`/`settledOutcome` info queries — later
- Order entry via HIP-4 (spot-like actions) — later
- Other venues (Kalshi, HIP-3) — arbitrage detection (README goal)

## Design decisions
- **Models** (`src/hyperliquid/models.py`, msgspec): wire envelope tagged-union on `channel` — `l2` snapshot (`data.s`: coin, time, `levels: [bids, asks]` of `{px, sz, n}`), `l2` delta (`data.u`: `c`, `t`, `l: [[{p, s}...]]` upserts, `r: [[idx...]]` removals), `l2Book` (`WsBook`: coin, time, levels), `pong`, `subscriptionResponse` (ignored envelope). Prices/sizes as `Decimal` (msgspec string auto-convert), `n` optional
- **Stamped pattern** per spec/002: `StampedL2Snapshot` / `StampedL2Update` / `StampedL2BookSnapshot` subclasses add `conn_id`/`seq_id`/`received_ts_ms`; control messages (pong, ack) consume no seq; `WireEvent`/`FeedEvent` union split identical to polymarket
- **Book state** (`book.py`): per-coin `dict[Decimal, Decimal]` bids/asks. Snapshot → replace. Delta → removals first (`r` indices are positions in the pre-update sorted side, bids desc / asks asc, 0-based — apply as a set, warn + skip out-of-range), then upserts (`l`, `s == 0` removes level, mirroring polymarket semantics — live-verify; docs only show set ops). All-empty delta = heartbeat, skip publish. `l2Book` message → rebuild candidate state, diff vs maintained state, warn on mismatch (drift detected), replace, publish. A drift warning at reconnect (subscribe-time `l2`/`l2Book` snapshot pair taken at different instants) is accepted as benign — replace self-resolves it on the next update
- **Publish**: full `OutcomeBook` (coin, sorted bids desc / asks asc `Level`s, `timestamp_ms`, stamps) to bus after every applied change, top-of-book log line — identical shape/logging style to polymarket `ClobBook`
- **Feed** (`feed.py`): one connection, subscribe `l2` + `l2Book` per coin; ping `{"method": "ping"}` every 30s (server closes idle conns <60s), `pong` logged at debug; reconnect loop with exponential backoff reset after stable 60s; on reconnect resubscribe and let fresh `l2` snapshot rebuild state
- **Arg handling**: `19251` or `#19251` → normalized to `#19251` (encoding = 10·outcome + side); validation that int ≥ 0; no REST calls

## Key constants / config
| Constant | Value |
|---|---|
| WS URL | `wss://api.hyperliquid.xyz/ws` |
| Subscribe (deltas) | `{"method": "subscribe", "subscription": {"type": "l2", "c": "#<enc>"}}` |
| Subscribe (snapshots) | `{"method": "subscribe", "subscription": {"type": "l2Book", "coin": "#<enc>"}}` |
| Ping | `{"method": "ping"}` every 30s → `{"channel": "pong"}` |
| Delta semantics | `u.l[side]` upsert `{p, s}`; `u.r[side]` remove by pre-update sorted index (0-based); removals before upserts |
| Levels | snapshot `{px, sz, n}`; delta ops `{p, s}` — different key names per message type |
| Reconnect backoff | 2s start, ×2, 30s cap; reset after 60s stable (respects 30 new-conns/min) |
| Limits headroom | 1 conn (max 10), 2 subs/coin (max 1000), 1 ping/30s (max 2000 msgs/min) |

## Files touched
| File | Change |
|---|---|
| `src/hyperliquid/models.py` | new — wire + stamped structs, `OutcomeBook`, unions |
| `src/hyperliquid/feed.py` | new — `L2Feed` client (connect/subscribe/ping/stream/reconnect) |
| `src/hyperliquid/book.py` | new — `OutcomeBookService` (snapshot/delta/l2Book apply, drift diff, publish) |
| `src/hyperliquid/__main__.py` | new — argv outcome encodings → feed + service + bus wiring |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Wire models + `L2Feed`: dual subscribe, ping keepalive, tagged-union decode, stamping, raw event logs | `uv run python -m src.hyperliquid 19251` streams raw `l2` snapshot → deltas + `l2Book` snapshot logs (conn/seq/received_ts stamps) for >60s without dying | 3680c74 |
| 2 | Book state + drift prevention: apply snapshot/deltas (removals-then-upserts), l2Book replace with drift-diff warn, publish `OutcomeBook`, top-of-book logs | Logs show top-of-book change per delta; out-of-range removal warn (if seen live); no drift warnings during a quiet 5-min run → parser agrees with exchange snapshots | 0de2535 (+ 52daf92 fix: unprime coin on new conn_id so the first post-reconnect snapshot rebuilds instead of drift-comparing against stale state) |
| 3 | Resilience: reconnect with backoff + resubscribe, state rebuild via fresh snapshot | Network toggle → reconnects, new conn_id, seq restarts 0, book rebuilds from fresh snapshot log | implemented within 3680c74 (feed reconnect/backoff/resubscribe) + 52daf92 (rebuild priming); verified live — reconnect drift warning accepted as benign (self-resolves via replace); clean-close log added to feed.py, pending commit |
