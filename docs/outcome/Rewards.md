# Outcome Liquidity Rewards API

> Public, no auth, CORS-open. Ground truth: https://github.com/Outcome-xyz/hip4
> — `src/outcome-rewards/` (`config.ts`, `api.ts`, `docs/OUTCOME-REWARDS.md`).
> Not verified live yet (research note only).

## Base URL

```
https://pd-liquidity-rewards-payouts.outcome-e91.workers.dev
```

Configured in code by the SDK (not env-overridable; per-call `baseUrl` override
supported). Not a Monarch host — a Cloudflare Worker owned by Outcome.

## Routes (all GET, JSON)

| Route | Returns |
|---|---|
| `/v1/rewards` | programme totals |
| `/v1/rewards/{wallet}` | one wallet's summary (+ per-market rewards when present) |
| `/v1/rewards/periods?limit=N` | reward periods |
| `/v1/rewards/leaderboard?limit=N` | wallets ranked by USDC actually paid |

## Response shapes (snake_case wire)

**`/v1/rewards`** — `{paid_usdc, pending_usdc, awarded_usdc, payments, wallets, reward_periods, last_paid_at, last_24h: {paid_usdc, payments}, today: {paid_usdc, payments, wallets}}`

**`/v1/rewards/{wallet}`** — `{wallet, paid_usdc, pending_usdc, awarded_usdc, payments, rewards?: [{market_id, epoch_end_date, market_name, reward_usdc, status, tx_hash, paid_at}]}`

**`/v1/rewards/periods`** — `{periods: [{market_id, epoch_end_date, market_name, period_type: "market"|"epoch", finalized_at, awarded_usdc, paid_usdc, wallets, payments, state: "unpaid"|"partial"|"paid"}]}`

**`/v1/rewards/leaderboard`** — `{wallets: [{rank, wallet, paid_usdc, payments, reward_periods}]}`

## Semantics

- **paid / pending / awarded** — `paid` = USDC actually transferred onchain;
  `pending` = finalized but not yet swept; `awarded` = computed entitlement.
  Leaderboard ranks by `paid`, never by `awarded` (a rank never changes).
- SDK request policy: retry once on 5xx/network errors; **4xx including 429
  fails immediately** (don't retry into a rate limit); 15s timeout.
- Money values are decimal strings (USDC).

## Relevance to polyarb

Maker/liquidity rewards change optimal quoting on `out` venue books — a future
bus consumer can join `market_id` (which maps to HIP-4 side/market ids) against
our book export to compute reward-eligible quoting. Park until book export
lands.
