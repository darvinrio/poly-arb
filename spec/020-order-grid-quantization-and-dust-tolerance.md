# spec: 020 — venue size grids, order quantization and a dust tolerance — what we doing

## Overall task

Spec 017 and 019 made the repair path resolve legs, keep a spent pair watching and
distinguish proven from unproven holdings. On 2026-11-14 that machinery met a
quantity no venue could accept and turned the refusal into a hedge that never
existed.

Four defects, each with its own task:

1. **A pre-submit rejection is recorded as an ambiguous fill.** A client can raise
   before a single byte reaches the venue (grid, notional, tick, asset-id), and
   `_place` reports every exception as `unknown`. The ledger then holds a
   position that was never bought.
2. **Repair sizing ignores the venue grid.** The entry planner quantizes onto the
   pair's coarsest size step; `_completion_candidates` and `_unwind` size straight
   from venue fill quantities, so a Polymarket fill of 7.225807 is handed to
   Hyperliquid, which accepts only integers, and the refusal becomes defect 1.
3. **Polymarket market-order amounts are built with limit-order accuracy.** The
   CLOB requires a market order's USDC side at no more than 2 decimals; the
   current amount math rounds it to the tick's amount decimals (4 at a 0.01 tick)
   and the order is rejected with `invalid amounts`.
4. **Flatness is exact equality.** One leg on a 0.01-share grid plus another on a
   1-contract grid, on venues that improve price (and therefore size), leaves no
   exact fixed point. A pair either latches forever at a dust residual or has to
   be declared flat within a tolerance.

Two corrections ride along, both found in the same investigation: our cost basis
for a Polymarket fill is derived from the submission reply's nominal amounts
instead of the cash we signed to spend, and the market metadata a tick is
validated against never expires.

### Incident record (2026-11-14 17:43 UTC, `script/arb_exec/unl_geo_hun.toml`, `--arm`)

Pair 5 (cross-venue long DRAW YES on Polymarket + DRAW NO on Hyperliquid
`#312601`, Georgia vs. Hungary), one attempt, 7 contracts:

| leg | request | venue answer | leg status |
|---|---|---|---|
| Polymarket DRAW YES | BUY 7 @ 0.32 (2.24 USDC, maker/taker 2.24 / 7.0) | CLOB matched 7.225807 shares | `filled` |
| Hyperliquid `#312601` | BUY 7 @ 0.65102 (4.557 USDC) | `Order could not immediately match against any resting orders.` | `error` |

What the service then believed and published:

1. `EXPOSURE pair 5 detected/unknown: before=0 after=2.31225824` — the Polymarket
   leg held 7.225807 at a recorded 0.32.
2. Repair rung 1 built a completion buy of **7.225807** contracts on `#312601` at
   0.66102. `convert_order` refused it before transmission (`size must be integral
   (szDecimals is 0)`), `_place` turned that refusal into an `unknown` leg, and
   `apply_legs` held the whole requested quantity.
3. `EXPOSURE pair 5 completed/flat: before=2.31225824 after=0`, with the one leg
   `hyperliquid #312601: buy unknown price=0.66102 size=7.225807 filled=-@-`.

Read-only ground truth, taken afterwards with the operator's own credentials:

| source | answer |
|---|---|
| Polymarket `/v2/trades` | 17:43:04 BUY 7.225807 @ 0.3099999765 (usdc_size 2.31728) |
| Polymarket `/v2/positions` | current_size 7.2258, avg_price 0.3099, entry_cost 2.2399, entry_fees 0.07728 |
| Hyperliquid `userFills` | no fill from the service; `#312601` BUY 7 @ 0.59601 at 17:50:20 was the operator hedging by hand, seven minutes later, settled at 1.0 |

So the Polymarket leg really did fill **7.225807 shares for the 2.24 USDC we
signed** (`2.24 / 0.30999…`): a fill-or-kill buy spends its USDC maker amount and
derives shares at the price it matched, which is why the quantity is fractional
whenever the book is better than the limit. The pair was then reported flat with
no Hyperliquid leg at all, and the naked leg was closed by hand.

The same run supplies the two numbers the operator asked about. Pair 1
(cross-venue long HOME WIN YES + HOME WIN NO) carried a hedged 8-lot — Polymarket
8 @ 0.25 at 17:22:07 and Hyperliquid 8 @ 0.735 at 17:10:23 — and then bought 6 more
Polymarket at 0.38 while the Hyperliquid leg errored. The ledger held 14 at a
4.28 basis, so the residual 6 was valued at `6 × 4.28 / 14`:

- exposure `1.834285714285714285714285714` — a blended-average quotient, not a
  corrupted ledger;
- completion cost `1.032644285714285714285714286` — `(4.28 + 5.88 + 6 × the live ask) / 14`,
  which pins that ask at 0.71617; above every rung of `risk.repair_costs`, so
  completion was refused and the single permitted exit was submitted as an IOC at a
  bid that did not fill it. Both legs sat to settlement; the Polymarket 14 redeemed
  at 0.

Basis check for the same incident: the venue's own cost for the DRAW YES leg was
2.2399, our ledger recorded 2.31225824 (`7.225807 × 0.32`), because
`_fill_price` divides the reply's `makingAmount` by `takingAmount` and the reply
reports the nominal amounts at the *limit* price, not the cash spent.

## Adjacent tasks (out of scope)

- **Fee-aware accounting.** The venue charges 0.07068–0.07728 on ~2 USDC orders
  (`entry_fees_usdc`), which we never read; at `edge = 0.02` that is material, and
  the ladder's 1.00 ceiling is break-even before fees. Needs a `/v2/positions` or
  `/v2/trades` read, i.e. its own spec with one new integration.
- **Partial-fill cost accuracy.** A FAK that fills partially leaves only the signed
  maker amount as a bound; the true average needs the trade feed (same new piece
  as the fee task).
- **Polymarket's 0.1-share positions dust floor** and its exclusion of archived
  markets, which together make a sub-0.1 holding read as zero.
- **Polymarket has no reduce-only.** An oversell is a silent short that the ledger
  cannot represent.
- **Entry price cushion, depth walking, order splitting, requoting.**
- **The detector's edge model** (it does not know about fees either).
- **Adopting an existing position at arm**, and any persistence of latch,
  provisional, `_exited`, `_cancelled` across restarts.
- **Valuing the residual at the marginal lot instead of the pair's blended
  average.** Considered and rejected here: the blended average is the pair's cost
  basis, the completion ceiling is built from it, and changing it would move every
  latch and breaker number in the same task that changes sizing. Only the report
  text is quantized (task 5).
- **Outcome-equivalence classes across pairs** (spec 015's deferred item).

## Design decisions

- **The transmission boundary is a type, not a guess.** `src/execution/client.py`
  gains a second failure type beside `ExecutionError`: a rejection raised only for
  a request the client refused *before* handing anything to the transport (venue
  or grid unsupported, size/price off grid, notional below the venue minimum,
  malformed asset id, unsupported time-in-force). Clients raise it from conversion,
  never from transport. `_place` maps it to a leg with `status="error"` and the
  client's message; it never reaches `_ambiguous_leg`. `ExecutionError` keeps its
  exact current meaning: something may have left the process and the outcome is
  unknown. The two are mutually exclusive, so the ledger can trust the difference.
- **A rejected order claims nothing.** The one-exit and one-cancel latches are
  claimed when a request is accepted for transmission, not when it is built. A
  locally rejected exit therefore leaves the pair's single exit unspent, which is
  the fix for the ordering bug that currently burns it before `_place` is called.
- **One grid, one module.** A new pure module in `src/execution/` owns
  `size_step(venue, market)` and the request quantization used by the planner, the
  repair and both clients. Today the grid is encoded three times (the planner's
  size step, the signing module's rounding table, Hyperliquid's integrality check)
  and the repair path uses none of them. The signing table stays the source of a
  Polymarket market's decimals; the new module is the only caller of it.
- **Repair requests are quantized before they are built.**
  - a **buy** rounds to the nearest step, half down, so an over-held pair is not
    over-hedged by a whole contract;
  - a **sell** floors to the step and is clamped to the held quantity, so an exit
    can never oversell into a short;
  - the step is the pair's **coarsest** leg step, exactly as the entry planner
    already chooses it, so a hybrid pair always sizes the coarse leg to a whole
    number and lets the fine leg absorb the difference;
  - a quantity that quantizes to zero builds **no order at all** and is treated as
    dust (next decision).
  The leg report carries the quantized request, so the plan, the ledger and the
  venue all describe the same order.
- **Flatness is a value, not an equality.** `pair_is_flat` grows an optional
  tolerance and is judged on the *valued* residual (USDC at entry price), because
  the two legs measure different units (0.2258 shares versus 0.2258 contracts are
  not comparable). The service passes `risk.max_unmatched_dust_usdc`; the pure
  helper keeps a zero default so `exposure.py` stays usable without the key. A
  pair that is flat only within tolerance is written off explicitly: one log line
  names the pair, the venue, the asset and the written-off value, the latch is
  dropped and the provisional entry is forgotten, exactly like an exactly-flat
  pass. The residual itself is **not** sold — it stays at the venue and resolves
  with the market.
- **Flat-by-dust publishes one report, like flat.** The pass that finds the pair
  within tolerance publishes the same `completed`/`flat` shape an exact pass
  publishes, with `exposure_after` carrying the real (quantized) value rather than
  zero, so the dataset shows what was written off. No new `ExposureAction` and no
  new `ExposureStatus`: `flat` means "no longer tradable-blocking", which is what
  the abandonment decision already means.
- **Polymarket market orders are built from a USDC amount.**
  `compute_limit_order_amounts` keeps serving the limit-order contract it was ported
  for, and the client gains the market-order rule: the USDC side is floored to
  2 decimals, the share side is derived from it at the order's price and floored to
  4 decimals, and the share side is additionally floored so the implied price never
  leaves the operator's limit (a buy never pays more, a sell never receives less).
  Consequence: the signed share quantity may be up to one share-grid step smaller
  than requested (6.46 → 6.45 at a 0.01 grid), which is dust the tolerance in this
  spec already covers.
- **Polymarket sizes and prices fail closed.** `_validate_size` gains the market's
  share grid; the existing silent floor to the size decimals is removed. A request
  that would have to be rounded to be signed is a rejection, not a surprise.
- **Cost basis comes from the signed amounts.** For a Polymarket buy the cash spent
  on a full fill is the maker amount we signed (the venue spends it at whatever
  price it matched); the filled size is the venue's; the average price is the
  quotient. A partial fill records the full signed maker amount as the conservative
  bound and says so in the leg's error text. A sell credits the signed taker
  amount. The submission reply's nominal amounts are no longer used as a price —
  they are only used as evidence that a body was well-formed. The same rule fixes
  the resolution path, which today reports a cancelled order's *limit* price as its
  average.
- **Report money is quantized at the boundary.** `exposure_before`/`exposure_after`
  and the completion-cost text are quantized to the sink's 6 decimals before they
  are published, and a fill's `avg_price` at the market's price scale, so Telegram
  and parquet agree and no 28-digit quotient reaches an operator. The ledger's
  internal precision is unchanged.
- **A stale tick is re-read on rejection.** Market metadata is cached per asset
  without expiry, so a market that re-ticks leaves every subsequent order locally
  rejected. On a Polymarket rejection caused by the price or size grid, the client
  refreshes that asset's metadata (a `GET /book` read, no order retry) and re-raises
  the rejection with the fresh tick in its message, so the refusal is actionable and
  the next signal is signed against the current grid. No TTL read on the order path:
  latency there is the arb.
- **Observation mode is untouched.** No clients, no quantization, no rejection path,
  no dust threshold: `--validate`, `--dry-run` and `--test-alert` output stay
  byte-identical apart from the new `[risk]` key being echoed once by arms.
- **No new service, no new event.** `ExecutionLegReport`/`ExposureReport` keep their
  field sets, so both parquet schemas are unchanged; the only schema-visible change
  is the value written into existing Decimal columns.

## Known execution risks

- **Dust is a real position.** A pair declared flat within tolerance still holds up
  to `max_unmatched_dust_usdc` of inventory. It is written off in the log and left at
  the venue; if the market resolves in its favour it pays out, and if not the loss is
  bounded by the threshold.
- **Rounding down under-hedges.** A completion buy rounded down leaves at most one
  coarse step of the over-held leg naked. The alternative (round up) spends a whole
  contract of the missing leg to avoid that; the threshold is the knob.
- **The signed-amount basis is exact only for a full fill.** A partially matched FAK
  records the whole signed maker amount, overstating cost by at most the price
  improvement, and flagged as such on the leg. The trade-feed reconciliation is the
  adjacent task.
- **Rejections become frequent rather than fatal.** Every quantization miss now
  surfaces as an `error` leg with no ledger effect. That is the point, but it means
  a config with a genuinely unsupported tick will skip every attempt loudly instead
  of silently holding phantoms.
- **A tick refresh costs one extra read per rejected attempt.** It happens only after
  a rejection, so the order path pays nothing; a run whose cache is cold pays one
  `GET /book` per configured asset at arm, as today.
- **The breaker reads the same values it did before.** Dust thresholds reduce what a
  latched pair contributes by at most the threshold, and the aggregate deduplicates
  by instrument, so no new trip is possible and a paused trip is not made easier.
- **Fees remain unmodelled.** A pair can complete at a blended 0.99 and still lose
  money after the venue's fee; this spec makes the accounting honest about price,
  not about cost of trading.

## Key constants / config

| Item | Value |
|---|---|
| Rejection type | new exception in `src/execution/client.py`, sibling of `ExecutionError`; raised only pre-transmission by Polymarket and Hyperliquid conversion; `_place` reports it as `status="error"` |
| Ambiguity | unchanged: `ExecutionError` (transport, non-200, top-level venue error) still becomes `unknown` and is held conservatively |
| Grid module | new pure module in `src/execution/` owning `size_step(venue, market)` and request quantization; Hyperliquid step `1`, Polymarket step from the tick's size decimals (0.01 for every configured market) |
| Repair buy | round to nearest coarse step, half down; floor at one step; below one step → no order |
| Repair sell | floor to the coarse step, clamped to held; zero → no order |
| Pair-wide step | the pair's coarsest leg step, unchanged from the entry planner |
| Dust threshold | `risk.max_unmatched_dust_usdc = "0.10"` (new key, USDC, valued at entry price, per pair) |
| Dust write-off | one log line naming pair, venue, asset and value; latch dropped; provisional forgotten; one `completed`/`flat` report with the real `exposure_after` |
| Polymarket market amounts | USDC side 2 decimals (floor), shares 4 decimals (floor), shares additionally floored so the implied price never leaves the limit |
| Polymarket grid | sizes fail closed on the market's share decimals (no silent floor); prices keep the existing tick-grid rule |
| Polymarket basis | BUY cost = signed maker amount, size = venue filled size, avg = cost / size; SELL credit = signed taker amount; reply amounts are never a price |
| Report scale | exposure values and completion cost at 6 decimals; `avg_price` at the market's price scale |
| Metadata refresh | on a Polymarket price/size grid rejection: one `GET /book` for that asset, cache updated, rejection re-raised with the fresh tick; no order retry |
| Unchanged | `risk.max_unmatched_usdc = "20"`, `repair_costs = ["0.98","0.99","1.00"]`, `repair_interval_ms`, `max_exit_slippage`, `exit_book_max_age_ms`, `pending_resolve_*`, `unresolved_grace_ms`, `cancel_stuck_fak`, `execution.leg_notional_target`, `max_signal_age_ms`, entry pricing at the detected top ask, one exit per `(venue, asset)` per run |
| Datasets | unchanged — `execution_report` and `exposure_report` keep their field sets |

## Service topology (target state)

| Service | Extra behaviour | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | repair requests quantized before they are built; rejected legs reported as `error` and never applied; `_exited`/`_cancelled` claimed on transmission only; flatness judged with the dust tolerance and written off loudly | unchanged subscriptions and publications |
| `PolymarketExecutionClient` | market-order amount construction (USDC 2 dp), fail-closed size grid, basis from signed amounts, metadata refresh on a grid rejection, new rejection type | unchanged |
| `HyperliquidExecutionClient` | raises the new rejection type for its integral-size/price/notional checks instead of `ExecutionError` | unchanged |
| `ParquetSink` / Telegram | unchanged wiring; values in existing Decimal columns are quantized, exposure text is shorter | unchanged |

## Files touched

| File | Change |
|---|---|
| `spec/020-order-grid-quantization-and-dust-tolerance.md` | new — this design and staged TODO |
| `src/execution/client.py` | the pre-transmission rejection type and its docstring |
| `src/execution/grid.py` | new — one venue size grid and request quantization |
| `src/venues/polymarket/execution.py` | market-order amount construction, fail-closed size grid, basis from signed amounts, metadata refresh on grid rejection, new rejection type |
| `src/venues/polymarket/signing.py` | market-order amount rule beside the limit-order one; docstrings |
| `src/venues/hyperliquid/execution.py` | conversion raises the new rejection type; unchanged grid |
| `src/strategies/arb_exec/plan.py` | uses the shared grid module; no behaviour change for entries beyond the pm market-amount interaction |
| `src/strategies/arb_exec/service.py` | repair quantization, rejection mapping, latch ordering, flat-by-dust path and its log, report quantization, cost-basis changes' callers |
| `src/strategies/arb_exec/exposure.py` | `pair_is_flat` gains an optional tolerance; docstrings |
| `script/arb_exec/config.py` | `RiskConfig.max_unmatched_dust_usdc` with validation |
| `script/arb_config/render.py` | emit the new `[risk]` key |
| `script/arb_exec/*.toml` | regenerate (or hand-add) the key; files still load without it via the default |
| `PAPERCUTS.md` | any friction met while implementing |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify the execution adapters,
the strategy, the configs or any test. Task 1 cannot begin until the human reviews
this spec and explicitly authorizes it.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec: the rejection/ambiguity split, one grid module, nearest-down buys and floored sells in repair, the 0.10 USDC dust threshold and its write-off, the Polymarket market-amount rule, basis from signed amounts, and the metadata refresh | Human confirms a locally rejected order can never hold quantity, that a repair never asks a venue for an off-grid size, that a pair within 0.10 USDC becomes tradable again with one written-off log line and one `completed` report, and that a 6.46 @ 0.31 Polymarket buy is sent with a 2-decimal USDC amount | — |
| 1 | Transmission boundary: the rejection type, its use by both clients, `_place` mapping it to `error`, and latch claiming on transmission | Recreating the 2026-11-14 pair-5 shape, the Hyperliquid leg reports `error` naming the integral-size rule, the ledger holds nothing on that asset, `EXPOSURE pair 5 failed/...` carries the real 2.24-ish exposure instead of `completed/flat`, and the pair stays latched; a leg that times out in transport still reports `unknown` and is still held; `--validate` unchanged | `e6fd952` |
| 2 | Grid module and repair quantization: buys nearest-down, sells floored and clamped, the pair's coarsest step, zero → no order, the leg report carrying the quantized request | A repair on the 2026-11-14 shape asks Hyperliquid for 7 (not 7.225807) at the live ask and the request reaches the client on-grid; a residual below one step builds no order and logs the dust decision; no fractional size appears in any `EXEC`/`EXPOSURE` leg line for a Hyperliquid asset | `798db16` |
| 3 | Polymarket market-amount construction and fail-closed size grid, plus the metadata refresh on a grid rejection | The pair-3 shape from the same run (size 6.46 @ 0.31) is accepted by the CLOB and either fills or is killed without a 400 `invalid amounts`; an off-grid size is rejected locally as `error` rather than silently floored; re-ticking a cached asset produces one refresh log and a rejection message carrying the new tick, with no order retry | `d08cd3e` |
| 4 | Dust tolerance: `risk.max_unmatched_dust_usdc`, the valued-residual flatness test, the write-off path and its single report | Holding 7.225807 Polymarket against 7 Hyperliquid, the pair goes flat within 2 s of the last pass, publishes exactly one `completed` with `exposure_after` near 0.07, logs the written-off value once, and fires again on a later signal without a restart; the same pair at 0.35 USDC stays latched and keeps repairing | `8b41c1c` |
| 5 | Signed-amount cost basis and boundary quantization | A price-improved Polymarket buy (limit 0.32, match 0.31) records a basis of the 2.24 USDC actually spent and an average near 0.3099, so `EXPOSURE` matches the venue's own `entry_cost_usdc` instead of overstating by 3%; a partially filled reply carries the conservative-bound note; no report field carries more than 6 decimals, and Telegram shows the same figure parquet stores | `e563a07` |
| 6 | Final verification | `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; `--validate`, `--dry-run` and `--test-alert` behave as before; the operator has re-read the incident rows against the new behaviour and reviewed any new `PAPERCUTS.md` entries | deferred |

Each row is a separate permission gate. The human reviews and commits each completed
task before the next row begins; commit hashes are back-filled only after the human
commits. Task 1 is the hotfix — a rejection that can no longer become a phantom —
and may ship on its own. Tasks 2-4 are the cure for the pair-5 shape; task 5 is the
accounting correction found in the same investigation.

## Amendment log

- 2026-11-15 — First draft, from the 2026-11-14 17:43 UTC incident (pair 5, the
  phantom Hyperliquid completion) and the pair-1 numbers the operator asked about.
  Verified against Polymarket `/v2/trades`, `/v2/positions` and Hyperliquid
  `userFills` before writing; the fee gap, the dust floor and reduce-only are
  recorded as adjacent work rather than folded in.
- 2026-11-15 — Task 5 detail. The order-status read reports only the *limit*
  price and the matched size, so the client keeps each submitted order's signed
  amounts by order id (bounded, oldest dropped first) and prices a resolution from
  that record; without it the resolved fill is reported with no average price and
  the caller's own notional stands in as the bound. `parse_order_response` reads
  the reply's amounts only for the filled size. `src/execution/grid.py` gains
  `price_decimals`, the one reader of the signing table's price scale, so a fill's
  `avg_price` is published at the market's own precision; every other published
  report Decimal is quantized to the sink's 6 decimals at `_publish` /
  `_publish_exposure`, leaving the ledger's internal precision untouched.
