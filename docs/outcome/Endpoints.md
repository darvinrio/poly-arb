# HIP-4 Endpoints

> Verified live against mainnet 2026-09-09. Ground truth:
> https://github.com/Outcome-xyz/hip4 — `src/adapter/hyperliquid/client.ts`.

## URLs

| Env | REST info | REST exchange | WebSocket |
|---|---|---|---|
| Mainnet | `https://api.hyperliquid.xyz/info` | `https://api.hyperliquid.xyz/exchange` | `wss://api.hyperliquid.xyz/ws` |
| Testnet | `https://api-ui.hyperliquid-testnet.xyz/info` | `https://api-ui.hyperliquid-testnet.xyz/exchange` | `wss://api-ui.hyperliquid-testnet.xyz/ws` |

All REST calls are `POST` with `Content-Type: application/json`. The `exchange`
endpoint is for signed trading actions only — book export needs `info` + `ws`.

## REST — `POST /info` payloads

### Discovery: `outcomeMeta`

```json
{"type": "outcomeMeta"}
```

Response (truncated, verified):

```json
{
  "outcomes": [
    {
      "outcome": 1209,
      "name": "template:priceTouch",
      "description": "perp:HYPE|priceDescription:HYPE-USDC perp mark |seconds:1|target:100|time:20261001-0000",
      "sideSpecs": [{"name": "template:Yes"}, {"name": "template:No"}],
      "quoteToken": "USDC",
      "venue": "out",
      "deployerFeeScale": "1.0"
    }
  ],
  "questions": [
    {
      "question": 191,
      "name": "template:policyRateDecision",
      "description": "decisionDeadline:...|scheduledDecision:20260916-1800",
      "fallbackOutcome": 1226,
      "namedOutcomes": [1227, 1228, 1229],
      "settledNamedOutcomes": []
    }
  ],
  "deployers": [
    {"deployer": "0x08e9c89f46dccee91bdb85c6532eb93a4c335efe", "venue": "skew", "subDeployers": [...]}
  ],
  "feeScale": "1.0"
}
```

Notes:
- `venue` absent ⇒ protocol outcome. Values seen: `out`, `skew`, `txyz`.
- `sideSpecs[i].name` names side `i` (sideIndex 0/1). May carry `token` field.
- Mainnet 2026-09-09: 172 outcomes / 22 questions / 54 KB payload.
- WS channel `outcomeMetaUpdates` pushes live changes (not needed for boot-time
  discovery; useful later for new-market detection).

### Book snapshot: `l2Book`

```json
{"type": "l2Book", "coin": "#12090"}
```

Response (verified):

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

`levels[0]` = bids (price descending), `levels[1]` = asks (price ascending),
`n` = number of resting orders aggregated at the level. Prices are 0–1
probability decimal strings. See `Orderbook.md` for semantics.

### Mids: `allMids`

```json
{"type": "allMids"}
```

Flat `Record<string, string>` keyed by coin name — perp coins, spot coins and
side coins (`#<coinNum>`) all mixed together. 719 prediction-style keys live on
2026-09-09. Cache ~5s (SDK does); WS `allMids` channel exists for streaming.

### Recent trades: `recentTrades`

```json
{"type": "recentTrades", "coin": "#12090"}
```

Array of: `{coin, side: "B"|"A", px, sz, time (ms), hash, tid, users: [buyer, seller]}`.

### Candles: `candleSnapshot`

```json
{"type": "candleSnapshot", "req": {"coin": "#12090", "interval": "1h", "startTime": 1780000000000, "endTime": 1788891610398}}
```

Array of HL candles `{t, T, s, i, o, c, h, l, v, n}` (ms epochs, string OHLCV).

### Settlement: `settledOutcome`

```json
{"type": "settledOutcome", "outcome": 1209}
```

`null` if unsettled; else `{spec: <HLOutcome>, settleFraction: "1"|"0"|split, details, question?}`.

### Account view (positions live in spot)

```json
{"type": "spotClearinghouseState", "user": "0x..."}   // outcome token + quote balances
{"type": "spotMetaAndAssetCtxs"}                       // mark/mid per spot asset
{"type": "frontendOpenOrders", "user": "0x...", "dex": "ALL_DEXS"}
```

## WebSocket — `wss://api.hyperliquid.xyz/ws`

Envelope (verified):

```json
{"method": "subscribe",   "subscription": {"type": "l2Book", "coin": "#12090"}}
{"method": "unsubscribe", "subscription": {"type": "l2Book", "coin": "#12090"}}
```

Each accepted subscribe gets a `{"channel": "subscriptionResponse", ...}` echo
first. Messages route by `channel`, payload in `data`:

| Subscribe `type` | Response `channel` | Payload |
|---|---|---|
| `l2Book` | `l2Book` | `{coin, time, levels: [bids, asks]}` — **full snapshot per update** |
| `trades` | `trades` | array of trade objects (same shape as `recentTrades`) |
| `allMids` | `allMids` | `{coin: mid}` map (diffs of changed mids) |
| `outcomeMetaUpdates` | `outcomeMetaUpdates` | live outcomeMeta changes |
| `candle` | `candle` | `{coin, interval, candle: {...}}` |
| `activeAssetCtx` (spot assets) | **`activeSpotAssetCtx`** | per-spot-coin context — note the channel rename vs subscription type |
| `activeAssetCtx` (perp coins) | `activeAssetCtx` | per-perp-coin context |
| `webData2` | `webData2` | user-specific, includes open orders |

Keepalive / lifetime:
- No app-level ping protocol needed — HL pings at the WS protocol level and
  `websockets` answers automatically. (SDK relies on browser equivalent.)
- An app-level `{"method": "ping"}` exists but is unnecessary for keepalive.
- Server drops connections after ~24h — reconnect logic is mandatory.
- SDK reconnect policy: up to 10 attempts, delay `min(1s * 2^n, 30s)`;
  on reconnect it replays every active subscribe message.

Limits (per HL docs — verify before scaling): POST /info budget ~1200
weight/min per IP (l2Book weight 2); up to 1000 unique subscriptions per WS
connection. Our boot plan (≈196 side-coin book subs) is comfortably inside
both.

## SDK-verified behaviors worth copying

- Info POSTs retry **once** after 1s on 5xx/network errors; 4xx (incl. 429)
  fails immediately — don't retry into a rate limit.
- 15s request timeout.
- `outcomeMeta` responses normalize missing `quoteToken` → `"USDH"` (historical
  default; mainnet wire now says `USDC`).
