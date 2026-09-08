# HIP-4 Prediction Markets — Overview

> Ground truth sources:
> - TS SDK: https://github.com/Outcome-xyz/hip4 (`src/adapter/hyperliquid/` is the reference implementation)
> - All payloads below were verified live against mainnet on 2026-09-09.

## What HIP-4 is

Hyperliquid's prediction-market protocol, running on HyperCore spot book rails.
Outcome (outcome.xyz) is one deployer/venue on those rails; a standard HIP-4
adapter sees every venue and filters by name. There is no Outcome-specific
market-data API — everything goes through the standard Hyperliquid `POST /info`
REST and `/ws` WebSocket.

## Market hierarchy

```
deployer (venue)          outcomeMeta.deployers[] / outcomes[].venue
  └─ question (optional)  outcomeMeta.questions[] — groups named outcomes + fallback
       └─ outcome         outcomeMeta.outcomes[] — one binary instrument
            ├─ side 0     tradeable as #<outcomeId>0   (typically "Yes")
            └─ side 1     tradeable as #<outcomeId>1   (typically "No")
```

- An **outcome** is the binary unit: `sideSpecs` names the two sides
  (index = sideIndex, usually Yes=0 / No=1).
- A **question** groups outcomes (`namedOutcomes` + `fallbackOutcome`, the
  "none of the above" bucket). Price-bucket questions encode their thresholds
  in the question `description`.
- **Settlement**: `POST /info {type: "settledOutcome", outcome: <id>}` returns
  `settleFraction` ("1" = side 0 won, "0" = side 1 won, in-between = split) —
  `null` while unsettled.

## Coin naming (the important part)

| Form | Example | Meaning | Used by |
|---|---|---|---|
| `@<outcomeId>` | `@1209` | Outcome-level coin (AMM instrument; **empty book, not directly tradeable**) | reference only |
| `#<coinNum>` | `#12090` | Per-side probability coin, `coinNum = outcomeId*10 + sideIndex`. **The tradeable instrument** — all books, mids, trades, candles | REST/WS market data |
| `+<coinNum>` | `+12090` | Token balance key in `spotClearinghouseState` | account view |
| order asset id | `100012090` | `100_000_000 + outcomeId*10 + sideIndex` | order placement (not needed for book export) |

Example: outcome `1209` → side coins `#12090` (Yes) and `#12091` (No).

Testnet may additionally use `+` as a side-coin prefix alternative to `#`.

## Venue filtering

`outcomeMeta.outcomes[].venue` — the venue of the deployer that registered the
outcome. **Absent for protocol (HL-native) outcomes.**

Verified mainnet venue counts (2026-09-09, 172 outcomes):

| venue | outcomes | notes |
|---|---|---|
| `out` | 98 | Outcome (outcome.xyz) — our target |
| `txyz` | 50 | TXYZ venue |
| `skew` | 16 | Skew venue |
| (absent) | 8 | protocol priceBinary markets (BTC > $x style) |

Filtering for "Outcome" = `venue == "out"`. A generic HIP-4 adapter with a
venue predicate gets all four groups on one connection.

## Quote token

Wire field `outcomes[].quoteToken` — **`"USDC"` on mainnet today**. The TS SDK
defaults missing values to `"USDH"` (historical; USDH was the original quote
token, spot index 1338). Record the field, don't assume either value.

## Prices

- Probability range 0–1, decimal strings, ~5 decimal places (e.g. `"0.32954"`).
- Side prices are complementary: `mid(#id0) + mid(#id1) ≈ 1` (verified:
  `0.329545 + 0.670455`).
- `allMids` is a flat `Record<coinName, midString>` containing all side coins.

## Outcome `description` formats (gotcha)

Two formats live on mainnet; the TS SDK's classifier only parses the first —
our parser must handle both (or treat descriptions as opaque labels):

```
class:priceBinary|underlying:BTC|expiry:20260909-0600|targetPrice:78535|period:1d   (protocol)
perp:HYPE|priceDescription:HYPE-USDC perp mark |seconds:1|target:100|time:20261001-0000   (venue/template)
```

Both are pipe-delimited `key:value` pairs. `time:`/`expiry:` are
`YYYYMMDD-HHMM` UTC. Venue-deployed markets use `template:*` names
(e.g. `template:priceTouch`, `template:binaryPrice`).

## TS SDK map (where to look in the reference)

| Concern | SDK file |
|---|---|
| URLs, coin helpers, retry | `src/adapter/hyperliquid/client.ts` |
| `outcomeMeta` types | `src/adapter/hyperliquid/types.ts` |
| Market classification | `src/adapter/hyperliquid/market-classification.ts` |
| Book/price/trades fetch + WS subs | `src/adapter/hyperliquid/market-data.ts` |
| Description parsing | `src/adapter/hyperliquid/market-discovery.ts` |
