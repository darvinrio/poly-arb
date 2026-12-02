# spec: 025 — restore USDC-denominated Polymarket FAK amounts — what we doing

Base branch: main

This is a small, three-task correction, not a long-horizon project. It reverses a
closed decision from spec 021, so the reversal must be written down here before
code is touched. No branch, commit, push or venue call is part of this spec.

Task 3 is a test-only amendment added after task 1 landed: the offline gate this
spec quotes was red on an assertion that `008cbc7` had already made stale, so the
gate could not prove the amount-contract change.

## Overall task

Restore the Polymarket market-order amount contract for FAK orders so a market
buy is signed with a **2-decimal USDC budget** instead of the 4-decimal limit-order
collateral grid. Keep the share side, the price grid, the size grid, the planner,
the risk caps and every existing venue call unchanged.

The code path is small: `build_signed_order` currently calls
`compute_limit_order_amounts` for every order type. It must select
`compute_market_order_amounts` for FAK and keep `compute_limit_order_amounts` for
resting orders. `compute_market_order_amounts` already exists, is already tested,
and needs no change.

The second task records the reversal: spec 021 WP-05 / P0-16 ("sign FAK by share
amount so the fill cannot exceed the plan") is superseded. That decision is why
the working tree has no caller for the market-amount function and why every PM
FAK since 2026-11-15 has been rejected on a 0.01-tick market.

## Evidence

Run `logs/arb_exec/2026-11-26_19-52-36.log`, pair 23 at 21:27:29.866 UTC,
config `script/arb_exec/sun_jag_cry_rso.toml`. Both legs are Polymarket, tick
`0.01`; the pair is AWAY WIN YES / AWAY WIN NO, target `1.0`, edge `0.02`,
`leg_notional_target = 2`.

| Leg | Top ask | Depth at ask | Shares planned | Plan notional | Maker signed today | CLOB answer |
|---|---|---|---|---|---|---|
| AWAY WIN YES `7855190655…` | 0.57 | 5,586 | 5.41 | 3.0837 | 3.0837 USDC (4 dp) | HTTP 400 `invalid amounts` |
| AWAY WIN NO `1069050367…` | 0.37 | 225 | 5.41 | 2.0017 | 2.0017 USDC (4 dp) | HTTP 400 `invalid amounts` |

`2 / 0.37 = 5.405405…`, ceiled onto the pair's 0.01 **share** grid gives 5.41.
The price grid is 2 dp, but a 2-dp share size times a 2-dp price produces a
4-dp collateral amount. The CLOB's market-buy maker is a USDC budget and allows
at most 2 decimals; the taker (shares) allows 4. `5.41` shares is legal; only the
collateral is refused.

Last week's `data/execution_report` and `logs/arb_exec` show 10 Polymarket
orders refused with exactly this message; a further 13 PM FAKs were accepted but
killed unfilled. One PM order was refused for an unrelated balance/allowance
reason. No other `invalid amounts` source exists.

History:

- `d08cd3e` (spec 020 task 3) added `compute_market_order_amounts` and the FAK
  branch; its acceptance criterion was a 6.46 @ 0.31 PM-only order accepted
  without a 400.
- `e1d47a5` (spec 021 WP-05) deleted the branch to prevent a 7.225807 share
  over-fill on a 7-share plan. It failed closed instead: only 280 of 10,000
  0.01 × 0.01 grid combinations give an already-2-dp collateral amount.
- The over-fill concern was already covered by spec 020: basis comes from the
  signed maker (`_basis_fill` / `_signed_cash`), completion buys are quantized
  onto the pair's coarsest step, and residuals below
  `max_unmatched_dust_usdc = 0.10` are written off with a log.

## Design decisions

### D1 — amount contract follows order type

`build_signed_order` picks the amount function after `resolve_tif`: FAK uses the
market contract; GTC/GTD keep the limit contract. This is the branch `d08cd3e`
had and `e1d47a5` removed. No new function, new flag, new config key or new
dependency.

For a BUY, the market contract floors the USDC budget to 2 dp and floors the
share count to 4 dp. Ceiling would commit more cash than the plan authorized, so
flooring is required. The implied price `maker / taker` stays at or below the
operator's limit.

### D2 — the budget trim is dust, not an unhedge

At pair 23's detected asks the floor costs 0.0037 USDC on the 0.57 leg and
0.0017 USDC on the 0.37 leg: 0.0065 and 0.0046 shares respectively, far below
the 0.01 share grid. The two legs together are short about 0.002 shares.

A FAK buy still spends the signed budget at whatever price it matches, so a
better book can deliver *more* shares than the signed taker (the 7.225807 case).
That over-fill is not created by this change, is paid for at a better price, and
is absorbed by the already-landed basis, quantization and dust rules. Trading a
certain 100% rejection rate for a sub-cent budget trim and a rare absorbable
residual is the intended trade.

### D3 — whole shares are a different strategy decision

Spec 020 requires the **pair's coarsest size step**, not an integer everywhere.
Hyperliquid's step is 1; Polymarket's is 0.01. A PM-only pair such as 23 is
correctly fractional. Forcing 6 shares on the 0.37 leg would spend 2.22 USDC, an
11% overshoot of the $2 target. That is out of scope here.

### D4 — history stays intact

Spec 021 WP-05 and P0-16 keep their commit hash and wording as history. An
explicit `Superseded by spec 025` note is added, with the 400-rate evidence and
the reason. Spec 020 task 3 is shown as restored, not rewritten.

## Key constants and config values

| Name | Value | Change |
|---|---|---|
| `MARKET_AMOUNT_DECIMALS` | `2` | none — already correct, currently unused |
| `MARKET_SHARE_DECIMALS` | `4` | none |
| `ROUNDING_BY_TICK[Decimal("0.01")]` | `amount=4, price=2, size=2` | none — limit orders keep 4-dp collateral |
| `COLLATERAL_DECIMALS` | `6` | none — fixed-math scaling for both amount contracts |
| `ROUNDING_BY_TICK` tick keys | `0.1`, `0.01`, `0.005`, `0.0025`, `0.001`, `0.0001` | none — fail closed on unknown ticks |
| `execution.leg_notional_target` | `2` USDC | none |
| `risk.max_unmatched_dust_usdc` | `0.10` USDC | none |
| Pair 23 tick | `0.01` on both legs | none |
| Pair 23 detected asks | `0.57` / `0.37` | observation only |

## Adjacent tasks (not this spec)

- **Global integer share sizing.** Would require reworking the $2 notional
  target and accepting large overshoots on PM-only pairs. No evidence here that
  it is wanted.
- **Unwind built from unproven quantity.** Last week's pair 10 SELL was refused
  by the CLOB with `balance: 0`; spec 025 does not change exit construction.
- **Naked-leg escalation.** Pair 14 on 2026-11-26 filled on Hyperliquid while
  the PM leg stayed empty and exhausted its repair ladder. Separate risk work.
- **Bid/ask slippage and MM quote-pull behaviour.** The dominant non-400 failure
  last week was no-cross on both venues; no amount-contract change can fix it.
- **Live venue verification.** Only read-only checks (`/positions`,
  `spotClearinghouseState`) are allowed outside an armed run, and none are a
  task here.

## Touched files (verified against the working tree)

| Path | State | Used by |
|---|---|---|
| `src/venues/polymarket/execution.py` | exists | task 1: import and order-type branch in `build_signed_order`, docstring |
| `tests/test_polymarket_execution.py` | exists | task 1: offline assertion in `PolymarketFakOrderTests`, task 3: stale transport-failure assertion; no new test file |
| `spec/025-polymarket-fak-usdc-amounts.md` | new | this spec |
| `spec/021-risk-and-execution-remediation.md` | exists | task 2: document-level supersede banner, WP-05 and P0-16 status notes, amendment log |
| `spec/021-plans.md` | exists | task 2: Plan 08 marked superseded, withdrawn acceptance |

No other file is expected to change. If a task needs another file, stop and
amend this table first.

## TODO list

Each row is a permission gate. Commit hashes are back-filled only after the
human commits. Before starting task N+1, fill task N's `Commit` cell and mark any
partially-done row as such; a landed task must never still show `—`. Every
verification command below runs offline with no secrets and no live venue.

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 1 | **Restore the FAK amount contract and prove it offline.** In `build_signed_order`, select `compute_market_order_amounts` when `resolve_tif` yields FAK and `compute_limit_order_amounts` otherwise; restore the import and correct the docstring. In the existing `PolymarketFakOrderTests`, assert the 5.41 @ 0.57 tick-0.01 buy signs `makerAmount=3080000`, `takerAmount=5410000`, and that a resting order still uses the 4-dp limit contract. Behaviour before documentation. | `uv run python -m unittest tests.test_polymarket_execution` passes; the signed values above are visible in the test; no test file was added; no HTTP request or transaction occurred. | `b65135f` |
| 2 | **Record the reversal.** Supersede spec 021 at document level and mark its WP-05 rows: a status banner under the 021 title, a `Superseded by spec 025` note on the WP-05 rows and on the P0-16 entry in its implementation-status list, an amendment-log entry, and Plan 08 in `spec/021-plans.md` marked superseded with its acceptance withdrawn. Cite the 10 last-week `invalid amounts` refusals and the pair-23 numbers; note that spec 020 task 3 is restored, not rewritten. Documentation only. | Reading spec 020, 021 and 025 together gives one consistent story: share-denominated FAK is no longer the accepted decision, its original commit hash is preserved, and no `—` row from task 1 remains. `git diff --check` passes. | `19d155e` |
| 3 | **Repair the gate the spec quotes.** `PolymarketAvailableBalanceTests.test_transport_failure_raises` asserted an `httpx.ConnectError` read raises `ExecutionError`; since `008cbc7` a connection that never left the process raises `ExecutionRejection` (`_PRE_TRANSMISSION_ERRORS`), which is deliberately not a subclass. Assert `ExecutionRejection` / `CLOB request failed before transmission` and say why the two types differ. Test fixture only — no production behaviour changes. | `uv run python -m unittest tests.test_polymarket_execution` reports `Ran 52 tests ... OK`; the assertion names `ExecutionRejection`; `git diff` touches only `tests/test_polymarket_execution.py` and this spec. | `85060bc` |

Do not start task 2 until task 1's commit hash has been back-filled and the
task 1 criterion has been reviewed and committed by the human.

## Verification checklist

Run after each task, scoped to touched files while other agents are active, and
repo-wide once at the end after all agents have stopped:

1. `uv run ruff format .`
2. `uv run ruff check . --fix`
3. `uv run ruff check .`
4. `uv run ty check`
5. `git diff --check`
6. `uv run python -m unittest tests.test_polymarket_execution`

All six must pass. Full-suite discovery stays red on the known-stale economics
fixture in `tests/test_arb_exec.py` and is not a gate for this spec until that
fixture is repaired.

No transaction is authorized by this spec: no `--arm`, no signed-order
transmission, no venue POST. The only network-free proof is the offline signing
assertion in task 1.
