# spec: HIP-4 / Outcome CLOB Book Service — what we doing

## Overall task
Add a generic Hyperliquid HIP-4 prediction-market service (`src/hip4/`) that
discovers markets via `outcomeMeta`, filters by venue (Outcome = `venue:"out"`
on top of the generic adapter), streams `l2Book` snapshots for **both sides**
(Yes `#<id>0`, No `#<id>1`) of every filtered outcome over one WebSocket, and
publishes the **full book** to the `EventBus` on every update — mirroring the
polymarket book export, but snapshot-replace instead of snapshot+deltas.

Research + endpoints: `docs/outcome/` (Overview, Endpoints, Orderbook, Rewards).

## Adjacent tasks (out of scope, informed by research)
- `skew` / `txyz` / protocol venue books — free via the venue filter later
  (same adapter, different `--venues` value); 3 venues on one connection for
  future arb
- `outcomeMetaUpdates` WS channel for live new-market detection (boot-time
  discovery only for now)
- `trades` WS channel + `recentTrades` capture — trade tape export later
- Outcome liquidity-rewards payouts API (`docs/outcome/Rewards.md`) joined
  against book data for reward-aware quoting
- `settledOutcome` tracking / settlement events on the bus
- USDH/USDC funding ops, signing, order placement (read-only service)
- Parquet sink as bus subscriber (`src/event_stream/`)

## Design decisions
- **Generic adapter, venue filter on top**: `src/hip4/` knows nothing about
  "Outcome" specifically; `venue` is a plain predicate over
  `outcomes[].venue` (absent ⇒ `"protocol"`). CLI `--venues` takes a
  comma list (`out`, `out,skew`, `all`). Default `out`.
- **Discovery**: single `POST /info {type:"outcomeMeta"}` at boot via `httpx`
  (async). Typed with msgspec from the wire samples in `docs/outcome/Endpoints.md`.
  `sideSpecs` index = sideIndex; `quoteToken` recorded as-is (mainnet says
  `USDC`; do not hardcode).
- **Description parsing is best-effort only**: pipe-delimited `key:value`;
  support both `class:priceBinary|...` (protocol) and template style
  (`perp:...|time:YYYYMMDD-HHMM`) for labels/expiry. Never fail a market
  because its description doesn't parse — the TS SDK's classifier is already
  stale vs mainnet; descriptions are labels, not identity. Identity =
  numeric `outcomeId`.
- **Book semantics**: WS `l2Book` messages are full snapshots (verified).
  Book state per side coin = latest snapshot. No delta application, no
  delete-on-zero. Publish full `Hip4Book` per side per snapshot.
- **Subscriptions**: one subscribe per side coin, both sides per outcome
  (mirror polymarket's two-token model). 98 `out` outcomes → ~196 subs on one
  connection. Fan out by the `coin` echo field.
- **Bus event** `Hip4Book` mirrors `ClobBook` (`src/polymarket/models.py`):
  bids desc / asks asc `(price, size)` Decimal pairs, `timestamp_ms` from
  server `time`, `conn_id` + `seq_id` stamping per connection (reuse the
  stamping pattern from `ClobMarketFeed`). Side coin string (e.g. `#12090`)
  is the asset key; metadata carries `outcome_id`, `side_index`, `side_name`,
  `venue`.
- **Feed resilience**: identical policy to `ClobMarketFeed` — reconnect loop,
  backoff 1s ×2 cap 30s, reset after ≥60s stable, replay all subscribes on
  reconnect (first snapshot rebuilds state). No app-level PING needed on HL
  (protocol-level handled by `websockets`); server force-drops ~24h so the
  reconnect loop is mandatory, not defensive.
- **Thin books**: `levels[*]` may be empty (fresh/unquoted markets) — valid
  state, publish as empty book, never error.
- **Wiring**: `meta.py` (models + fetch + filter), `feed.py` (WS client),
  `book.py` (bus publisher), `__main__.py` (CLI). Event bus consumer contract
  stays dumb: reads complete books.

## Key constants / config
| Constant | Value |
|---|---|
| Mainnet info | `https://api.hyperliquid.xyz/info` |
| Mainnet WS | `wss://api.hyperliquid.xyz/ws` |
| Testnet info | `https://api-ui.hyperliquid-testnet.xyz/info` |
| Testnet WS | `wss://api-ui.hyperliquid-testnet.xyz/ws` |
| Discovery payload | `{"type": "outcomeMeta"}` |
| Book sub | `{"method": "subscribe", "subscription": {"type": "l2Book", "coin": "#<coinNum>"}}` |
| Side coin | `#<outcomeId*10 + sideIndex>` (0=Yes, 1=No) |
| Order asset id | `100_000_000 + outcomeId*10 + sideIndex` (reference) |
| Venue values | `out` (Outcome), `skew`, `txyz`, absent ⇒ protocol |
| Quote token | wire `quoteToken` (`USDC` on mainnet 2026-09-09) |
| Backoff | 1s start, ×2, 30s cap, reset after ≥60s stable |
| New dep | `httpx` (only one) |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | `uv add httpx`; `src/hip4/meta.py`: msgspec models for `outcomeMeta`, async fetch, venue filter + description best-effort parse; `src/hip4/__main__.py`: `--list-venues` and `--venues out` listing | `uv run python -m src.hip4 --list-venues` prints venue counts (`out` 98 / `skew` 16 / `txyz` 50 / `protocol` 8-ish); `--venues out` lists outcome ids + side names that match live mainnet | |
| 2 | `src/hip4/feed.py`: WS client, subscribe `l2Book` for both side coins of filtered outcomes, raw snapshot logging, reconnect+backoff (no book state yet) | `uv run python -m src.hip4 --venues out` streams raw `l2Book` snapshots for >60s without dying; kill network → reconnects and resumes | |
| 3 | `src/hip4/book.py` + bus publishing: replace-on-snapshot `Hip4Book` per side coin, publish to `EventBus`, top-of-book log | Logs show top-of-book changing on live trades for both `#<id>0` and `#<id>1`; empty levels on thin books logged as valid | |

## Verification checklist (per task)
1. `uv run ruff format .`
2. `uv run ruff check . --fix`
3. `uv run ruff check .`
4. `uv run ty check`
