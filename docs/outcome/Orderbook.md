# HIP-4 Orderbook — `l2Book` semantics

> Verified live on mainnet 2026-09-09 (REST + WS probe on side coin `#12090`).
> Reference: https://github.com/Outcome-xyz/hip4 — `market-data.ts`, `client.ts`.

## Wire shape

One book per **side coin** `#<outcomeId*10 + sideIndex>`:

```json
{
  "coin": "#12090",
  "time": 1788891610398,
  "levels": [
    [{"px": "0.32954", "sz": "5049.0", "n": 3}, {"px": "0.32951", "sz": "97.0", "n": 1}],
    [{"px": "0.32955", "sz": "16.0", "n": 1},  {"px": "0.331",   "sz": "91.0",  "n": 2}]
  ]
}
```

| Field | Meaning |
|---|---|
| `coin` | echo of the subscribed side coin |
| `time` | snapshot epoch ms |
| `levels[0]` | bids, **price descending** (best first) |
| `levels[1]` | asks, **price ascending** (best first) |
| `px` | probability 0–1, decimal string, ~5 dp |
| `sz` | aggregate size at level, decimal string (shares) |
| `n` | number of aggregated orders at the level |

Sorting is server-side; no re-sorting needed on our end.

## Snapshot-only — the big difference vs Polymarket

Every WS `l2Book` message is a **complete book snapshot**. There is no delta
channel. Book state maintenance = replace-on-arrival:

```
Polymarket:  book (snapshot) + price_change (deltas, size=0 removes level)
HIP-4:       l2Book (full snapshot) — every update, always
```

Consequences:
- No level dicts, no delete-on-zero logic, no drift/repair problem.
- One message per book change can be heavier on the wire than deltas — worth
  remembering when we attach a parquet sink.
- Messages only arrive **when the book changes** (no heartbeat spam).

## Subscription model

- One subscribe message per side coin. Both sides of an outcome get their own
  book: `#<id>0` (Yes) and `#<id>1` (No).
- Verified envelope + echo:

```
→ {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "#12090"}}
← {"channel": "subscriptionResponse", "data": {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "#12090", "nSigFigs": null, "mantissa": null}}}
← {"channel": "l2Book", "data": {"coin": "#12090", "time": 1788891610398, "levels": [...]}}
← {"channel": "l2Book", "data": {...}}   // again on next book change
```

- `subscriptionResponse.data` carries `nSigFigs`/`mantissa` (agg details,
  null = default aggregation).
- Scaling: 98 `out`-venue outcomes × 2 sides = 196 subs; all 172 outcomes × 2 =
  344. Both fit one connection (HL caps ~1000 unique subs/connection).
- The `coin` echo lets one connection fan messages out per side coin — no need
  to correlate by subscription order.

## Semantics vs Polymarket book export (cheat sheet)

| | Polymarket CLOB | HIP-4 |
|---|---|---|
| Asset id | 256-bit hex token id | numeric side coin `#<coinNum>` (order id = `100_000_000 + coinNum`) |
| Initial state | `book` snapshot (on subscribe) | first `l2Book` message right after subscribe |
| Updates | `price_change` deltas + fresh `book` on trades | full `l2Book` snapshot on every change |
| Level delete | size `"0"` in delta | n/a (snapshot) |
| Keepalive | text `PING`/`PONG` every 10s | protocol-level ping (handled by lib) |
| Both tokens of a market arrive | yes — consumers filter by subscribed id | only what you subscribed (we subscribe both sides) |
| Price unit | probability 0–1 decimal string | same, ~5 dp |
| Best bid/ask in payload | `best_bid`/`best_ask` (often null in `book`) | compute from `levels[*][0]` |
| Reconnect | resubscribe, snapshot rebuilds | resubscribe (replay subs), snapshot rebuilds |

## Consumer notes for the bus event

- Timestamps: `time` (server epoch ms) per snapshot; stamp arrival
  `timestamp_ms` + `conn_id`/`seq_id` like the polymarket feed does.
- Event identity: side coin string (`#12090`) as the key; consumers join to
  discovery metadata via `outcomeId = coinNum // 10`, `sideIndex = coinNum % 10`.
- Top of book: `levels[0][0]` / `levels[1][0]` — may be empty lists on thin
  books (untested: probe during implementation; assume empty levels possible).
- Empty book possibility: freshly registered outcomes may trade before
  quoting; treat empty `levels[*]` as valid state, not an error.
