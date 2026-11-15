# Full risk and execution review — `poly-arb`

**Review date:** 2026-11-15  
**Reviewed code:** local working tree at `d77b8b9` (`feat(exec): shorten only reports finer than the sink scale`), 19,092 lines across `src/`, `script/`, `analytics/` and 5,920 lines of tests.  
**Production host:** `185.18.222.245:/root/polyarb` at `8a5614a` (10 commits behind local; before the spec-020 fixes). The logs on that host are used as runtime evidence and are labelled as such.  
**Method:** six parallel read-only workstreams — execution-core state machine, Polymarket adapter, Hyperliquid adapter, planner/detector/config, infrastructure/observability, and an independent adversarial system-wide review — plus a manual review of production logs and live read-only venue state. Every function in `src/strategies/arb_exec`, `src/execution`, `src/venues`, `src/core`, `src/sinks`, `script/arb_exec`, `script/arb_config` and the production-adjacent scripts was assigned a verdict.  
**Safety:** no file was modified except this report; no order, cancel, approval, transfer or withdrawal was built or sent. Read-only venue calls were used to confirm the position-form and fee findings.

---

## 0. Reading guide

Severity is about **money and control**, not code aesthetics:

| Severity | Meaning |
|---|---|
| **Critical / P0** | Can create a silent naked position, certify a false flat, or lose the record of one. Must be fixed before the next `--arm`. |
| **High / P1** | Can strand a pair, block every exit, overstate available funds, or make the operator blind. Fix before increasing size. |
| **Medium / P2** | Degrades reliability, accounting accuracy, or recovery. Fix in normal hardening. |
| **Low** | Correctness or observability polish. |

Two facts shape every finding:

1. **The local code is not the code that produced the logs.** The host is 10 commits behind; the spec-020 fixes (pre-transmission rejection, grid quantization, market-amount construction, dust tolerance, signed-amount basis) are already local but have never run live. Findings from the logs are labelled **historical** when local code already fixes them.
2. **The account is not flat and the arm gate cannot see all of it.** A live read on 2026-11-15 showed a Hyperliquid spot balance `+14740` of **40.0 contracts** with `entryNtl` 4.412 USDC, while `parse_spot_positions` matches only `#<encoding>` and therefore reports `0` for `#14740`. It also showed two open Polymarket positions from earlier matches (7.2258 Georgia-draw YES; 6.0 Leeds-NO). The 21:00 armed run logged `0` for every configured asset and armed normally. This is not a theoretical parser concern; it is the live state of the account.

The single-sentence verdict: **the execution design is thoughtful, but the safety model is built on quantity equality in a local ledger, and quantity equality is not evidence of a hedged position.** The system can be, and has been, “flat” on paper while one leg is a phantom or a real holding is invisible.

**Limitations.** This is a static + log + read-only-venue review. No testnet fill simulation, no live order experiment and no fault-injection run was performed. Venue behaviour beyond the two read-only probes (HL `spotClearinghouseState`, PM `/v2/positions`) is taken from the repo docs and the incident record; an assumption that is not marked “live-confirmed” should be verified before it is trusted. The local spec-020 fixes have never run against a venue, so passing local tests is not evidence that the production behaviour is fixed.

---

## 1. Executive verdict and top risks

### 1.1 What is genuinely good

- The **preflight planner** is fail-closed, typed and well tested: unit weights only, freshness, top-of-book size, `max_size`, coarsest venue grid, per-venue $1 minimum.
- The **balance gate** is a correct check-and-reserve under one lock; it reserves at accept and never stacks a second attempt on the same pair.
- **`ExecutionRejection` vs `ExecutionError`** (local, spec 020) is the right boundary: a local refusal cannot become a phantom.
- **Repair quantization** (local) and **dust tolerance** (local) are directionally right.
- The **Polymarket signed-amount basis** (local) is the honest way to price a price-improved FAK.
- The **Hyperliquid signing core** is a faithful port; `recover_l1_signer` self-checks.
- Logs, parquet and Telegram make nearly every decision observable; the incident write-ups in specs 017/019/020 are unusually good.

### 1.2 Top 16 risks, ranked by expected loss

| # | Risk | Where | Why it is ranked here |
|---|---|---|---|
| **P0-1** | An unproven leg can cancel a real fill, so the pair is declared flat | `service.py:1467-1472`, `exposure.py:64-84` | The entire safety layer assumes a conservative hold *adds* exposure. Quantity equality lets it *subtract* exposure. One transport timeout on one leg is enough. |
| **P0-2** | An `unknown` completion buy is counted as a fill and the pair is certified `completed/flat` | `service.py:1645-1675`, `2018-2064` | A repair can invent the hedge it was supposed to buy. Reproduced by log pair 5 at 17:43:07. |
| **P0-3** | An ambiguous unwind is followed by a completion buy, so a real sell plus a real buy leaves a naked leg reported flat | `service.py:2066-2167`, `1642-1666` | The opposite of P0-2; the repair makes the account worse and reports success. |
| **P0-4** | Hyperliquid positions are read as `#<encoding>`, while the venue returns `+<encoding>` | `hyperliquid/execution.py:540-567` | Live: 40.0 `+14740` reads as 0. The arm-flat gate, the repair “proof”, and the breaker are all blind. |
| **P0-5** | Fees are absent from edge, cost basis and the repair ladder; the 1.00 rung is a guaranteed loss | `arb/service.py:135`, `exposure.py:357-396`, `service.py:1625-1626` | Live PM fees are 3–3.5 % of a ~$2 leg. A 2-cent edge is largely fee. Rung 3 is negative before slippage. |
| **P0-6** | `leg_notional_target` is a floor, not a cap; one attempt can send $30–$490 | `plan.py:381-385`, `epl_lee_tot.toml:104` | Signals pair a 0.91 leg with a 0.06 leg. Logs show a $30.94 PM leg on a “$2” target; `max_size=500` allows ~$490. |
| **P0-7** | Cross-venue pairs are basis trades, not arbitrage, and nothing verifies outcome identity at runtime | `config.py:540-552`; six cross-venue pairs | A wrong home/away/draw mapping can pay 0 or 2. The match card stores tokens, not resolution rules. |
| **P0-8** | Shared instruments across 12 sibling pairs: `max`-dedupe undercounts, account-wide proof can sell a sibling’s shares, `_exited` can block a sibling’s only exit | `exposure.py:478-504`, `service.py:2208-2281` | Every token appears in two pairs in the generated set. The risk unit is the pair, but the position unit is the outcome. |
| **P0-9** | One unfilled IOC exit burns the only exit for that instrument for the whole run | `service.py:2153-2160`, `2208-2212` | Logs: pair 10 rung 2 submitted a sell that did not fill; rung 3 refused with “an exit was already submitted this run”. Pair 1 repeated the same shape. |
| **P0-10** | Shutdown loses the reports that matter most | `core/service.py:133-138`; sink shutdown | Consumers are cancelled before `ArbExecutionService.shutdown()` awaits in-flight attempts. The final `partial`/`unknown` report is published into dead queues. |
| **P0-11** | `--arm` checks that Telegram is *configured*, not that it can *deliver* | `script/arb_exec/__main__.py:457-474`; `telegram/service.py:161-186` | The only live alert channel can be 401/500-dead for the entire run. |
| **P0-12** | Plaintext root SSH credential in the repo root and a world-readable `.env` | `/workspace/repos/poly-arb/ssh`, `.env` mode 644 | A hot mainnet key and a host root password on the same filesystem. This is a total-loss risk independent of the trading logic. |
| **P0-13** | Polymarket accepted-order parsing can invert a real fill into a definitive `error` | `polymarket/execution.py:637-646` | The parser requires `errorMsg == ""`; the field is optional in the docs. A filled order can be reported `error`, so the hedge is allowed to sell the other leg. |
| **P0-14** | Polymarket `MATCHED`/terminal with missing or zero `size_matched` clears a hold | `polymarket/execution.py:719-741` | `size_matched` is required by the docs but not enforced; a zero/missing read becomes a zero fill and releases the provisional hold. |
| **P0-15** | Config cannot prove two legs are complements, and `target` is unbounded above | `script/arb_exec/config.py:555-614`, `579` | Any two cheap asks form a “pair”; `--target 2.0` validates and fires guaranteed-loss trades. |
| **P0-16** | Polymarket FAK is a USDC market order, not the equal share quantity the planner assumes | `plan.py:383-388`, `polymarket/execution.py:410-413` | PM can fill 7.225807 shares for a planned 7, leaving a real fractional residual on every PM entry. |

P0-1 through P0-3 are all one root cause: **orders are not first-class and flatness is quantity equality, not a verified state.** The architectural fix in §10 collapses all three. P0-13 and P0-14 are the same defect at the Polymarket reply boundary; P0-15 and P0-16 are the same defect at the config/order-model boundary.

---

## 2. System map, state and invariants

### 2.1 Pipeline

```
venue feeds → book services → ArbDetectService
                                    │ ArbSignal
                                    ▼
                          ArbExecutionService
                     ┌──────────────┼──────────────┐
                     ▼              ▼              ▼
                ExecutionReport  ExposureReport  repair loop
                     │              │              │
                     ▼              ▼              ▼
                parquet sink     telegram sink   venue clients
```

`ArbExecutionService` is the only subscriber of `ArbSignal` and the only publisher of `ExecutionReport`/`ExposureReport`. It owns every venue client and all execution state. There is no durable state between runs.

### 2.2 The five ledgers the service keeps

| Ledger | Key | Meaning | Where |
|---|---|---|---|
| Balance | `Venue` | last adopted USDC balance | `_ledger` |
| Reservation | attempt seq → venue → USDC | in-flight `notional` | `_reservations` |
| Held | `(pair_id, asset_id)` | quantity the pair owns, confirmed or conservative | `_held` |
| Cost basis | `(pair_id, asset_id)` | cash paid for `_held` | `_cost_basis` |
| Ladder / episode | `pair_id` | rung, trigger, watch, repair-in-flight | `_repair_attempts`, `_latched_trigger`, `_watching`, `_repairing` |
| One-shot latches | `(venue, asset)` | one exit, one cancel per run | `_exited`, `_cancelled` |
| Provisional | `(pair_id, asset_id)` | the exact unresolved contribution to release | `_provisional` |

All seven are in memory. None has an attempt id, an order id, a timestamp, or a durable record.

### 2.3 What “flat” currently means

There are **three different definitions** in one service:

1. `pair_is_flat(pair, held)` — exact quantity equality, used by `_detect_exposure` (`service.py:1471`).
2. `_pair_is_flat(pair)` — equality or valued residual ≤ `max_unmatched_dust_usdc`, used by `_repair`, `_blocked_reason`, `_watch` (`service.py:1848-1862`, `1665-1666`).
3. Arm flat — every configured asset reads exactly `0` (`service.py:874-880`).

A pair can be “tradable flat” under (2), “not detected” under (1), and “not arm-flat” under (3), all at the same moment. Every ambiguity in the incident record is a consequence of this.

### 2.4 The invariant the system needs but does not have

> **An unproven quantity may add to exposure; it may never reduce it.**

The current ledger is conservative in the wrong direction: a full-request hold for `unknown` makes the *other* leg look matched. The fix is not another special case; it is to separate **confirmed quantity** from **unproven quantity** and define flatness only over confirmed quantities, with open orders tracked separately.

---

## 3. P0 findings — fix before the next armed run

Each finding states the code behaviour, a concrete failure sequence, the money impact, and a fix. Alternatives and architectural changes follow the fix where the patch is not sufficient.

### P0-1 — An unproven leg can make a pair look flat

**Evidence.** `_detect_exposure` applies every leg and then calls `pair_is_flat(pair, self._held)` with no leg-status input (`service.py:1467-1472`). `_buy_quantity_and_cost` contributes the full request for `pending`, `resting` and `unknown` (`exposure.py:64-84`). If the unproven contribution exactly equals the other leg’s confirmed fill, both residuals are zero. `_detect_exposure` returns `None`; `_execute` never stores a trigger, never starts rung 1, and `_blocked_reason` sees a tradable pair (`service.py:980-983`, `1054`).

**Failure sequence.**

1. Signal pair 1: PM BUY 8 HOME-YES @0.25, HL BUY 8 `#312591` @0.735.
2. PM fills 8 (2.00 USDC). HL times out after transmission → `unknown`, held at 8 (`_ambiguous_leg`, `service.py:432-470`).
3. Ledger PM 8 / HL 8 → `pair_is_flat` true. No `ExposureReport`, no latch, no resolution, no repair.
4. The next signal for pair 1 is admitted. If the same leg fails again, the account is long another 8 PM. The breaker sees zero unmatched exposure.
5. A `resting` PM variant is worse: `_resolve_report` is never called because no latch exists, so `_cancel_stuck_fak` is unreachable and the FAK-that-rested can fill unsupervised, including after a restart.

**Impact.** Silent naked position; repeated entry; breaker blind. This is the highest-severity defect in the repository.

**Fix.**

- Count only **confirmed** quantities (`filled`, `partial`) toward flatness. Keep `pending`/`resting`/`unknown` in a separate `unproven` quantity per instrument.
- A pair is flat only when all residuals over confirmed quantities are zero **and** it has no open order (oid/cloid not terminal) and no unproven quantity above dust.
- Latch any attempt containing an unresolved leg, regardless of arithmetic; publish a `detected/unknown` report.
- Optionally require a successful venue position read corroborating the expected confirmed quantity before unlatching a pair that ever had an unresolved leg.

**Alternative / architecture.** The clean version is a per-pair state machine with `HEDGED` reachable only by a terminal order set or a corroborated position read; see §10.3. This removes the need for provisional arithmetic to participate in flatness at all.

---

### P0-2 — An `unknown` completion buy is certified as a flat hedge

**Evidence.** `_complete` returns its legs to `_repair`; `_repair` applies them with `apply_legs` (`service.py:1646-1662`). `apply_legs` holds an `unknown` buy at its whole request (`exposure.py:75-83`). If that request equals the leg it was meant to level, `_pair_is_flat` is true and the pass publishes `action="completed"`, `status="flat"`, `error=None` (`service.py:1672-1691`). `_record_provisional` is called only from `_detect_exposure` (`service.py:1468`); repair legs never get a provisional entry, are never resolved, and are never cancelled.

**Failure sequence.** PM 8 @0.25 filled, HL 0. Rung 1 completion buys HL 8 @0.735; the HTTP response times out after transmission → `unknown`; the ledger holds 8; the pair is flat; the latch is popped and `_drop_provisional` forgets the only record. If the HL order never filled, the account is naked PM 8 and the pair is immediately tradable. If it rests and fills later, the fill is invisible.

The 17:43:07 log shows the pre-fix version of this exact shape: `exposure_report pair_id=5 action=completed status=flat ... legs=[hyperliquid #312601 buy size=7.225807 status=unknown error=size must be integral]`. Local spec-020 fixes the *local rejection* path (`ExecutionRejection`), but a transport `ExecutionError` on a completion still follows this code path today.

**Fix.**

- Every completion and exit submission is registered as an order (see P0-3) and gets the same provisional/resolve/cancel lifecycle as an entry.
- A completion leg must be terminal and confirmed before it can level a pair. `flat` is forbidden while any completion order is non-terminal.
- Publish `failed`/`unknown` and keep the latch on an ambiguous completion; reconcile by cloid/oid before any further buy or sell.

**Impact.** A repair can manufacture the exact phantom the system was built to prevent. Critical.

---

### P0-3 — An ambiguous unwind does not fence a later completion

**Evidence.** A sell with `unknown` status changes nothing in the ledger (`_apply_sell` returns early, `exposure.py:131-132`) but claims `_exited` once transmitted (`service.py:2159-2160`). The next rung’s `_completion_candidates` checks only the triggering attempt’s legs (`service.py:1963-1973`), not prior exit orders. It therefore treats the over-held leg as still held and buys the missing leg.

**Failure sequence.**

- PM 8 filled, HL 0.
- Rung 1: completion cost 1.03 > 0.98 → refused; unwind sells PM 8 at the bid; the sell response times out → `unknown`; ledger remains PM 8 / HL 0; `_exited` is consumed.
- Rung 2: cost 0.97 < 0.99 → completion buys HL 8 and fills.
- Ledger PM 8 / HL 8 → flat. Real position if the sell filled: PM 0 / HL 8 → **naked HL 8 × 0.735 = 5.88 USDC**, no latch, no breaker, reported flat.

**Impact.** The repair makes the account strictly worse and reports success. Critical.

**Fix.**

- Record an `exit_unknown` fence on the pair. No completion buy while an exit is non-terminal.
- Resolve the exit by order status and position read; if it is terminal and filled, apply the sell and only then allow completion. If it is terminal and not filled, release the fence and allow the next action.
- In the same change, make `_exited` a per-episode, in-flight claim released on a confirmed non-fill (P0-9).

**Alternative.** Do not attempt completion after any exit has been transmitted in the same episode; unwind and completion are mutually exclusive per episode. This is simpler and safer, at the cost of more manual recovery.

---

### P0-4 — Hyperliquid position form: `+<encoding>` reads as zero

**Evidence.** `parse_spot_positions` initializes every requested `#<encoding>` to zero and only overwrites on exact string equality (`hyperliquid/execution.py:540-567`). The exchange's `spotClearinghouseState` returns balances keyed by token name; for outcomes the token name is `+<encoding>` (`docs/hyperliquid/infra/HIP4.md:43-53`, `docs/hyperliquid/info/Spot.md:171-189`). A live read on 2026-11-15 returned:

```json
{"coin": "USDC", "total": "33.14978562", "hold": "0.0", "entryNtl": "0.0"}
{"coin": "+14740", "total": "40.0", "hold": "0.0", "entryNtl": "4.412"}
```

A local probe of the parser returns `{"#14740": 0}` for that body.

**Failure sequence.** The account holds 40 outcome contracts; an armed run checks `#14740` (or any configured coin) and reads zero; `_seed_positions` passes; the bot trades over inventory. The same zero is used by `_holding_proven` in the repair path, so a real `pending`/`resting` holding cannot be proven and its exit is refused.

**Impact.** The arm-flat gate — the one precondition that makes “restart is reconciliation” true — is blind to every Hyperliquid outcome position. Critical and live-confirmed.

**Fix.**

- Normalize both forms to the numeric encoding and match on that; or query `outcomeMeta`/`spotMeta` once and match on the token index.
- If the body contains a nonzero balance whose coin encoding is in the requested set but whose string form is unexpected, **raise** rather than return zero.
- Add an arm-time log of the raw coin form and a live test against a known position.

**Alternative.** Read the `spotState` WebSocket user channel and reconcile balances/fills continuously, rather than relying on a point-in-time arm read.

---

### P0-5 — Fees are absent from the edge, the basis and the ladder

**Evidence.** No fee field exists in `OrderResult`, `_leg_cash_flow`, `_cost_basis`, the detector or `completion_cost`. The detector fires on `Σ(weight × ask) < target − edge` (`arb/service.py:132-135`) with `target=1.0`, `edge=0.02` → 0.98. The live Polymarket position data from the account confirms the scale: `entry_fees_usdc` **0.07728** on a 2.2399 USDC entry (3.45 %), and **0.07068** on a 3.72 USDC entry (1.9 %). Spec 020 itself records “fees remain unmodelled; a pair can complete at a blended 0.99 and still lose money” (`spec/020:224-225`).

**Failure sequence.** A clean pair at 0.98 × 8 has a gross edge of 0.16 USDC; the PM fee alone is ~0.08, and HL fees/slippage are additive. Rung 2 at 0.99 is ~break-even after the PM fee; rung 3 at 1.00 is a guaranteed loss before any slippage. The system calls this an arbitrage and will happily execute the losing rungs.

**Impact.** Systematic negative expected value disguised as a rescue; the P&L attribution shows “flat” pairs and never shows the fee bleed.

**Fix.**

- Read the Polymarket fee schedule (Gamma/CLOB) and the Hyperliquid outcome fee; carry `fee_usdc` on every fill.
- Detector threshold: `Σ ask < 1 − fee_estimate − edge − slippage_buffer`.
- `_cost_basis`: `cash + fee`; `completion_cost`: include fees of the missing leg and the expected exit.
- Ladder: top rung at `1 − fee − margin`, not 1.00; default rungs should not permit a guaranteed loss.
- Exposure report: realized PnL including fees.

**Alternative.** Until fees are read automatically, hard-code the observed PM fee rate (per-share or per-notional, by price band) and a conservative HL buffer; require the operator to update it with each venue schedule change.

---

### P0-6 — `leg_notional_target` is a floor, not a cap; one attempt can send $30–$490

**Evidence.** `size = ceil(leg_notional_target / cheapest_ask)` on the pair’s coarsest step (`plan.py:381-385`). The target aims at the **cheapest** leg; the expensive leg can be arbitrarily larger. `max_size` is 500 contracts in every real TOML; there is no `max_pair_notional`, `max_run_notional`, or per-instrument USD cap. `spec/012` explicitly lists “explicit total pair-notional caps” as out of scope.

**Log evidence.**

| run | pair | legs | size | expensive leg | total notional | exposure if cheap leg fills |
|---|---|---|---:|---:|---:|---:|
| 21:01:26 | 10 | HL `#294780` 0.87137 + PM 0.07 | 29 | $25.27 | $27.30 | $25.27 if HL fills |
| 21:02:06 | 9 | PM 0.91 + HL `#294781` 0.06025 | 34 | $30.94 | $32.99 | **$30.94** (PM pending) |
| 17:43:04 | 5 | PM 0.32 + HL `#312601` 0.65102 | 7 | $4.56 | $6.80 | $2.24 / $4.56 |
| 17:43:05 | 1 | PM 0.38 + HL 0.54759 | 6 | $3.29 | $5.57 | $2.28 / $3.29 |

At `max_size=500`, a pair with a 0.01 leg and a 0.97 leg would send ~$196 on the cheap leg and ~$485 on the expensive leg. The balance gate is the only cap; at a seeded $20 it truncates, but at $500 it does not.

**Impact.** The “$2 trade” is a multi-hundred-dollar directional position when one leg fails. The tail is 1–2 orders of magnitude larger than the clean edge.

**Fix.**

- Add `max_pair_notional` and `max_run_notional` in `[risk]` or `[execution]`; size = `min(ceil(target / cheapest), max_size, max_pair_notional / Σ price)`.
- Add a per-instrument USD position cap independent of venue balance.
- Log the requested and approved notional per leg at plan time; skip the whole attempt if the cap is exceeded.
- Consider sizing on the **most expensive** leg or on the pair’s total notional, not just the cheapest leg.

**Alternative.** Make `leg_notional_target` a true total-pair budget and allocate it across legs by weight; this changes the signal’s economic meaning and should be a config decision, not a silent change.

---

### P0-7 — Cross-venue pairs are basis trades, not arbitrage, with no runtime identity check

**Evidence.** The real configs contain 12 pairs: 6 cross-venue and 6 same-venue, over 6 tokens. `_validate_leg` checks only that a leg is in the configured subscription list (`script/arb_exec/config.py:540-552`). Nothing checks that the two legs are complementary outcomes. The match card stores token ids, venue, kickoff and metadata URLs, not the question or resolution rules (`script/arb_config/models.py:181-197`). A swapped home/away leg makes “PM HOME YES + HL AWAY NO” pay 2 if home wins and 0 if away wins; the detector sees a cheap sum and fires.

Same-venue YES+NO is a genuine (fee-thin) arbitrage because the pair can be held to a $1 payout. Cross-venue is a bet that two issuers resolve the same event identically. There is no on-chain or contractual link between Polymarket and Hyperliquid resolution.

**Impact.** Catastrophic if the mapping is wrong or the resolutions diverge; bounded only by balance. The human-reviewed card is the only guard, and it is git-ignored (`PAPERCUTS.md:95`), so a fresh clone cannot audit it.

**Fix.**

- Arm-time identity assertion: fetch each market’s question/resolution source and each HL outcome’s metadata; assert the outcome identity and complement; store the result hash in the config.
- Require a human confirmation of the pair mapping and resolution source per fixture; log it at arm.
- Until that exists, run **same-venue pairs only** at size. The same-venue pairs are the ones with a mechanical $1 payout.
- For cross-venue, require a materially larger edge (e.g. 5–10 cents) to compensate for resolution risk, and treat it as a separate strategy with its own limits.

**Alternative.** A formal “outcome-equivalence class” model (spec 015 deferred item) that maps both venues’ tokens to one real-world outcome and refuses pairs whose resolution rules differ.

---

### P0-8 — Shared instruments across sibling pairs break the per-pair risk unit

**Evidence.** Every token appears in two of the 12 pairs (e.g. PM `201635…` in pairs 9 and 11; PM `100104…` in pairs 10 and 11; HL `#294780` in pairs 10 and 12). The ledger is keyed `(pair_id, asset_id)`, the breaker dedupes by `max` per `(venue, asset)` (`exposure.py:478-504`), `_exited` is per `(venue, asset)` for the whole run (`service.py:728`, `2160`), and `_holding_proven` reads the account-wide position (`service.py:2257-2281`).

Three consequences:

1. **Under-counted aggregate.** Two pairs each holding 8 of the same naked token are counted once at 8, not 16. With four sibling pairs, the breaker can trip at 25 % of the intended money.
2. **Wrong-pair sell.** Pair A’s pending leg is “proven” by 8 shares actually held by pair B; pair A sells 8 and drains pair B’s hedge. Pair B’s exit is then refused because `_exited` is already claimed.
3. **Blocked repair.** Pair 10’s rung 3 can be refused with “an exit was already submitted this run” because a sibling pair already sold that instrument — even though pair 10 never sold anything.

**Log evidence.** At 17:43:06 the service reconciled 8.0 PM held against pair 1’s unresolved leg; those 8 were the operator’s manual hedge from the 17:10 incident, not the service’s fill. The service then attempted to sell 6 of them. It did not fill, but the sequence is exactly the “sell the operator’s hedge” hazard. At 21:01:31 pair 10 exhausted with “an exit was already submitted this run” after its own rung-2 sell failed to fill.

**Impact.** The breaker is not a real aggregate; one pair can consume another’s exit; a manual hedge can be sold. This is the deferred “outcome equivalence” item, but it is now a live safety issue because the configs use 12 sibling pairs.

**Fix.**

- Move the ledger to **one account position per instrument** (`venue, asset`) plus a hedge graph that says which positions are complementary outcomes. The pair is a view, not the owner of inventory.
- At minimum, aggregate by **summing** residual quantities per instrument before valuing, not by taking `max`.
- Serialize exits per instrument with an in-flight lock, and attribute the exit to the account position; do not use a run-wide `_exited` ban.
- Make `_holding_proven` require the exact quantity attributable to this pair, or a trade/oid match, not merely a nonzero account read.

**Alternative.** Disable sibling-pair trading: one active pair per instrument at a time. This is a one-line lock and removes most of the cross-pair contamination until the account-level model exists.

---

### P0-9 — One unfilled IOC exit burns the only exit for the instrument

**Evidence.** `_unwind` claims `_exited` when `_place` returns `transmitted=True`, which includes an `unknown` or an IOC that returned `error`/zero fill (`service.py:2153-2160`). `_exit_refusal` refuses any later attempt for the same instrument (`service.py:2208-2212`). The spec’s “one exit per instrument per run” is intended to prevent a double sell, but it also prevents the only sell from being retried after a confirmed non-fill.

**Log evidence.**

- `21:01:29` pair 10 rung 2: completion cost 1.06666 > 0.99 → “unwinding the over-held leg instead”. A sell was submitted.
- `21:01:31` pair 10 rung 3: “an exit was already submitted this run, residual 29 left latched”. The 29 PM shares remained unhedged; the pair exhausted.
- `17:43:05` pair 5: the same “an exit was already submitted this run” after rung 1’s unwind; the pair exhausted.
- `17:43:09` pair 1: the same shape; the operator had to flatten manually.

The market moved back inside the edge minutes later (spec 017’s 13:18 example), but the run could not act.

**Impact.** A single unfilled IOC converts a repairable residual into a manual flatten, and the terminal report does not include the earlier sell leg (`legs=[]`), so the operator cannot even see what was attempted.

**Fix.**

- Claim the exit per **episode**, not per run: a synchronous in-flight guard prevents a concurrent double sell; release it when the sell is terminal and confirmed not to have filled.
- If the sell is `unknown`, fence further exits until resolved (P0-3); if it is a confirmed zero fill, allow the next rung to retry at the refreshed bid.
- Include the earlier exit leg in the terminal `ExposureReport` or publish a separate report for it.
- Keep a per-instrument lock for concurrency; do not use a lifetime ban.

**Alternative.** One sell per instrument per episode, with a second bounded attempt only after a position read proves the residual is still held. This is the “residual continuation” deferred item.

---

### P0-10 — Shutdown loses the exposure reports that matter most

**Evidence.** `run_all` cancels every `run()` task, gathers them, and only then calls `shutdown()` in reverse order (`src/core/service.py:133-138`). `ArbExecutionService.shutdown` awaits in-flight attempts so an ambiguous submission can still publish (`service.py:882-906`). By then the parquet and Telegram pump tasks are dead. `ParquetSink.shutdown` flushes only `self._buffers`; it never drains `self._queue` (`parquet/service.py:330-343`). Telegram `shutdown` only closes the client (`telegram/service.py:134-136`).

**Failure sequence.** Ctrl-C while one leg fills and the other is in flight. The runner cancels the feeds, detector, sink and Telegram; `exec.shutdown` waits for the attempt, resolves the second leg as `unknown`, and publishes `ExecutionReport` + `ExposureReport`. Both events are appended to dead queues. The process exits; no parquet row, no Telegram alert.

**Impact.** The one report an operator needs after an interrupted attempt is the one most likely to be lost.

**Fix.**

- Two-phase stop: stop producers; await execution in-flight; drain every consumer queue into its sink; flush parquet; close Telegram; exit.
- Add `async def drain()` to `Service`; call it after producers stop and before sink shutdown.
- Make `ParquetSink.shutdown` drain its queue, and Telegram `shutdown` send queued critical messages with a bounded deadline.
- Alternatively write an append-only audit record synchronously in `_publish` before the bus fan-out.

**Alternative.** A durable outbox/journal for `ExecutionReport` and `ExposureReport`, replayed by the sink on startup. This also fixes the crash-loss case.

---

### P0-11 — `--arm` does not verify that alerts can be delivered

**Evidence.** `_telegram_available` only imports the credentials module and checks non-empty values (`script/arb_exec/__main__.py:457-474`); `_arm_run` uses it as the gate (`:702-704`). The sink is best-effort: only 429 is retried, all other HTTP/network failures are logged through a rate-limited warning and dropped (`telegram/service.py:161-186`). A wrong bot token, revoked token, wrong chat id, 401/403/500/502, or a network outage passes the gate.

**Failure sequence.** The operator rotates the bot token but not `.env`. `--arm` starts. The first partial fill leaves a naked HL position. Telegram returns 401; one warning is logged; no message reaches the operator. There is no second channel.

**Impact.** The only real-time unhedged-exposure channel can be dead for the whole run.

**Fix.**

- Before constructing any venue client, send a nonce message through the real `TelegramService`; require HTTP 2xx **and** `{"ok": true}`.
- Fail `--arm` if the probe fails; log the `message_id`.
- Retry 5xx and network errors with bounded backoff; count drops.
- Add a secondary paging path (webhook/email/SMS) for `ExposureReport(action in {"detected","halted","failed"})`.
- Make `--test-alert` a precondition for `--arm`.

**Alternative.** A local watchdog that reads the parquet/audit heartbeat and pages independently of the trading process.

---

### P0-12 — Secrets are exposed on the workstation

**Evidence.**

- `/workspace/repos/poly-arb/ssh` is mode `644`, untracked, and contains `ssh root@185.18.222.245` plus `pw: <redacted>`. A `git add -A` would commit it; it is not in `.gitignore`.
- `/workspace/repos/poly-arb/.env` is mode `644` and contains `DOSAI_PK` (the Polymarket signing key) and the Telegram credentials. It is git-ignored, but it is readable by every local user and by any process on the workstation.
- The production host has the same keys in `.env` mode `600`; the host is reachable with the root password in the repo file.

**Impact.** A compromised workstation or a mistaken commit is a total loss of both venue accounts, independent of every trading guard.

**Fix.** Remove the `ssh` file, rotate the host root password, switch to key-only SSH, move `.env` to a secret manager or at least mode `600` outside the repo, use a dedicated hot wallet with only working capital, enable withdrawal allowlists/2FA, and add a pre-commit secret scan.

**Alternative.** A hardware wallet or a remote signer for the Polymarket key; an agent wallet with limited balance for Hyperliquid.

---

### P0-13 — Polymarket accepted-order parsing can invert a real fill into a definitive `error`

**Evidence.** `parse_order_response` requires `success is True`, `error_msg == ""`, a non-empty `orderID`, and a recognized status (`polymarket/execution.py:637-646`). The OpenAPI schema marks `errorMsg` as optional and “empty on success” (`docs/polymarket/orders/PostNewOrder.md:283-286`); a success body that omits it is parsed as `None`, fails the `== ""` test, and is returned as `status="error", error="order rejected"`. The parser does not distinguish an explicit rejection from an unrecognized success shape.

**Failure sequence.** A PM FAK buy matches, but the response omits `errorMsg` (or carries a warning string). The client returns `error`; the executor applies no PM holding. The HL leg fills. The completion veto only covers `pending`/`resting`/`unknown`, not `error`, so the repair path is allowed to act on a pair that is actually fully filled — it may sell the HL leg or buy the opposite side. The real PM shares sit unhedged.

**Impact.** The exact “phantom” class of 2026-11-14, sign reversed: a real fill becomes no fill, and the repair spends money against a false ledger. Critical and conditional only on a schema-permitted response shape.

**Fix.** Classify as a rejection only on positive evidence: `success is False`, a non-empty `errorMsg`, or a documented reject status. Treat `errorMsg in (None, "")` as empty. If `success is True` but `orderID`/`status` are missing or unrecognized, raise `ExecutionError` (ambiguous), never return `error`. Validate `orderID` with `validate_oid` at parse time; log a hash of the raw body for forensics.

**Alternative.** Pass the raw body through to the service and let a single order-state reducer decide; do not have the adapter collapse multiple response shapes into `error`.

---

### P0-14 — Polymarket `MATCHED`/terminal with missing or zero `size_matched` clears a hold

**Evidence.** `parse_order_status` reads `matched = _order_decimal(data, "size_matched")` (`polymarket/execution.py:719-741`); `_order_decimal` returns `None` for a missing, empty, or non-string field (`:763-781`). A `MATCHED` body with `size_matched: "0"` or the field omitted returns `status="filled", filled_size=0/None`. A terminal `CANCELED` with a missing `size_matched` returns `status="error"`, which also releases the whole provisional hold.

**Failure sequence.** Polling `/data/order` between `LIVE` and `MATCHED` returns a zero/missing matched size. `_leg_status` downgrades 0 to `partial`; the service pops the provisional hold and applies zero (`service.py:1429-1439`); `_detect_exposure` can see the pair flat while the PM shares exist. The executor may report `completed/flat` with a naked leg, or sell the other side.

**Impact.** Understated/cleared holding; direct exposure. `size_matched` is documented as required for a matched order; a malformed read must not be a zero fill.

**Fix.** Treat `MATCHED` with `size_matched` absent or ≤0 as malformed/non-terminal: raise `ExecutionError` (leave the leg unresolved) or return `resting`; never a zero `filled`. For terminal statuses, a missing `size_matched` is a read failure, not zero. Require a decimal string and reject negatives. Add a sanity bound against `original_size`/signed shares and log any excess.

---

### P0-15 — Config cannot prove that two legs are complements, and `target` is unbounded above

**Evidence.** `LegConfig` has only `venue`/`asset`/`weight` (`script/arb_exec/config.py:148-153`); `_validate_pair` checks leg count, duplicates, positive numbers and `min_size <= max_size` (`:555-614`). `target` is validated only as positive (`:579`); `_parse_positive` has no upper bound. The detector then uses `cost < target − edge` (`arb/service.py:135`).

**Failure sequence (identity).** A pair `HOME WIN YES` + `DRAW YES` has asks 0.45 and 0.30 → cost 0.75 < 0.98, so it fires. If the away team wins, both legs pay 0 and the entire outlay is lost; this is a directional three-way bet, not an arbitrage. A wrong token in a hand-edited config is enough.

**Failure sequence (target).** `--target 2.0` (or a TOML typo) validates. The detector fires whenever cost < 1.98, including cost 1.90; for a binary YES/NO pair with a $1 payout, that is a guaranteed 0.90 loss per unit. No gate catches it.

**Impact.** A single wrong token or target turns the strategy into a guaranteed-loss machine while every validator says “valid.”

**Fix.** Extend `LegConfig` with `event_id`, `outcome_id`, `side`, `resolution_source`; validate each pair as exact complements or an exhaustive/disjoint set. For binary complements, require `target == 1.0` and `edge < target`. Reject `target > 1.0` for binary pairs. Store a signed digest of the reviewed card in the TOML and require it to match at arm.

**Alternative.** Generate the TOML only from a signed card and refuse `--arm` unless the card file and digest are present and match; this is weaker than schema-level identity but much cheaper to retrofit.

---

### P0-16 — Polymarket FAK is a USDC market order, not the equal share quantity the planner assumes

**Evidence.** `plan_signal` derives one share quantity and prices every leg at the detected top ask (`plan.py:383-388`); `build_signed_order` selects `compute_market_order_amounts` for FAK (`polymarket/execution.py:410-413`). The market-order rule signs a **USDC** maker amount and derives shares from the actual fill. Spec 020 records a 7-share request that filled as **7.225807** shares for 2.24 USDC at 0.30999. The Hyperliquid leg is an IOC limit in contracts and fills exactly 7.

**Failure sequence.** Plan 7 at 0.32; PM fills 7.225807, HL fills 7; the extra 0.225807 PM shares are naked. If the event loses, that residual is a total loss. The top-size gate does not bound the PM FAK because the signed USDC order can walk deeper levels.

**Impact.** Inexact hedge on every pair with a PM leg; the stated `total_notional` and payout are wrong; the “top-of-book only” claim is false for the PM leg.

**Fix.** Submit the PM order as a size-denominated limit at the detected ask (or a FAK limit built from share amounts), not a USDC market amount. If market orders remain, submit the HL leg only after the PM fill and size it from `filled_size`; record the actual fill and residual immediately.

**Alternative.** Restrict v1 to same-venue pairs where both sides are size-denominated, or use a two-phase PM-first, HL-from-actual-fill execution with a hard timeout and cancel.

---

## 4. P1 findings — fix before increasing size

### P1-1 — A stale balance refresh can overwrite a newer local cash adjustment

**Evidence.** `_apply_cash` adjusts `ledger[venue] = balance − flow` synchronously, then awaits `_refresh_venue`, which unconditionally assigns the venue's answer (`service.py:2555-2605`, `2492-2527`). The maintenance loop does the same concurrently (`service.py:2698-2716`). `_LedgerBalance` has no read timestamp or version (`service.py:223-230`); `_ledger_lock` protects only the gate's check-and-reserve.

**Failure sequence.** Balance 20; attempt A and B each reserve 10 (both pass); both fill. A adjusts 20→10 and starts a read; B adjusts 10→0 and starts a read. If A's read reflects a pre-B snapshot and returns after B's, it writes 10 (or 20) over B's 0. The next attempt sees 10 available and overdraws; the venue rejects the expensive leg while the cheap leg fills — the exact one-sided fill the gate exists to prevent.

**Fix.** Stamp every ledger estimate with a sequence number and every read with the sequence it was issued at; only adopt a read newer than the last applied flow. Serialize refresh and adjust per venue, or re-read once after all in-flight attempts for a venue settle.

**Alternative.** A single async ledger actor; all reads and writes go through its mailbox. This also removes the need for `_ledger_lock` special cases.

---

### P1-2 — A provisional hold is released in full after part of it was sold

**Evidence.** `_consume_provisional` releases the *recorded* `(size, cost)` and re-applies the terminal leg (`service.py:1416-1438`). `_unwind` may sell from a still-`pending` leg when `_holding_proven` obtains a nonzero position read (`service.py:2201-2207`), and nothing reduces the provisional entry by the quantity sold. `release_hold` removes the full recorded quantity regardless of intervening sells (`exposure.py:169-197`).

**Failure sequence.** PM pending 8 (provisional 8 @0.32 = 2.56), HL fills 6. Resolution read fails; a position read shows 8 → sell 2 PM; it fills. Ledger PM 8→6, basis 2.56→1.92. Next pass resolution returns `filled 8`: release 8 from 6 → the key is popped; apply 8 at 2.56 → PM is **8 again**. The 2 sold shares are resurrected; a later completion buys 2 HL and reports flat while the real account is 6 PM / 8 HL.

**Fix.** Track provisional *remaining* quantity and reduce it on any sell against the same key; or forbid selling a leg with a live provisional until it is terminal. `_consume_provisional` should reconcile to the ledger delta, not replay a full release.

**Alternative.** Do not allow any exit on an unproven holding. Wait for resolution; this loses time but removes the race.

---

### P1-3 — The breaker can halt on a phantom, never auto-clears, and can print a false reason

**Evidence.** `_trip_breaker` runs only after an attempt is applied (`service.py:968-979`, `1486-1521`); it is in-memory and clears only on a restart whose arm read is flat. It counts `unknown` holds at full request and dust residuals. `_breaker_reason` recomputes the current aggregate on every blocked signal (`service.py:1049-1050`), so after a repair reduces exposure it can print `unmatched exposure 0 >= 20`.

**Log evidence.** At 21:02:06 the breaker tripped at 32.97; at 21:02:13 pair 9’s 30.94 phantom was cleared by absence (`completed/flat`). Pair 10’s real residual was only 2.03, but the breaker stayed tripped until the operator stopped the run. A harmless delayed order halted all trading for the rest of the session.

**Fix.**

- Store the trip total and timestamp; report “tripped at 25 USDC at T; current 0” rather than recomputing the inequality.
- Auto-clear only after a successful venue position read proves the aggregate below a low-water threshold for a sustained window; or require an explicit operator `--resume` with a fresh read.
- Exclude dust-flat pairs from the aggregate; do not count a derisible/dust residual.
- Re-check the breaker synchronously immediately before each `place_order` (see P1-17).

**Alternative.** A two-level breaker: a soft pause that clears on a verified flat read, and a hard latch for large losses that requires restart.

---

### P1-4 — Hyperliquid cancel ambiguity, cloid reuse, no order-status resolve, nonce persistence

**Evidence.**

- `cancelByCloid` on a filled/never-placed order returns `{"error": "Order was never placed, already canceled, or filled."}`; `_parse_cancel_response` maps it to `status="error"` and the docstring says it is “not a failure” (`hyperliquid/execution.py:418-452`, `754-780`). The documented recovery “cancel-by-cloid then re-place” can therefore double a position.
- A caller-supplied cloid is not guarded against reuse; the live probe in `PAPERCUTS.md:38` found a reused cloid opens a **second order** with a new oid, and `cancelByCloid` resolves only the most recent.
- The client implements `CloidCancellable` but **not** `OrderResolvable`; there is no `orderStatus`/`userFills` read for an ambiguous place (`spec/017:131` assumes an IOC resolves synchronously; it does not resolve a transport timeout).
- `_next_nonce` is per-process in memory (`hyperliquid/execution.py:607`, `635-646`); a restart or a second process can reuse a nonce.

**Fix.**

- Implement `resolve_order` over `/info` `orderStatus` by oid/cloid and/or `userFills`; classify `filled`/`partial`/`open`/`absent` before any retry.
- Never reuse a cloid; generate a fresh one and persist `cloid → oid` in the order journal.
- Do not interpret `MissingOrder` as proof of absence; require `orderStatus` or a fill read.
- Persist the last nonce, fsync it, seed `max(now, persisted+1)`, and single-writer the signer.
- Add a live probe for `reduce_only` on outcome sells; if unsupported, stop setting it for outcomes and enforce no-oversell with a position read.

**Impact.** A timed-out fill plus a re-place is a double position; a reused cloid is two live orders, one unreachable by cloid. The current recovery story is unsafe.

---

### P1-5 — `l2Book` snapshots replace a fresher delta-maintained Hyperliquid book

**Evidence.** `_apply_snapshot` unconditionally replaces the whole book with the `l2Book` snapshot (`hyperliquid/book.py:133-170`), regardless of `event.time`. `l2Book` is a periodic snapshot (“pushed on each block that is at least 0.5 s since last push”); the `l2` channel is incremental and fresher. A stale snapshot can resurrect removed levels, regress sizes, and move `Book.timestamp_ms` backwards. Downstream freshness uses `received_ts_ms` (`service.py:1540`), so the stale content looks fresh.

**Log evidence.** 1,746 `drift detected` warnings across the production logs; 1,900 `l2 message with neither snapshot nor delta` warnings; 52 `out-of-range removal` warnings. Examples: `#294770` bids 5 levels differ; `#294781` asks 9 levels differ. The constant drift and dropped `c`-only messages show the book is being reconciled noisily, not verified cleanly.

**Fix.** Track `last_applied_time` per coin; replace only when the snapshot is at least as new as the last applied event, otherwise use it only for drift comparison. Use `Book.timestamp_ms` (venue time) for staleness in addition to `received_ts_ms`. Log a metric, not a warning per snapshot. Treat subscription errors and `c`-only messages as health events.

**Alternative.** Maintain two states (delta book and last snapshot) and alert on divergence; rebuild only on unprime.

---

### P1-6 — HTTP 4xx/connect failures are classified as ambiguous, creating phantoms

**Evidence.** `authenticated_request` raises `ExecutionError` for every non-2xx (`polymarket/auth.py:449-457`); `_post` does the same for every non-200 and every `httpx` error (`hyperliquid/execution.py:675-708`). `_place` maps every non-`ExecutionRejection` to `unknown` and holds the full request (`service.py:2833-2841`). A 400 `invalid amounts`, a 401 auth failure, a 429, a DNS/connect timeout, or a top-level `{"status":"err"}` are definitive refusals; they are held as possible fills.

**Log evidence.** `2026-11-14 17:43:10` pair 3: both legs `unknown oid=-` with `CLOB returned HTTP 400 ... invalid amounts`. No order existed, but both legs were held at 6.46; because the quantities were equal, the pair looked flat and no exposure report was emitted. This is the pre-local-fix version of the bug; local spec-020 prevents that specific local rejection, but a venue 400/401 still takes the `unknown` path today.

**Fix.**

- Split by phase: `ConnectError`, `ConnectTimeout`, `PoolTimeout`, DNS/TLS, HTTP 4xx (including 429) and top-level `err` are **pre-transmission** (`ExecutionRejection`); `ReadTimeout`, `WriteError`, `RemoteProtocolError`, 5xx after send are ambiguous (`ExecutionError`).
- Track whether the POST was actually entered/written.
- Normalize venue error strings to typed reason codes (`insufficient_balance`, `min_notional`, `ioc_cancel`, `invalid_amounts`) in the adapter.

**Impact.** A refusal that never reached the venue becomes a phantom position, latches the pair, and can trip the breaker. Fail-safe in direction, but operationally wrong and can hide real exposure.

---

### P1-7 — Dust write-off can forget an unresolved hold while keeping its phantom quantity

**Evidence.** `_dust_write_off` only requires the valued residual ≤ `max_unmatched_dust_usdc`; it does not require all legs terminal (`service.py:1864-1884`). The flat branch calls `_drop_provisional` (`service.py:1704-1709`), deleting the only record of a pending hold, while `_held` keeps the full phantom. The next arm is exact-zero and refuses, so the pair can neither be repaired nor re-armed without a restart.

**Failure sequence.** PM pending 8 @0.32, HL real 7.93. Residual 0.07 → dust. No completion is built (quantized to zero); the unwind is refused (position read 0); the pair publishes `completed/flat`, drops the provisional, and the live PM order is never resolved or cancelled. If it fills, the fill is invisible; if it never fills, the ledger holds a phantom.

**Fix.** Dust write-off requires every leg terminal and no open order. If an unresolved leg exists, keep the latch/watch and resolve it. When writing off, zero the held quantity or move it to a separate `written_off` bucket so the arm exact-zero rule and the breaker see one truth.

**Alternative.** A `--adopt` path at arm that explicitly accepts a sub-tolerance residual and records it, instead of silently treating it as flat.

---

### P1-8 — Arm checks only the configured assets; the live account is not flat globally

**Evidence.** `_seed_positions` reads only `_venue_assets(venue)` — the configured subscription lists, or the union of configured pairs’ legs (`service.py:817-880`). It does not read the whole account. The live read on 2026-11-15 found two open Polymarket positions (7.2258 Georgia draw YES, 6.0 Leeds No) and 40 Hyperliquid `+14740` contracts, none of which are in the current match’s configured assets. The 21:00 arm logged “0” for all configured assets and armed.

**Impact.** The docstring claim “an armed run starts only from a flat account” is false. Old inventory from a prior match can remain while the bot trades a new one, and the Hyperliquid parser cannot see it at all (P0-4).

**Fix.** Either (a) read the entire account and refuse on any nonzero non-USDC balance, or (b) explicitly adopt/ignore named old positions with an operator command and a recorded valuation. Rename the gate to “every configured instrument is zero” if (b) is the intended contract. Log every nonzero balance the account holds, not just requested assets.

---

### P1-9 — No durable state; restart forgets open orders, latches and exits

**Evidence.** All seven execution ledgers are in memory (`service.py:719-738`). `_exited`, `_cancelled`, `_provisional`, `_latched_trigger`, `_repair_attempts`, `_watching` and `_breaker_tripped` do not survive a restart. `shutdown` closes clients but never cancels open orders (`service.py:882-906`). There is no SIGTERM handler (`src/core/service.py:87-94`); a supervisor `kill` is a hard stop. There is no multi-instance lock.

**Failure sequence.** A process crashes after a Hyperliquid FAK is signed but before the response. The order rests. The operator restarts; `_seed_positions` sees zero (or the form is invisible, P0-4) and arms. The old order fills later; the new run’s ledger never saw it. A second process with the same keys doubles every order because the balance gates are independent.

**Fix.**

- A write-ahead order journal (`INTENT`, `SENT`, `FILLED`, `PARTIAL`, `CANCELED`, `ABSENT`, `UNKNOWN`) with fsync before send and oid/cloid after.
- Startup reconciliation of every non-terminal order by oid/order hash/cloid; refuse to arm while anything is unresolved.
- Periodic position + open-order reconciliation with a grace window; any mismatch above dust opens an incident and trips the breaker.
- SIGTERM/SIGUSR1 graceful stop; a `flock`/lease for single-instance.
- Persist the latch, provisional, `_exited`, `_cancelled`, ladder rung and breaker across restarts.

**Alternative.** A dedicated order-management service (or a small SQLite actor) with one writer; the execution service becomes stateless and reads the episode.

---

### P1-10 — The exit floor uses the blended basis, not the marginal lot

**Evidence.** `entry_price` returns `Σcost / Σqty` across all accumulated lots (`exposure.py:399-423`); `_unwind` floors at that average minus `max_exit_slippage` (`service.py:2130-2132`). After a completed pair accumulates a cheap lot and a new expensive lot, the blended average hides the loss on the marginal residual.

**Failure sequence (spec 020 pair 1).** 14 shares at a 4.28 basis (avg 0.3057) plus 6 at 0.38. The floor for selling the last 6 is 0.2557; a sale at 0.26 loses 0.12/share on the marginal lot — 2.4× the configured 0.05 slippage bound. The floor is not a bound on the sold quantity’s loss.

**Fix.** Value the residual at the marginal lot (FIFO/LIFO-consistent), or floor from `max(blended, last fill)` for the excess. Expose the basis used in the report. For an exit, the relevant loss is the difference between the live bid and the price paid for the shares being sold, not the pair average.

---

### P1-11 — Hyperliquid minimum notional and `reduce_only` are unresolved venue assumptions

**Evidence.** `MIN_NOTIONAL = 1` (`hyperliquid/execution.py:64`) contradicts the docs’ `$10` (`docs/hyperliquid/orders/Errors.md:10-11`, `Exchange.md:84`) and spec 010, while spec 015 uses `$1`. The exit gate uses the same constant (`service.py:2139-2145`). Every exit sets `reduce_only=True` (`service.py:2157`), but HIP-4 outcomes are spot-like; there is no evidence the venue honors `reduceOnly` for outcomes (`docs/hyperliquid/infra/HIP4.md:27`).

**Impact.** A small exit may be transmitted and rejected, leaving the residual latched; if `reduce_only` is rejected, **no automated exit can execute**.

**Fix.** Live-probe both: a 1-lot outcome buy/sell with and without `reduce_only`, and an order just below/above $10. Record the result in the config and docs. Use one constant from the probe; do not maintain two contradictory numbers.

---

### P1-12 — Entry pricing is stale by the time the IOC reaches the venue

**Evidence.** The planner prices every leg at the signal’s detected top ask (`plan.py:386-388`). `max_signal_age_ms = 1000` (`unl_prt_den.toml:18`); the logs show signal-to-report latencies near or above 1 s, and book updates every ~100 ms. The 17:43 pair 1 signal at `detected_ts=1794678183540` produced its report at `17:43:05.035`; the HL leg asked 0.54759 while the signal had priced 0.38. Every entry attempt in the logs had at least one leg fail with “Order could not immediately match against any resting orders”.

**Failure sequence.** One leg fills at the stale touch; the other bounces because the touch moved. The repair ladder also prices on the touch (`spec/017` records four consecutive `IocCancel` repairs). The result is a one-sided position on almost every attempt.

**Fix.**

- Reduce `max_signal_age_ms` to something consistent with the book rate (100–250 ms), and re-check the signal age and live book immediately before each `place_order`.
- Add an entry price cushion (cross the spread by 1–2 ticks) or use a marketable limit with a bounded slippage. The cushion is the single highest-value economic fix; it was deferred in spec 017.
- Consider placing the illiquid/expensive leg first and only hedging after a confirmed fill, or both IOC/FOK with a pre-trade atomicity plan (no cross-venue atomicity exists).
- Measure the bounce rate per venue and per size; if it is above a threshold, refuse to trade.

**Alternative.** A maker-first strategy on the cheap leg, with a taker hedge only after the maker fills; different risk profile and latency requirements.

---

### P1-13 — Parquet durability, partitioning and schema drift

**Evidence.**

- `ExposureReport` has no `detected_ts_ms`; `_STAMP_FIELDS` is `("timestamp_ms","time","timestamp","detected_ts_ms")` (`parquet/service.py:56`). Every exposure row is written to `bucket=1970-01-01T00-00/asset_id=` (`parquet/service.py:138-162`). Confirmed in the production dataset: 7 files under the 1970 bucket.
- `_write_parquet` writes directly to the final path, with no temp file, fsync, or atomic rename (`parquet/service.py:195-206`). A crash leaves a truncated `part-*.parquet` that the next run treats as valid.
- Part numbers are seeded by a per-process directory scan (`parquet/service.py:397-416`); two processes (ingest and arb_exec, or two arb_exec runs) overwrite each other’s `part-000001`.
- Schema is derived from the current model with no schema version or manifest (`parquet/service.py:261-269`); adding a field makes old parts under the same bucket incompatible.
- `--test-alert` writes synthetic rows into `data/` (`script/arb_exec/__main__.py:847-850`), polluting the audit trail.

**Fix.** Add `trigger_detected_ts_ms`/`started_ts_ms` to the stamp chain; use a `partition_ts_ms` field per report model. Write `.tmp` + fsync + `os.replace` + directory fsync; verify parts on startup. Run-scope the output (`run_id=`) or use `O_EXCL`. Add `schema_version` and `run_id` columns. Send `--test-alert` output to a temp directory or tag it. Add regression tests for the partition path and write failure.

**Impact.** The audit trail can be unreadable or missing exactly after the crash it is meant to document; exposure reports are outside the time-partitioned dataset.

---

### P1-14 — Logging is a latency source and the logs are not a clean audit trail

**Evidence.** The production host has **1.3 GB** of `logs/arb_exec` in ~24 hours (148 files, rotated at 10 MB). The logs contain 1,746 `drift detected`, 1,900 dropped `l2` messages, 52 out-of-range removals, and per-event INFO/DEBUG book lines. `setup_logging` uses a synchronous loguru file sink with no `enqueue`, no JSON, no run id, no host/PID/config path (`src/common/logs.py:15-31`). The hot path calls `logger.info` for every HL book update (`hyperliquid/book.py:241-252`) and every PM event (`polymarket/feed.py:213-234`).

**Impact.** Synchronous file I/O blocks the event loop, contributing to the 0.5–1.5 s signal-to-order latency and the IOC bounce. The volume makes incident reconstruction slow and can rotate away the relevant window. Test runs have written synthetic “ARMED mainnet” lines into the production log directory (`logs/arb_exec/2026-11-11_10-43-13.log`), so the log is not a clean record.

**Fix.** `enqueue=True` for the file sink; move per-event book/price-change logs to DEBUG or a sampled counter; add `run_id`/host/PID/config hash/git SHA; use JSON for the file sink; separate test logs from live logs; keep stderr at INFO. Add a `logger.exception` in every broad `except`.

---

### P1-15 — Feed death and subscription failure are invisible

**Evidence.** Both feeds reconnect forever inside `run()`; `run_all` only reacts when a `run()` task exits (`src/core/service.py:122-132`). A feed that stays connected but receives no data, or one rejected subscription, never trips fail-fast. Subscription acks are not tracked (`polymarket/feed.py:91-96`, `hyperliquid/feed.py:142-155`); a `channel:"error"` is warned and ignored (`hyperliquid/feed.py:300-317`). The detector explicitly does not judge staleness (`arb/service.py:1-9`). The production logs contain 25 Polymarket “timed out during opening handshake” disconnects and 2 Hyperliquid reconnects in the sampled window.

**Impact.** A stale Polymarket book can be priced against a moving Hyperliquid book; the planner’s leg-age gate stops most entries, but the process looks healthy and no one is paged. If the age limit is loosened, a stale entry can pass.

**Fix.** Track `last_message_ts_ms`/`last_book_ts_ms` per instrument; publish a `FeedHealth` heartbeat; a watchdog that fails/pages when an instrument is older than a threshold or reconnect count exceeds a limit; verify subscription acks and treat an error for a subscribed coin as fatal/reconnect. Add per-instrument last-book age to startup and periodic status.

---

### P1-16 — An unhandled execution-task exception produces no report; shutdown exceptions skip cleanup

**Evidence.** `_dispatch` creates `_execute` tasks (`service.py:908-924`); `_execute` has a `try/finally` but no `except` (`service.py:966-981`). An exception in `_detect_exposure`, `_publish`, `_repair` or a helper leaves a task that is only inspected in `shutdown` (`service.py:891-897`), where `not task.done()` filters out finished-with-exception tasks. `run_all` calls `await service.shutdown()` with no per-service `try/except` (`src/core/service.py:133-138`); one failure skips the remaining services, including the sink’s final flush, and masks the original error.

**Fix.** Wrap `_execute` in a fail-closed handler that publishes an `ExecutionReport(status="unknown", error=...)` and an `ExposureReport`; add a done-callback that logs unretrieved exceptions immediately. In `run_all`, run each `shutdown()` independently, log failures, and always flush the sink last.

---

### P1-17 — The breaker is post-hoc and is not re-checked before submission

**Evidence.** `_blocked_reason` is called only at the start of `_execute` (`service.py:946-949`); the balance gate and venue round trip follow. An in-flight attempt can place after a sibling trips the breaker. The breaker also does not count realized losses, fees, completed positions or locked capital; it counts only unmatched inventory (`service.py:985-991`). A tripped breaker does not stop a repair completion (`_repair` bypasses `_blocked_reason`).

**Impact.** “Halted” is not a hard stop; a repair can add notional while halted; a run can bleed fees on many “flat” repairs and never trip.

**Fix.** Re-read `_breaker_tripped` synchronously immediately before each `place_order`; abort and publish a skip. Add `max_run_notional`, `max_daily_loss`, and a fee-adjusted PnL counter. Decide explicitly whether repairs are exempt; if yes, cap their total spend too.

---

### P1-18 — No kill switch, flatten tool or runbook

**Evidence.** The only stop is Ctrl-C (`ensure_sigint`, `src/core/service.py:87-94`); there is no `--cancel-all`, `--flatten`, `--hedge`, control file or Telegram command. The operator manually hedged both the 2026-11-07 and 2026-11-14 incidents (`spec/017:7-11`, `spec/019:32-36`). `COMMANDS.md` has prototype place/cancel examples, not an incident runbook.

**Impact.** Recovery is UI guesswork under time pressure. A manual hedge is a transaction with none of the automated grid/price-floor/reporting guards, and it can be sold by the service on the next repair (P0-8).

**Fix.** A `--flatten`/`--hedge` command that reuses the grid, price floor, minimum and reporting checks and appends to the order journal; a `--cancel-all` for journaled open orders; SIGTERM/SIGUSR1; a control file/socket; a one-page runbook with exact commands and evidence to collect.

---

### P1-19 — Test coverage misses the failure modes that matter; test output pollutes production

**Evidence.** There are ~218 tests, including 104 in `tests/test_arb_exec.py`; many cover planner/exposure/balance happy paths. None cover: bus backpressure, sink queue drain on shutdown, `ExposureReport` partition path, disk-full/partial write, Telegram 401/500/drop, feed reconnect/ack failure, restart with an open order, or multi-instance. `tests/test_arb_exec.py` has a helper that notes `main` calls `setup_logging` and writes under `logs/`; the production logs contain synthetic fixture lines. The repository policy says “Do not implement any testing” (`AGENTS.md:71-73`) while the specs require a test suite; the policy and the code disagree.

**Fix.** Add fault-injection tests for the infrastructure paths listed above; make `--test-alert` use a temp data directory; separate test logs from live logs; resolve the policy contradiction (the “no tests” rule should be “no tests that cost tokens unless they protect a live-money failure mode”).

---

### P1-20 — Analytics and operational tooling cannot answer incident questions

**Evidence.** `analytics/__main__.py` builds one fixed chart for a September window at import time, writes to a missing `analytics/charts/` directory, and never reads `execution_report`/`exposure_report` (`analytics/__main__.py:19-22`, `194-279`). There is no metrics registry, health endpoint, heartbeat, or dashboard. `script/info/balances` and `script/info/polymarket` are useful single reads, not a status view.

**Impact.** The operator cannot answer “how much unmatched exposure is open right now?”, “is the feed alive?”, “how many unknown legs today?”, or “what did this incident cost?” without manual log reading.

**Fix.** A `script.info.status` command that prints open exposure, breaker state, last-book ages, open orders, and today’s fills/PnL; metrics counters/gauges for the same; a Prometheus `/metrics` or heartbeat file; a small dashboard over the audit datasets. Make analytics a real CLI with `--since/--until` and an execution/exposure view.

---

### P1-21 — Polymarket 404 “Order not found” is not treated as absent

**Evidence.** `resolve_order` maps only a literal `null` body to `absent` (`polymarket/execution.py:708-709`). A documented `404 Order not found` (`docs/polymarket/orders/GetSingleOrder.md:104-111`) goes through `_raise_for_status` → `ExecutionError` → the service leaves the leg unresolved forever (`polymarket/auth.py:449-457`).

**Impact.** The spec-019 absence rule cannot fire, so a delayed order that the CLOB never recorded strands its pair until a restart; “waiting for the order-status answer” becomes permanent. Same incident class as 2026-11-14, via the other documented miss shape.

**Fix.** Map `404` with the documented body to `OrderResult(status="error", absent=True, error="order record not found")`; keep 5xx/transport as `ExecutionError`. Add tests for 200 `null` and 404.

---

### P1-22 — Polymarket pre-POST failures still raise `ExecutionError`, creating phantom holds

**Evidence.** `place_order` only catches `ExecutionRejection` around `build_order` (`polymarket/execution.py:1265-1271`). Metadata resolution (`:1219-1221`), credential derivation, `PolymarketAuth`, payload serialization and signing all run before the POST and can raise `ExecutionError` or raw exceptions (`:1104-1108`, `:436-441`, `:1271-1282`). `_place` maps every non-`ExecutionRejection` to `unknown` and holds the full request (`service.py:2833-2841`).

**Impact.** A typo in `tick_size`, a malformed fixed metadata entry, or a transient L1 credential failure at first order becomes a phantom `unknown` with no oid to resolve. The pair latches, trips the breaker, and needs a restart. This is the exact defect spec 020’s “transmission boundary is a type” decision was meant to eliminate; the remaining surface is every failure before the POST.

**Fix.** Establish the boundary at `authenticated_request`: wrap every pre-POST step (metadata, credentials, auth, payload, signing) so known local failures become `ExecutionRejection`; only the POST and later may raise `ExecutionError`. Do not catch `CancelledError`. Add explicit rejections for a malformed asset id, unsupported supplied tick, and non-bool `neg_risk`.

---

### P1-23 — Polymarket balance gate ignores allowance

**Evidence.** `available_balance` parses only `balance` from `balance-allowance` (`polymarket/execution.py:1386-1417`); `parse_balance_allowance` already parses the spender→allowance map (`auth.py:221-244`) but the caller discards it. A wallet with sufficient cash but no allowance to the CLOB's spender passes the gate; the POST returns a 400 naming the spender, which P1-22/P1-6 turns into `unknown`.

**Impact.** The gate can send an order the venue will definitively reject; the failure becomes a phantom hold and latch rather than a preflight skip. Spec 011’s known issue #305 is exactly this.

**Fix.** Return balance **and** allowances from a `BalanceQuery` capability; require the spender(s) the market/side needs (collateral exchange, retired neg-risk adapter, CTF for sells) at ≥ the signed amount. Fail the gate, not the order. If a 400 names a spender, surface it as a typed preflight error, not `unknown`.

---

### P1-24 — Polymarket has no precomputed order hash and no persistence

**Evidence.** The oid is learned only from the POST reply (`polymarket/execution.py:1273-1286`); `_signed_orders` is an in-memory dict keyed by that reply oid (`:978`, `:1288-1303`). The signing module already computes the order struct hash for the ERC-7739 trailer (`signing.py:764-795`) but never uses it as a prospective oid.

**Failure sequence.** A POST times out after the bytes left the process. The reply is lost, so there is no oid; the executor records `unknown` with no way to call `/data/order/{oid}` or cancel. The order can fill at any time, including after a restart. `_signed_orders` is also lost on restart, so a pending order’s basis is gone.

**Impact.** The most dangerous residual ambiguity in the adapter: an unhedged, unsupervised fill that cannot be reconciled without a UI search.

**Fix.** Compute the order hash from the signed order before the POST and persist `(hash, signed, pair, submitted_ts)` before sending. On an ambiguous outcome, poll `/data/order/{hash}` and cancel by that id. Verify the hash identity against a live order once (struct hash vs full EIP-712 digest) before relying on it. Persist a small order journal.

---

### P1-25 — Polymarket metadata is static; `tick_size_change` is dropped and `neg_risk` is never re-validated

**Evidence.** `WireEvent` excludes the venue’s `tick_size_change` event (`polymarket/models.py:86`); the feed decodes it as `IgnoredEvent` and logs at debug (`polymarket/feed.py:190-193`). `_metadata_cache` has no TTL (`polymarket/execution.py:976`, `1078-1136`); refresh happens only after a price/size grid rejection (`:1138-1186`). A wrong `neg_risk` produces an “invalid signature” rejection, which is not a grid rejection and is never refreshed. The strategy’s planning metadata (`service.py:711`, `2341`, `2376`) is a separate static copy and never updates.

**Impact.** A market that re-ticks near the extremes rejects locally, refreshes the client cache, but the next signal from the strategy still uses the stale config tick. A `neg_risk` mismatch makes every order fail ambiguously and latches the pair.

**Fix.** Add `tick_size_change` to the wire union and publish it; update both the client cache and the strategy’s planning metadata. Add an arm-time `/book` cross-check that refuses a config whose tick/`neg_risk` disagrees with the venue. A background TTL refresh is compatible with the no-read-on-order-path rule.

---

### P1-26 — Polymarket `open_positions` zero conflates flat with dust and archived holdings

**Evidence.** The Data API defaults to a 0.1-share dust floor and excludes archived markets (`polymarket/positions.py:94-148`; `docs/.../ListPositions.md:350-365`). `open_positions` maps omission to `Decimal(0)` (`execution.py:1419-1454`). Spec 019 uses a successful zero read as one of the two witnesses that clear a delayed/absent order, and `_seed_positions` uses it for the arm-flat gate.

**Impact.** A sub-0.1 or archived holding reads zero; absence + zero can clear a real position and unlatch the pair. The spec’s risk note bounds dust at “under a cent” but does not bound an archived resolved position.

**Fix.** Pass `include_archived=true` and `filter_amount=0` for the evidence read, or use the signed per-token `/balance-allowance` read, which has no dust floor and is authoritative for the exact token. If the Data API is kept, a zero is “no evidence” for archived/dust, not proof of flat; require a second authoritative witness before clearing.

---

### P1-27 — Polymarket book state has no hash/gap validation and no PONG deadline

**Evidence.** `_apply_book` replaces the book unconditionally (`polymarket/book.py:93-105`); `_apply_price_change` applies deltas with no check against the venue’s `hash` (`:107-125`; the hash is present in `MarketChannel.md:331-346,483-490`). `_decode_events` drops a malformed batch item and only warns (`feed.py:195-211`); a dropped delta leaves the book wrong until reconnect. `_ping_loop` sends `PING` every 10 s but never requires a `PONG` (`feed.py:98-102`).

**Impact.** A fresh-but-wrong book can price entries and exits; a half-open connection can look alive while the book ages. The executor’s `exit_book_max_age_ms` protects the exit path but not the entry/repair price.

**Fix.** Compare the new snapshot’s `hash`/timestamp to the maintained state; on a mismatch or decode failure, mark the book stale and force a reconnect/resubscribe. Add a crossed-book (`bid < ask`) and price-bound check. Track the last PONG/message time and reconnect after ~2 missed intervals.

---

### P1-28 — Config has no machine-readable fixture identity, expiry or one-to-one card binding

**Evidence.** `ArbExecConfig` has no `event_id`, `kickoff`, `generated_at`, `card_digest` or `schema_version` (`script/arb_exec/config.py:169-177`); the kickoff exists only as a comment in the TOMLs (`epl_lee_tot.toml:4-6`). `--arm` never asks whether the match started/finished (`__main__.py:1053-1077`). Three of four real TOMLs (`slv_v_che`, `unl_geo_hun`, `unl_prt_den`) have **no match card** under `script/arb_config/matches/`, so their tokens/coins/outcomes cannot be checked against a reviewed source. Only `epl_lee_tot` has a card, and it matches exactly. `pair_fixtures` is not one-to-one and `--yes` accepts automatic name matches without review (`outcomes.py:264-300`, `review.py:284-291`, `arb_config/__main__.py:156-160`).

**Impact.** An expired config, a stale market, or the same HL contest matched to two Gamma fixtures can be armed. The “match card is the source of truth” claim is false for 3/4 of the real configs.

**Fix.** Emit `[fixture] event_id`, `kickoff`, `generated_at`, `card_digest`, `schema_version`; `resolve` rejects missing/expired data; `--arm` refuses after `kickoff − safety_margin`. Commit the card with the TOML. Enforce a one-to-one fixture↔contest assignment and require kickoff proximity; remove `--yes` for live cards or make it require an exact unique match.

---

### P1-29 — Config cross-field checks and pre-arm gates are too weak

**Evidence.**

- `target` is positive-only; `--target 2.0` validates (P0-15).
- `weight > 0` is accepted by config, but the planner requires exactly 1 (`config.py:551`, `plan.py:233`); a non-unit config arms and then skips every signal.
- `cooldown_ms = 0` is accepted (`config.py:589-593`), enabling fire storms on a flickering book.
- `max_unmatched_dust_usdc >= max_unmatched_usdc` is accepted; `max_exit_slippage >= 1.0` is accepted; `repair_costs` entries above 1.0 are accepted (`config.py:694-740`). A 1.50 rung completes a $1 payout at a guaranteed loss; a 1.0 slippage floor accepts any bid.
- `_arm_polymarket` only **warns** when the wallet is the signing EOA (`__main__.py:578-579`), while the warning itself says a Deposit Wallet rejects every such order. An EOA-signed armed run produces one-sided HL fills on every pair.
- The arm banner says “no retry, no cancel, no sell and no compensating order is ever issued” (`__main__.py:650-655`), while `_repair`/`_unwind` do exactly those things.

**Impact.** Configurations that look valid either never trade, trade at a guaranteed loss, or arm an execution path that cannot hedge.

**Fix.** Require unit weights for `arb_exec`; `target == 1.0` for binary complements; `edge < target`; `cooldown_ms >= 1000` for arm; `dust < breaker`; `0 <= slippage < 1`; every repair cost `<= 1.0`; hard-refuse the EOA signature type for `--arm` unless an explicit `--allow-eoa-wallet` override is confirmed. Replace the banner with the real repair/exit semantics.

---

### P1-30 — Top-of-book depth is not reserved across pairs that share an asset

**Evidence.** Each pair independently checks the same top-level size (`arb/service.py:120-136`, `plan.py:322-341`); the asset→pair index is used only for evaluation (`arb/service.py:57-63`). Per-pair in-flight is exclusive (`service.py:908-924`), but nothing reserves depth across pairs. In the real 12-pair set, a token appears in two pairs; four pairs can fire on one dislocation and each see the same 10 shares.

**Impact.** Partial fills and one-sided exposure at exactly the moment multiple pairs fire. The balance gate serializes cash but not depth.

**Fix.** Maintain a per-asset depth reservation at the service level: before submitting a plan, atomically subtract each leg’s size from that asset’s available top size and release on settle. Or serialize all attempts that share an asset through a per-asset lock.

---

### P1-31 — Polymarket 3-decimal price cap blocks 0.0025/0.0001 tick markets

**Evidence.** `_validate_price` rejects any price with more than 3 decimal places (`polymarket/execution.py:296-311`) before `validate_price_on_tick_grid`; the supported table includes 0.0025 and 0.0001 (both 4 dp) (`signing.py:199-206`, `348-379`). The config accepts those ticks (`script/arb_exec/config.py:452-472`). Every order on such a market is locally rejected.

**Impact.** Silent no-trade on a supported tick; a market that re-ticks to 0.0001 stops trading entirely.

**Fix.** Remove the fixed 3 dp cap; let `validate_price_on_tick_grid` enforce the tick’s own decimal count and the `[0,1]` range. Add tests for 0.0025/0.0001.

---

### P1-32 — Polymarket FAK SELL can receive less than the requested limit

**Evidence.** `compute_market_order_amounts` floors the USDC collateral to 2 dp for both sides (`signing.py:455-463`). For a SELL, `takerAmount` is the minimum USDC the seller will accept; flooring it sets the implied price below the requested limit. Example: 6.46 shares @ 0.317 → 2.04782 floored to 2.04 → implied 0.31579. Spec 020 requires “a sell never receives less” (`spec/020:161-169,240`).

**Impact.** Up to just under 1 cent USDC per FAK sell, i.e. ~0.15 cents/share; small but a real floor violation on exits.

**Fix.** For a SELL, floor the share count so `shares × price` is on the 2 dp grid, or round the taker amount up and reduce shares if exactness is required. Add an invariant test: `taker/shares >= price` for SELL and `maker/taker <= price` for BUY.

---

### P1-33 — Additional Polymarket adapter gaps

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| PM-14 | No sanity bound on venue-reported fill size | `execution.py:859-866`, `719-741` | Require finite/non-negative and ≤ a price-improvement bound above signed shares; raise on violation. |
| PM-15 | Unrecognized future status strands the leg forever | `execution.py:742` | Allow-list plus a monitored terminal fallback; alert, do not latch silently. |
| PM-16 | `/book` `min_order_size` is ignored | `execution.py:483-501` | Carry it in `MarketMetadata`; reject below the market minimum or route to dust. |
| PM-17 | Any non-EOA wallet is assumed signature type 3 | `execution.py:341-358` | Verify Deposit Wallet interface at arm; support/refuse proxy/Safe explicitly. |
| PM-18 | No positions page cap; `data: null` hard-fails | `positions.py:94-148`, `63-91` | Cap pages (e.g. 20); distinguish a documented miss from unreadable data. |
| PM-21 | Signed-order cache FIFO can evict a pending order's basis | `execution.py:1301-1303` | Evict only terminal/aged entries; use a TTL cache. |
| PM-22 | `preload_metadata`/`_refresh_market_metadata` update outside the per-asset lock | `execution.py:1018-1020`, `1167-1186` | Take the per-asset lock or replace the cache atomically under one lock. |
| PM-23 | POST `orderID` is not validated as a CLOB order hash | `execution.py:634-647` | Call `validate_oid` at parse; raise `ExecutionError` if invalid. |
| PM-24 | Cancel's local refusal is `ExecutionError`, so `_cancelled` is not released | `execution.py:1326-1329`; `service.py:1192-1201` | Raise `ExecutionRejection` for local cancel validation. |
| PM-25 | POST lacks `Content-Type: application/json` | `auth.py:435-443` | Add the header; HMAC is over the body, so this is safe. |
| PM-26 | `parse_collateral_balance` is dead code | `execution.py:504-527` | Consolidate with `_usdc_from_base_units`. |

---

### P1-34 — A skipped attempt may never re-fire while the arb is still true

**Evidence.** After a fire, the detector disarms the pair; re-arm requires the condition to become **false** and the cooldown to elapse (`arb/service.py:154-176`). If the execution attempt is skipped for a transient reason (balance gate, stale other leg, `max_size`, top size), the detector has no feedback. The opportunity can persist for minutes while the pair stays disarmed. The execution service’s per-pair in-flight guard can also cause the next fire to be skipped as “already has an execution in flight.”

**Impact.** Missed trades; a live demo can systematically miss the best episode. No direct loss, but the operator sees one skip and no retry.

**Fix.** Publish an attempt outcome back to the detector (or let the execution service own re-arm); allow re-fire every cooldown while the condition is true, with the execution service’s in-flight/latch as the duplicate guard. Add a per-pair fire-rate limiter independent of the condition latch.

---

### P1-35 — The planner trusts the signal’s economics and never re-checks the arb condition

**Evidence.** `plan_signal` checks legs, unit weights, target >= $1, freshness, positive asks, max size and top size, but never verifies `signal.cost < signal.target − signal.edge`, `signal.target == pair.target`, `signal.edge == pair.edge`, or `signal.size >= pair.min_size` (`plan.py:344-385`). A malformed, replayed or synthetic signal can be planned into a losing order.

**Impact.** Defense-in-depth gap. The detector would not produce such a signal, but the bus has no authenticity check and the planner is a public API. A test or replay publisher can submit a losing pair.

**Fix.** Recompute `cost` from the signal legs and pair weights; require `cost < pair.target − pair.edge`, `signal.target == pair.target`, `signal.edge == pair.edge`, and `signal.size >= pair.min_size`. Treat the planner as an independent validator, not a formatter.

---

## 5. P2 findings and function-level correctness

These do not by themselves create a naked position, but they degrade accounting, recovery or operator trust.

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| P2-1 | `_report_value` can raise on a non-finite/huge Decimal | `service.py:254-275` | Catch `InvalidOperation`; publish the raw value or an error report, never lose the report. |
| P2-2 | Published PM `avg_price` is quantized to the tick (2 dp) while the ledger uses the exact quotient | `service.py:2322-2349` | Publish at 6 dp; use tick precision only for display. |
| P2-3 | `PositionKey` omits venue | `exposure.py:29-30` | Include venue, or assert per-pair `asset_id` uniqueness. |
| P2-4 | `completed_ts_ms` is stamped before resolution polling adds up to 0.75 s | `service.py:2752` | Stamp after `_resolve_report`. |
| P2-5 | `_exhaustion_error` `proven` is asset-agnostic; “flatten pair N” may not name the asset/quantity | `service.py:1786-1820` | Include the owner `(venue, asset, quantity)` in the terminal text. |
| P2-6 | `_attempt_status` is blind to quantity equality; it is only a report field, but it feeds the exposure status | `service.py:316-338` | Keep the report status, but never use it for flatness. Add `unproven`/`verified_flat` statuses. |
| P2-7 | `_exit_status` never returns `error` | `service.py:1544-1562` | Use it for a terminal error state. |
| P2-8 | `_exited`/`_cancelled` are run-wide instrument bans, not per episode | `service.py:728-729` | Per-episode claim with an in-flight guard. |
| P2-9 | `exposure_before` can carry a prior dust value after a dust-flat pass | `service.py:1466`, `1664` | Zero `_pair_exposure` on flat; separate `written_off` value. |
| P2-10 | `_dust_write_off` returns None for a zero-valued nonzero residual, leaving a pair neither flat nor repairable | `exposure.py:321-322`, `service.py:1880` | Treat nonzero residual with zero value as unflat and require a basis. |
| P2-11 | `pair_is_flat` with tolerance returns false when a residual leg has no basis | `exposure.py:281-326` | This is safe; document it and log the reason. |
| P2-12 | `_log_report`/`format_report`/`format_exposure` omit the cloid | `service.py:563-590`, `__main__.py:321-374` | Print `cloid=` whenever present; it is the recovery handle for `unknown`. |
| P2-13 | `_cancel_witnesses` only includes trigger legs, so a repair-leg cancel is invisible | `service.py:1237-1258` | Include all cancelled order legs in the terminal report. |
| P2-14 | `_drop_provisional` logs nothing when discarding an entry | `service.py:1440-1447` | Log pair/asset/quantity at debug; this is the moment the run stops distinguishing phantom from fill. |
| P2-15 | A `filled` reply with `filled_size=None` falls back to the requested size in the ledger | `service.py:294-313`, `exposure.py:64-74` | Treat a missing fill size on a `filled` leg as unproven, not as a full fill. |
| P2-16 | `_refresh_market_metadata` updates the cache without a lock | `polymarket/execution.py:1167-1186` | Use the per-asset metadata lock already present. |
| P2-17 | `build_signed_order` catches only `ExecutionError`; a raw `ValueError` from a helper would be ambiguous | `polymarket/execution.py:403-417` | Catch `(ExecutionError, ValueError, ArithmeticError)` and raise `ExecutionRejection`; verify each helper’s exception type. |
| P2-18 | `_validate_price` allows 0 | `polymarket/execution.py:296-311` | The service requires >0; enforce >0 at the adapter too. |
| P2-19 | `_transport` first-use race can create/leak a second `httpx.AsyncClient` | `polymarket/execution.py:1022-1030`; `hyperliquid/execution.py:625-633` | Create the client in `__aenter__` or guard with a lock. |
| P2-20 | `_telegram_available` caches the module import; env changes are invisible until restart | `__main__.py:457-474` | Read credentials at service construction; expose recheck. |
| P2-21 | `--test-alert` writes synthetic rows into production `data/` | `__main__.py:847-850` | Write to `data/_test/<ts>/` or tag `is_test`. |
| P2-22 | `flush_rows` is not validated; `bucket_s < 60` collapses labels | `parquet/service.py:104-119`, `249-256` | Validate `flush_rows >= 1`; encode seconds or reject non-minute buckets. |
| P2-23 | Completed write tasks and counters are retained forever | `parquet/service.py:280-281`, `397-416` | Prune done tasks/counters. |
| P2-24 | Bus uses exact-type matching, no dead-letter/unsubscribe | `core/bus.py:13-25` | Add dead-letter counter, unsubscribe, and a typed contract test. |
| P2-25 | `Book` is mutable and published by reference | `common/models.py:25-41` | Freeze it or copy on publish. |
| P2-26 | Telegram truncates at 4096 Python chars (UTF-16 units in the API) | `telegram/service.py:34`, `149-153` | Count UTF-16 units; split rather than truncate. |
| P2-27 | Telegram token is embedded in the URL and can appear in exception reprs | `telegram/service.py:28`, `161-162` | Log a redacted URL/status; `diagnose=False` for the file sink. |
| P2-28 | `run_all` returns success when a service exits normally; no shutdown timeout | `core/service.py:122-140` | Treat normal exit as an error; add per-service timeouts. |
| P2-29 | `_report_value`/sink `_quantize` silently round; nested Decimal can null on overflow | `parquet/schema.py:45-59` | Compare quantized to original; log/reject changes; widen precision. |
| P2-30 | `hl_asset_id` accepts invalid side digits (`#312593`) and underscore ints (`#1_0`) | `hyperliquid/execution.py:102-119` | Enforce `encoding % 10 in (0,1)`; reject underscores. |
| P2-31 | `_parse_order_response` can raise raw `KeyError`/`TypeError`; floats become inexact Decimals | `hyperliquid/execution.py:400-415` | Wrap status extraction; `Decimal(str(raw))`; validate oid. |
| P2-32 | `direction`/`order_type` are not validated in Hyperliquid conversion | `hyperliquid/execution.py:286-287` | Reject non-`buy`/`sell` and non-`limit` before signing. |
| P2-33 | `order_status` maps unknown per-order statuses to ambiguous | `hyperliquid/execution.py:413-415` | Map `canceled`/`waitingForFill` explicitly. |
| P2-34 | `_parse_cancel_response` conflates filled/absent | `hyperliquid/execution.py:418-452` | Use `orderStatus` before any re-place. |
| P2-35 | Deltas apply to an unprimed Hyperliquid book | `hyperliquid/book.py:125-131`, `183-218` | Drop deltas until a snapshot primes the coin. |
| P2-36 | No crossed-book check | `hyperliquid/book.py:168-169` | Warn/latch if `best_bid >= best_ask`. |
| P2-37 | `Book` claims “full order book”; HL is top-20 | `common/models.py`, `docs/.../subscriptions.md:46` | Document the depth cap; do not assume full depth. |
| P2-38 | `analytics` runs on import and uses a fixed September window | `analytics/__main__.py:19-22`, `194-279` | Add `main()`/CLI; default to data range; create output dir. |
| P2-39 | `script/ingest/config.load_config` does not catch `UnicodeDecodeError` | `script/ingest/config.py:58-78` | Catch it with `OSError`. |
| P2-40 | `_address_to_bytes` does not accept `0X` or validate length | `hyperliquid/signing.py:55-64` | Validate/normalize; dead path for v1. |
| P2-41 | `min_size` is a detector filter, not an order floor; the planner can order below it | `config.py:580`, `plan.py:383` | Enforce `size >= min_size` at plan time or rename it `min_top_size`. |
| P2-42 | `--validate` ignores an invalid `--pair` and omits `[risk]` from its output | `__main__.py:1058-1065`, `241-285` | Still call `_select_pairs`; log the full `ResolvedRisk`. |
| P2-43 | `--test-alert` can pass with a skipped report | `__main__.py:847-916` | Assert the synthetic report status is `planned`; size it within `max_size`. |
| P2-44 | Sink CLI args accept 0/negative values | `__main__.py:1002-1019` | Validate positive; reject a zero bucket/interval. |
| P2-45 | Detector and exec config validators diverge | `script/arb/config.py:222-381` vs `script/arb_exec/config.py:368-552` | Share the validation helpers; canonicalize PM ids in both. |
| P2-46 | Card validation does not check Hyperliquid coin format/uniqueness or the `10*outcome+side` relation | `script/arb_config/models.py:248-274` | Validate coins as a set and against the outcome ids. |
| P2-47 | Gamma discovery does not filter by `gameStartTime` | `script/arb_config/gamma.py:477-508` | Reject events whose kickoff is past; log the filter. |
| P2-48 | `_check_top_ask` accepts ask > 1; `_check_top_size` accepts non-finite size | `plan.py:297`, `337` | Require `0 < price <= 1` and finite/positive size; skip otherwise. |
| P2-49 | `_check_legs_match` uses sets, so a duplicate signal leg can pass | `plan.py:204-216` | Compare lengths/multisets; reject duplicate `(venue, asset)` legs. |

---

## 6. Function-by-function review

This section records the individual verdict for every function read. To keep it usable, trivial constructors, error subclasses, one-line formatters and pure helpers with no defect are grouped in a single row; every function with a behaviour risk has its own row and a finding reference. “OK” means the function matches its docstring and does not contribute to a finding; “Concern” means the defect is at a caller or in a boundary; “Defect” means the function itself is wrong for a live path.

### 6.1 `src/strategies/arb_exec/service.py`

| Function | Lines | Verdict | Issue / finding |
|---|---:|---|---|
| `BalanceSeedError`, `ExposureSeedError`, `ExposureNotFlatError` | 207-220 | OK | — |
| `_LedgerBalance` | 223-230 | Concern | No read timestamp/version (P1-1). |
| `_now_ms`, `_text` | 233-251 | OK | — |
| `_report_value` | 254-275 | Concern | `quantize` can raise on non-finite/huge values (P2-1). |
| `_oid_text` | 278-291 | OK | — |
| `_leg_status` | 294-313 | Concern | `filled` with `filled_size=None` is treated as a full fill (P2-15). |
| `_attempt_status` | 316-338 | Concern | Pair status ignores the unproven/confirmed distinction; feeds P0-1. |
| `_attempt_error` | 341-355 | OK | — |
| `_leg_report`, `_leg_reports` | 358-390 | OK | — |
| `_submitted_leg` | 393-429 | OK | — |
| `_ambiguous_leg` | 432-470 | Defect | Creates an unowned hold; no oid, no provisional, no resolve (P0-1). |
| `_rejected_leg` | 473-509 | OK | — |
| `_leg_cash_flow` | 512-544 | Concern | Charges pending/unknown buys and never credits a proven non-fill (P1-13). |
| `_insufficient_evidence` | 547-560 | OK | Hyperliquid spot marker missing (HL-19). |
| `_log_report`, `_exposure_status`, `_log_exposure` | 563-630 | OK | Cloid omitted from the log (P2-12). |
| `ArbExecutionService.__init__` | 669-738 | OK | — |
| `run` | 740-777 | Concern | Does not inspect `_inflight` failures; children continue until shutdown (P1-16). |
| `_book_loop` | 779-791 | OK | — |
| `_seed_ledger` | 793-815 | OK | — |
| `_venue_assets` | 817-838 | OK | — |
| `_seed_positions` | 840-880 | Defect | Checks only configured assets and the HL parser is blind to `+` coin names (P0-4, P1-8). |
| `shutdown` | 882-906 | Defect | Sinks are already cancelled when it publishes the final reports (P0-10); filters out done-with-exception tasks (P1-16). |
| `_dispatch` | 908-924 | OK | — |
| `_execute` | 926-983 | Defect | Latch/repair registered only after `_settle` (P1-15); no fail-closed handler (P1-16). |
| `_aggregate_exposure` | 985-991 | Defect | `max` per instrument undercounts additive sibling holdings (P0-8). |
| `_breaker_reason` | 993-1006 | Concern | Recomputes the current total; can print `0 >= 20` (P1-3). |
| `_pair_latch_reason` | 1008-1028 | OK | — |
| `_blocked_reason` | 1030-1056 | Concern | Breaker checked only at dispatch (P1-17); not aware of `_inflight` (P2). |
| `_resolve_report` | 1058-1086 | Defect | Only the stored trigger is resolved; repair legs never are (P0-2). |
| `_resolve_leg` | 1088-1144 | Concern | Absent/terminal/LIVE handled; `unknown` has no path (P0-1). |
| `_cancel_stuck_fak` | 1146-1235 | Concern | Only trigger legs are reachable; repair-leg LIVE orders are never cancelled (P0-2). |
| `_cancel_witnesses` | 1237-1258 | Concern | Repair-leg cancels are invisible in the report (P2-13). |
| `_absent_leg` | 1260-1362 | OK | Correct two-witness rule; relies on a zero position read that can be archived/dust (P1-26). |
| `_read_order` | 1364-1401 | OK | — |
| `_record_provisional` | 1403-1414 | Defect | Only called from `_detect_exposure`; one slot per pair+asset; no entry for `unknown` (P0-1/P0-2). |
| `_consume_provisional` | 1416-1438 | Defect | Replays the full hold after a partial sell, resurrecting sold quantity (P1-2). |
| `_drop_provisional` | 1440-1447 | Defect | Forgets an unresolved hold while keeping its phantom quantity (P1-7). |
| `_detect_exposure` | 1449-1484 | Defect | Exact quantity equality; ignores leg status (P0-1) and dust tolerance (P1-7). |
| `_trip_breaker` | 1486-1521 | Concern | Post-hoc; trips on dust; only called from `_execute` (P1-3/P1-17). |
| `_fresh_book` | 1523-1542 | OK | Uses arrival time only; stale snapshot can look fresh (HL-06). |
| `_exit_status` | 1544-1562 | OK | Never returns `error`; low. |
| `_repair` | 1564-1717 | Defect | Unknown completion certified flat (P0-2); ambiguous exit followed by completion (P0-3); dust drops provisional (P1-7); no max_size cap (P1-10). |
| `_watch` | 1719-1784 | Concern | Resolution can resurrect a sold partial hold (P1-2); reports `before=0` after clearing. |
| `_exhaustion_error` | 1786-1820 | Concern | `proven` is asset-agnostic; text may not name the holding (P2-5). |
| `_pair_size_step` | 1822-1846 | OK | — |
| `_pair_is_flat` | 1848-1862 | OK | Used for trading, not detection (P1-7). |
| `_dust_write_off` | 1864-1884 | Defect | Does not require terminal legs (P1-7); zero-valued nonzero residual is neither flat nor written off (P2-10). |
| `_log_dust_write_off` | 1886-1908 | OK | — |
| `_completion_candidates` | 1910-2016 | Concern | Vetoes unresolved trigger legs; no `max_size`/budget cap (P1-10); only trigger basis. |
| `_complete` | 2018-2064 | Defect | Cash applied before the fill reaches `_held` (P1-11); unknown legs never provisional (P0-2). |
| `_unwind` | 2066-2167 | Defect | Check-then-act `_exited` across awaits (P0-8/P0-9); sells a phantom proven account-wide (P0-8). |
| `_exit_refusal` | 2169-2224 | Defect | One-exit check is not atomic with submission (P0-9). |
| `_holding_proven` | 2226-2281 | Defect | Account-wide read can prove a sibling's or the operator's manual position (P0-8). |
| `_publish_exposure` | 2283-2301 | OK | — |
| `_report_leg` | 2303-2320 | OK | — |
| `_report_avg_price` | 2322-2349 | Concern | Published average diverges from the ledger basis (P2-2). |
| `_plan` | 2351-2376 | OK | — |
| `_client` | 2378-2398 | OK | — |
| `_venue_requirements` | 2400-2416 | OK | — |
| `_reserved` | 2418-2430 | OK | — |
| `_balance_gate` | 2432-2478 | OK | Correct check-and-reserve; fee-blind (P0-5). |
| `_release_reservation` | 2480-2490 | OK | — |
| `_refresh_venue` | 2492-2527 | Defect | Unordered overwrite of newer local adjustments (P1-1). |
| `_settle` | 2529-2553 | Concern | A raise prevents the fast-path repair from registering (P1-15). |
| `_apply_cash` | 2555-2605 | Concern | Venue snapshot can clobber a concurrent adjustment (P1-1); provisional charges never credited (P1-13). |
| `_start_repair_loop` | 2607-2623 | OK | — |
| `_repair_loop` | 2625-2666 | OK | Per-pair serialization is correct. |
| `_start_maintenance` | 2668-2686 | OK | — |
| `_stop_loop` | 2688-2696 | OK | — |
| `_maintenance_loop` | 2698-2716 | Concern | Concurrent with settle refreshes (P1-1). |
| `_attempt` | 2718-2758 | Concern | An unexpected raise loses the report and ledger update (P1-16). |
| `_submit` | 2760-2782 | OK | — |
| `_place` | 2784-2842 | OK | The `ExecutionRejection`/`ExecutionError` split is right; the adapters misclassify pre-POST failures (P1-22). |
| `_skipped`, `_planned`, `_publish` | 2844-2911 | OK | — |

### 6.2 `src/strategies/arb_exec/exposure.py`

| Function | Lines | Verdict | Issue / finding |
|---|---:|---|---|
| `_buy_quantity_and_cost` | 49-84 | Concern | An unresolved leg is held at full request; a `partial` with no `filled_size` falls back to the requested size. |
| `_apply_buy` | 87-109 | OK | Accumulates. |
| `_apply_sell` | 112-146 | Concern | Caps at held; an oversell is invisible (P0-8). |
| `provisional_hold` | 149-166 | OK | — |
| `release_hold` | 169-197 | Defect | Removes the full recorded quantity regardless of intervening sells (P1-2). |
| `apply_legs` | 200-224 | OK | No idempotency key; exactly-once relies on caller memory. |
| `apply_report` | 227-246 | OK | — |
| `pair_quantities` | 249-259 | Concern | Key omits venue (P2-3). |
| `pair_residuals` | 262-278 | OK | — |
| `pair_is_flat` | 281-326 | Defect (by caller) | Correct arithmetic, but the caller uses it without status (P0-1); exact/dust definitions differ (P1-7). |
| `missing_quantities` | 329-354 | OK | — |
| `completion_cost` | 357-396 | Concern | A zero basis prices a held leg at 0; fee-blind (P0-5). |
| `entry_price` | 399-423 | Concern | Blended average used as the exit floor (P1-10). |
| `leg_exposures` | 426-452 | OK | — |
| `pair_exposure` | 455-475 | OK | — |
| `aggregate_exposure` | 478-504 | Defect | `max` dedupe undercounts additive sibling holdings (P0-8). |
| `exposure_owner` | 507-531 | OK | — |

### 6.3 `src/strategies/arb_exec/plan.py` and the detector

| Function | Lines | Verdict | Issue / finding |
|---|---:|---|---|
| `PlannedLeg`, `ExecutionPlan` | 51-79 | OK | Plan carries total notional but nothing enforces a cap (P0-6). |
| `_leg_key`, `_size_step`, `_common_size_step` | 82-151 | OK | Power-of-ten step assumption currently holds. |
| `_ceil_to_step` | 154-190 | OK (arithmetic) | Rounds up; increases capital and one-sided exposure (P0-6). |
| `_check_legs_match` | 193-216 | Concern | Set comparison ignores duplicate signal legs (CFG-30). |
| `_check_unit_weights` | 219-237 | OK | Rejects only at plan time; config accepts non-unit weights (P1-29). |
| `_check_target` | 240-254 | Concern | No upper bound; no tie to payout (P0-15). |
| `_check_freshness` | 257-285 | Defect | Arrival stamps only; ignores exchange `timestamp_ms` and cross-leg dispersion (P1-12/CFG-06). |
| `_check_top_ask` | 288-298 | Concern | No `price <= 1` or size sanity (CFG-29). |
| `_check_max_size` | 301-319 | OK | Share cap, not notional (P0-6). |
| `_check_top_size` | 322-341 | Concern | Not a bound for PM FAK; no cross-pair depth reservation (P0-16/P1-30). |
| `plan_signal` | 344-396 | Concern | Trusts signal economics; no fee/condition re-check (CFG-20). |
| `_now_ms` (detector) | 30-36 | Concern | Wall clock for cooldown/freshness; clock steps move both. |
| `ArbDetectService.__init__` | 46-63 | OK | — |
| `run` | 65-72 | OK | — |
| `_handle_book` | 74-86 | OK | — |
| `_evaluate` | 88-152 | Defect | No cross-leg age check, fee, depth reservation or price sanity (P0-5/P1-12/P1-30). |
| `_arm_if_due` | 154-176 | Concern | Requires the condition to go false; a skipped attempt may never re-fire (CFG-18). |
| `_fire` | 178-223 | OK | — |

### 6.4 Polymarket adapter

| Function | Lines | Verdict | Issue / finding |
|---|---:|---|---|
| `MarketMetadata`, `FixedMetadata`, `SignedOrder`, `PmExecutionConfig` | 156-199 | OK | — |
| `validate_asset_id` | 202-223 | OK | — |
| `validate_oid` | 226-247 | OK | — |
| `_is_grid_rejection` | 250-264 | Concern | Prefix match also catches a range error and triggers a pointless `/book` read. |
| `_validate_size` | 267-293 | OK | — |
| `_validate_price` | 296-311 | Defect | Hard 3 dp cap blocks 4 dp tick markets (P1-31). |
| `resolve_tif` | 314-338 | OK | — |
| `resolve_signature_type` | 341-358 | Concern | Any non-EOA wallet is assumed type 3 (P1-33/PM-17). |
| `build_signed_order` | 361-441 | Concern | `sign_order` is outside the `ExecutionError→ExecutionRejection` conversion (P1-22). |
| `build_order_payload` | 444-480 | OK | — |
| `parse_market_metadata` | 483-501 | Concern | Ignores `min_order_size`; no asset cross-check (P1-33/PM-16). |
| `parse_collateral_balance` | 504-527 | OK | Dead code; consolidate (PM-26). |
| `_usdc_from_base_units` | 530-547 | OK | — |
| `_normalize_fixed_metadata` | 550-598 | OK | — |
| `parse_order_response` | 601-667 | Defect | Missing optional `errorMsg` becomes a definitive `error` (P0-13). |
| `parse_order_status` | 670-742 | Defect | Missing/zero `size_matched` clears a hold (P0-14); future status strands. |
| `_resolved_basis` | 745-760 | OK | — |
| `_order_decimal` | 763-781 | Concern | Conflates absent/malformed; string-only (P0-14). |
| `build_cancel_payload`, `parse_cancel_response` | 784-825 | OK | Empty 200 is brittle. |
| `_parse_tick_size`, `_require_supported_tick` | 828-856 | OK | — |
| `_filled_size` | 859-866 | Concern | No finite/negative/upper bound (P1-33/PM-14). |
| `_signed_cash`, `_signed_shares`, `_basis_fill` | 869-935 | OK | Correct full-fill basis; partial bound documented. |
| `PolymarketExecutionClient.__init__` | 955-978 | OK | — |
| `__aenter__`, `__aexit__`, `aclose` | 980-994, 1456-1460 | OK | — |
| `preload_metadata` | 996-1020 | Concern | Cache update outside the per-asset locks (PM-22). |
| `_transport` | 1022-1030 | OK | Lazy client; single-loop. |
| `_ensure_credentials` | 1032-1045 | Concern | Concurrent first calls can double-create; wrong timeout. |
| `_fetch_market_metadata` | 1047-1076 | OK | — |
| `_resolve_market_metadata` | 1078-1136 | Defect | Malformed input raises `ExecutionError`, not `ExecutionRejection` (P1-22). |
| `_refresh_market_metadata` | 1138-1186 | Concern | No lock; cannot fix a wrong `neg_risk` (P1-25). |
| `build_order` | 1188-1228 | Defect | Metadata resolution before signing escapes as `ExecutionError` (P1-22). |
| `place_order` | 1230-1286 | Defect | Only `ExecutionRejection` is local; pre-POST errors become phantom `unknown` (P1-22). |
| `_remember_signed` | 1288-1303 | Concern | FIFO can evict a pending order's basis (PM-21). |
| `cancel` | 1305-1340 | Concern | Local refusal is `ExecutionError`, so `_cancelled` is not released (PM-24). |
| `resolve_order` | 1342-1384 | Defect | 404 not mapped to absent (P1-21). |
| `available_balance` | 1386-1417 | Defect | Ignores allowance (P1-23). |
| `open_positions` | 1419-1454 | Defect | Zero conflates flat/dust/archived (P1-26). |

### 6.5 Hyperliquid adapter

| Function | Lines | Verdict | Issue / finding |
|---|---:|---|---|
| `HlLimitType`, `HlOrderType`, `HlOrder` | 74-99 | OK | — |
| `hl_asset_id` | 102-119 | Concern | Accepts invalid side digits/underscores (P2-30). |
| `_decimal_to_wire` | 122-135 | OK | — |
| `_validate_cloid` | 138-158 | OK | — |
| `generate_cloid` | 161-167 | OK | — |
| `validate_oid` | 170-199 | OK | — |
| `_validate_size` | 202-216 | OK | — |
| `_validate_price` | 219-241 | OK | — |
| `convert_order` | 244-293 | Concern | Direction/order_type not validated; min notional wrong (P1-11/P2-32). |
| `order_action` | 296-324 | OK | — |
| `cancel_action` | 327-345 | OK | — |
| `cancel_by_cloid_action` | 348-370 | OK | — |
| `_parse_order_response` | 373-415 | Defect | Raw `KeyError`/`TypeError`; missing `canceled`/`waitingForFill` (P2-31/P2-33). |
| `_parse_cancel_response` | 418-452 | Defect | Conflates filled/absent (P1-4). |
| `parse_spot_available` | 455-502 | OK | Unified-account assumption. |
| `parse_spot_positions` | 505-568 | Defect | Matches `#`, venue returns `+` (P0-4). |
| `HlExecutionConfig` | 571-580 | OK | — |
| `__init__` | 597-607 | OK | — |
| `__aenter__`, `__aexit__` | 609-623 | OK | — |
| `_transport` | 625-633 | OK | First-use race. |
| `_next_nonce` | 635-646 | Concern | Per-process only (P1-9/HL-09). |
| `_sign_and_post` | 648-673 | OK | Mainnet hardcoded. |
| `_post` | 675-708 | Defect | All non-200/connect errors ambiguous (P1-6). |
| `place_order` | 710-730 | OK | Inherits. |
| `cancel` | 732-752 | Concern | Local validation raises ambiguous type (PM-24 equivalent). |
| `cancel_by_cloid` | 754-780 | Defect | Overclaims “proves existence” (P1-4). |
| `available_balance` | 782-802 | OK | — |
| `open_positions` | 804-829 | Defect | Inherits P0-4. |
| `aclose` | 831-835 | OK | — |

### 6.6 Execution client, grid and models

| Function | Lines | Verdict | Issue |
|---|---:|---|---|
| `ExecutionError`, `ExecutionRejection` | `client.py:33-69` | OK | Types are right; adapters misuse the boundary. |
| `ExecutionClient` protocol | `client.py:72-165` | OK | — |
| `CloidCancellable`, `OrderResolvable` | `client.py:167-230` | OK | HL does not implement `OrderResolvable` (P1-4). |
| `size_step`, `price_decimals`, `coarsest_step` | `grid.py:48-125` | OK | Power-of-ten assumption. |
| `floor_to_step`, `ceil_to_step`, `_round_to_step` | `grid.py:141-205` | OK | — |
| `quantize_buy`, `quantize_sell` | `grid.py:208-247` | OK | Matches spec 020. |
| `OrderResult`, `StandardOrder`, `CancelResult`, `Direction` | `models.py` | OK | No fee field (P0-5). |

### 6.7 Config, CLI and generator

| Function / type | Lines | Verdict | Issue |
|---|---:|---|---|
| `ExecutionConfig`, `ArbDefaults`, `RiskConfig` | `script/arb_exec/config.py:96-124` | OK (decode) | — |
| `LegConfig`, `PairConfig`, `ArbExecConfig` | :148-177 | Defect | No event/outcome/side identity, kickoff, card digest or schema version (P0-15/P1-28). |
| `load_config`, `_parse_decimal`, `_parse_positive`, `_parse_non_negative`, `_parse_integer` | :232-334 | OK | Numeric parsing is strict. |
| `_parse_repair_costs` | :337-365 | Concern | Allows >1.0 (P1-29). |
| `_normalize_asset_id`, `_validate_assets`, `_validate_coins` | :368-449 | OK | — |
| `_parse_tick_size`, `_validate_markets` | :452-520 | OK | Frozen metadata not live-verified (P1-25). |
| `_validate_leg` | :523-552 | Concern | Weight only `>0` (P1-29). |
| `_validate_pair` | :555-614 | Defect | No target bound, no unit weight, no `edge<target` (P0-15/P1-29). |
| `_validate_pairs` | :617-646 | OK | — |
| `_resolve_execution` | :649-675 | Concern | No upper bound on age/target (P1-29). |
| `_resolve_risk` | :678-740 | Concern | No cross-field caps (P1-29). |
| `_warn_limits`, `_incomplete_message` | :743-783 | OK | — |
| `resolve` | :786-829 | Concern | No economic/provenance checks (P0-15/P1-28). |
| `script/arb/config.py` validators | 117-471 | Concern | Diverges from the exec validators; no canonicalization/cross-field caps (CFG-26). |
| `_select_pairs`, `_preview_id`, `_log_validation` | `__main__.py:203-285` | Concern | `--validate` ignores invalid `--pair`, omits `[risk]` (CFG-23). |
| `format_signal`, `format_report`, `format_exposure` | :300-373 | Concern | Cloid omitted; no age/fee (P2-12). |
| `_DeliveryWatch`, `_telegram_available` | :395-474 | Defect | Any `telegram sent:` line can satisfy it; only import checks (P0-11). |
| `_load_account` | :511-527 | OK | — |
| `_arm_polymarket` | :530-580 | Defect | EOA wallet only warned (P1-29). |
| `_arm_clients`, `_log_arm` | :597-672 | Concern | Banner says “no sell” (P1-29). |
| `_arm_run` | :675-725 | Concern | No kickoff/expiry or working-Telegram probe (P0-11/P1-28). |
| `_synthetic_signal`, `_pump_self_test` | :728-807 | OK | — |
| `_execution_service` | :810-844 | OK | — |
| `_self_test` | :847-916 | Concern | Writes synthetic rows to production data (P1-19). |
| `_wire` | :919-975 | Concern | Topology correct; shutdown order is not (P0-10). |
| `main` | :978-1093 | OK | — |
| `script/arb_config/render.py` key functions | 176-506 | Concern | No fixture identity/fee buffer/caps; writes before validating (P1-28). |
| `script/arb_config/outcomes.py` `_match`, `pair_fixtures` | 149-300 | Defect | Name-only, not one-to-one (P1-28). |
| `script/arb_config/review.py` `--yes`/`_edit_token` | 254-513 | Concern | Automatic acceptance can mismatch; token edit can swap events (P1-28). |

### 6.8 Infrastructure, sinks, feeds and scripts

| Function / type | Lines | Verdict | Issue |
|---|---:|---|---|
| `EventBus.__init__`, `subscribe`, `publish` | `core/bus.py:11-25` | Defect | Unbounded queues, exact-type matching, no dead-letter/unsubscribe (P1-14/P2-24). |
| `Service.__init__`, `run`, `shutdown` | `core/service.py:44-57` | OK | — |
| `Publisher.publish`, `Subscriber.subscribe` | :63-84 | OK | Inherits bus. |
| `ensure_sigint` | :87-94 | Defect | No SIGTERM; repeated SIGINT unguarded (P1-9/P1-19). |
| `run_all` | :97-140 | Defect | Cancels consumers before shutdown; one shutdown failure skips the sink (P0-10/P1-16). |
| `ParquetSink` `_stamp_ms`, `_bucket_label`, `_asset_id` | `parquet/service.py:104-192` | Defect | ExposureReport has no stamp → 1970 partition (P1-13). |
| `_write_parquet`, `_flush`, `_write`, `_next_part`, `shutdown` | :195-455 | Defect | Direct writes, no atomic rename, pops before write, no queue drain, concurrent writers (P1-13). |
| `polars_dtype`, `polars_schema`, `row_builder`, transforms | `parquet/schema.py:33-277` | Concern | Silent Decimal quantization; schema drift (P1-13). |
| `TelegramService.__init__`, `run`, `shutdown`, `_send`, `_report`, `_warn_drop` | `telegram/service.py:91-211` | Defect | Single FIFO, no drain, only 429 retried; 401/500 dropped (P0-11/P1-15). |
| `src/common/logs.setup_logging` | `logs.py:15-31` | Defect | Synchronous, no run id, hot-path INFO (P1-14). |
| `ClobBookService`, `ClobMarketFeed` | `polymarket/book.py`, `feed.py` | Concern | No hash/gap validation; no PONG deadline (P1-27). |
| `OutcomeBookService`, `L2Feed` | `hyperliquid/book.py`, `feed.py` | Defect | Stale l2Book replace; dropped `c` messages; no ack (P1-5/P1-15). |
| `script/ingest`, `script/info/*`, `analytics` | various | Concern | Ingest shares part-number collisions; analytics fixed window/no audit data (P1-13/P1-20). |

---

## 7. Runtime evidence from production logs

The host at `8a5614a` ran the pre-spec-020 code. These are the observed incidents; some are already fixed locally, but they prove the failure classes and the residual risks that remain in the local code.

### 7.1 Incident timeline (UTC)

| Time | Pair | What happened | What it proves |
|---|---|---|---|
| 2026-11-13 20:47:06 | — | `--arm refused before any order: polymarket position seed failed: Data API returned HTTP 429` | The arm gate is fail-closed but a rate-limited read blocks all trading; no retry/backoff. |
| 2026-11-13 21:38:35 | 5 | PM pending 16 @0.85 ($13.60), HL filled 16 @0.12552 | A cheap HL fill against a large pending PM leg; the exposure is dicier than the dollar residual suggests. |
| 2026-11-14 17:10:20 | 1 | PM pending 8 @0.25 ($2.00), HL `error` “could not immediately match”; 17:10:23 `completed/flat` with HL 8 @0.735 | The 2026-11-14 22:40 incident in spec 019: a phantom PM hold was “completed” with a real HL buy; the pair was reported flat with the PM side never filled. |
| 2026-11-14 17:43:04 | 5 | PM filled 7.225807 @0.32 ($2.24), HL error; 17:43:07 `completed/flat` with HL `unknown` “size must be integral” | The spec-020 pair-5 incident: an `unknown` completion was published as a flat hedge. Local spec-020 fixes the *local* rejection path, not a transport `unknown`. |
| 2026-11-14 17:43:05 | 1 | PM pending 6 @0.38, HL error; 17:43:11 `failed` “exit already submitted this run” | A single unfilled IOC exit burned the only exit; the pair was left for manual flatten. |
| 2026-11-14 17:43:10 | 3 | Both PM legs `unknown oid=-` with `HTTP 400 ... invalid amounts`; no exposure report | A pre-transmission rejection was treated as a possible fill; because the two phantom quantities were equal, the pair looked flat. |
| 2026-11-14 18:22:03 | — | `--arm refused ... polymarket holds 14.0 ... flatten before arming` | The account was left with 14 PM shares from the 17:10/17:43 incidents; the arm gate correctly refused (but only after the operator had to inspect). |
| 2026-11-14 21:01:25 | 10 | PM pending 29 @0.07 ($2.03), HL error $25.27; 21:01:29 resolve `filled`; 21:01:31 exhausted “an exit was already submitted this run” | A real PM fill on the cheap side; the expensive HL leg failed; the only exit had already been spent by rung 2. |
| 2026-11-14 21:02:05 | 9 | PM pending 34 @0.91 ($30.94), HL error $2.05; breaker trips at 32.97; 21:02:13 `completed/flat` after absence clear | A phantom PM hold tripped the global breaker and halted the run; the breach cleared 7 s later but the breaker did not. |
| 2026-11-14 21:03:55 | — | `stopped by user`; final flush | The operator ended the run; pair 10 was left latched at 2.03. |

### 7.2 Recurring statistics

| Observation | Count | Implication |
|---|---:|---|
| `logs/arb_exec` size in ~24 h | **1.3 GB** (148 files) | Hot-path logging is a latency and operations problem (P1-14). |
| `drift detected` | 1,746 | The Hyperliquid book is repeatedly compared/replaced; the warning is too noisy to be an alert (P1-5). |
| `l2 message with neither snapshot nor delta` | 1,900 | A `c`-only message shape is dropped per message; likely checksums, but unhandled (P1-5). |
| `out-of-range removal index` | 52 | Delta state diverges; removals are skipped, leaving stale levels (P1-5). |
| Polymarket websocket handshake timeouts | 25 | Feed availability is fragile; no liveness alert (P1-15). |
| `ARMED mainnet` runs | 8 | Multiple live sessions; no multi-instance lock, no run id in logs. |
| `repair attempts exhausted` | 6 | Exhaustion is common, not exceptional; manual flatten is the norm. |
| `circuit breaker` trips | 3 | One phantom trip halted a run; the breaker never auto-resets (P1-3). |
| execution report statuses | 7 `unknown`, 6 `skipped`, 4 `planned`, 1 `partial`, 1 `error`, **0 `filled`** | Entry quality: every observed pair had at least one failing leg; the clean two-leg fill rate in this sample is zero. |
| exposure report actions | 6 `detected`, 4 `completed`, 3 `failed`, 1 `halted` | Repairs often “complete” on paper; at least one was an unknown completion (P0-2). |

### 7.3 Live account and venue-form evidence

Read-only calls on 2026-11-15:

| Source | Result | Implication |
|---|---|---|
| HL `spotClearinghouseState` | `USDC` 33.14978562; `+14740` total 40.0, entryNtl 4.412 | The parser expects `#14740` and returns 0 for this balance (P0-4). The arm gate is blind to a real 40-contract position. |
| PM `/v2/positions` | 7.2258 Georgia draw YES (avg 0.3099, entry cost 2.2399, **fees 0.07728**); 6.0 Leeds No (avg 0.62, entry cost 3.72, **fees 0.07068**) | Fees are real and material (P0-5); the account is not globally flat even when the configured-asset arm check passes (P1-8). |
| 21:00 arm seed | PM 32.599406, HL 33.14978562; all six configured assets 0 | The arm gate only checked the current match. It did not see the other PM positions or the HL `+14740`. |

### 7.4 What the logs prove about the local fixes

- **Fixed locally, unverified live:** the pre-transmission rejection type (pair 3’s `HTTP 400` would now be `error`, not `unknown`), grid quantization (pair 5’s 7.225807 completion would ask for 7), PM market-amount construction (pair 3’s `invalid amounts` should disappear), dust tolerance, signed-amount basis, and report quantization.
- **Not fixed locally:** the false-flat equality (P0-1), unknown completion (P0-2), ambiguous exit then completion (P0-3), one-exit burn (P0-9), HL `+` position form (P0-4), fee-blind edge (P0-5), notional explosion (P0-6), cross-pair contamination (P0-8), and the operational gaps.
- **Do not treat a green local test suite as a live validation.** The production host is 10 commits behind; none of the spec-020 fixes has run against a venue.

---

## 8. Economics: why the strategy is not the trade it looks like

### 8.1 Fee math on the real configuration

`leg_notional_target = 2`, `target = 1.0`, `edge = 0.02`, so the detector fires below **0.98**. The live PM fees observed are 0.07068–0.07728 on ~2–3.7 USDC entries, i.e. **1.9–3.45 % of the PM leg notional**. A representative pair at 0.98 with 8 contracts:

| Item | Value |
|---|---:|
| Pair outlay (0.98 × 8) | 7.84 USDC |
| Gross edge to $1 payout | 0.16 USDC |
| PM fee at ~0.0107/share × 8 | ~0.086 USDC |
| HL fee | not modelled, additive |
| Net before slippage | ~0.07 USDC |
| Return on capital for a multi-hour lockup | ~0.9 % |

Rung 2 (0.99) leaves ~1 cent/contract gross; the PM fee alone is ~1.07 cents/share at a 0.31 PM price, so rung 2 is approximately break-even before HL fees. Rung 3 (1.00) is a guaranteed loss before slippage. The ladder is not “three chances at the arb”; rungs 2–3 are fee-paying variance reduction.

### 8.2 Sizing inversion

The target is applied to the **cheapest** leg. Real logs:

| Pair | Cheap leg | Expensive leg | Size | Total outlay | One-sided exposure if the expensive leg fails |
|---|---|---:|---:|---:|---:|
| 9 | HL 0.06025 ($2.05) | PM 0.91 ($30.94) | 34 | $32.99 | **$30.94** |
| 10 | PM 0.07 ($2.03) | HL 0.87137 ($25.27) | 29 | $27.30 | $25.27 if HL fills |
| 5 | PM 0.32 ($2.24) | HL 0.65102 ($4.56) | 7 | $6.80 | $4.56 |
| 1 | PM 0.38 ($2.28) | HL 0.54759 ($3.29) | 6 | $5.57 | $3.29 |

At `max_size=500`, a 0.01 leg with a 0.97 hedge produces ~$196 / ~$485. The $20 breaker is post-hoc and smaller than a single pair’s potential exposure.

### 8.3 Entry quality

In the sampled logs, **no attempt produced two clean entry fills**. The common pattern is one leg at the detected touch and the other `Order could not immediately match against any resting orders`, because the IOC is pinned to a stale top ask. The repair ladder then retries on the touch. The 2026-11-07 incident records four consecutive `IocCancel` repairs; the operator’s manual fills 1–2 cents higher prove the direction was right and the price was wrong. A price cushion, a tighter freshness bound, and a last-look revalidation are the minimum economic fixes; a two-phase hedge (fill one leg, then size the other from the actual fill) is the structural fix.

### 8.4 Cross-venue vs same-venue

- **Same-venue YES+NO** is a genuine claim on a $1 payout; if both sides are on Polymarket or both on Hyperliquid, the pair is economically arbitrage (before fees/execution). Polymarket and Hyperliquid may offer merge/redeem mechanics that realize the $1 early; the service does not use them.
- **Cross-venue YES+NO** is a basis trade on resolution agreement. The venues use different resolution processes; nothing in the card or config verifies they will resolve identically. Six of the twelve real pairs are cross-venue. The correct treatment is a separate strategy with a larger edge and a resolution-risk budget, not the same dollar/edge threshold as same-venue pairs.

---

## 9. Risk model review

### 9.1 True maximum loss vs configured limits

| Scope | True maximum loss | Config bound |
|---|---|---|
| Per attempt | The full outlay of both legs if the identity is wrong; otherwise the filled leg’s cost plus fees. Up to ~$490 at `max_size=500` on a 0.98 pair. | `max_size=500` shares; no USD cap |
| Per pair per run | The unmatched leg + up to three completion buys or one sell, plus accumulation across episodes. | `max_unmatched_usdc=20` is a post-hoc threshold, not a loss cap |
| Per run | The entire USDC balance on both venues; completed pairs are held to resolution and cross-venue pairs can lose the whole matched position on a resolution mismatch. | None |
| Key compromise / venue insolvency | Total account value plus withdrawal rights. | None |

### 9.2 The breaker is a smoke alarm, not a fuse

- It evaluates **after** an attempt is placed and applied (`_trip_breaker` is called from `_execute`, not from `_plan`).
- It does not stop the in-flight attempt that trips it; a sibling attempt can still place after the trip because the check is only at dispatch.
- It does not stop repairs; `_repair` bypasses `_blocked_reason`.
- It does not count fees, realized losses, completed positions, or locked capital.
- It is per-process and in-memory; a restart clears it.
- It can trip on a phantom (the 21:02 incident) and does not clear when the phantom is resolved.
- Its text is recomputed, so it can read `0 >= 20`.

### 9.3 Exposure unit is wrong

The pair is the accounting unit; the outcome is the risk unit. Twelve pairs share six tokens. `max`-dedupe undercounts additive holdings; account-wide position reads can prove the wrong pair; `_exited` is a per-instrument lifetime ban. Until the ledger is account-level, the breaker and the latch cannot be trusted for shared instruments.

### 9.4 The limits that do not exist

- `max_pair_notional`, `max_run_notional`
- `max_daily_loss`, `max_drawdown`
- `max_position_per_instrument`
- fee-adjusted net edge
- a hard `max_signal_age_ms` for arm
- a kickoff/expiry gate
- a resolution-risk budget
- a multi-instance lease
- a hard kill/`--flatten` path

---

## 10. Architecture changes (recommended)

The following is the target design; it subsumes most of the P0/P1 patches.

### 10.1 One order registry + persistent journal

Every submission — entry, completion, exit, cancel — becomes a record:

```
attempt_id, pair_id, episode_id, venue, asset_id, side, purpose,
requested_size, limit_price, oid, cloid, signed_amounts,
state ∈ {INTENT, SENT, LIVE, PARTIAL, FILLED, CANCELED, ABSENT, UNKNOWN},
filled_size, avg_price, fee_usdc, submitted_ts, updated_ts
```

Write `INTENT` + fsync **before** the POST; write `SENT`/oid immediately after. Resolve every non-terminal record by venue status/fills. The service's provisional/exit/cancel logic reads the registry, not ad-hoc locals. On startup, reconcile every non-terminal record before arming. This eliminates P0-2, P0-3, P0-9, P1-2, P1-4, P1-9 and half of P1-13.

### 10.2 Account-level outcome ledger + hedge graph

Replace `(pair_id, asset_id)` as the unit of truth with `(venue, asset_id)` positions and an explicit hedge graph:

```
outcome(event_id, outcome_id, venue, yes_token, no_token)
position(venue, asset_id, qty, cost_basis, fees)
claim(pair_id, yes_leg, no_leg, payout_fn)
```

The pair becomes a view over positions. The latch, breaker, one-exit and one-cancel rules become consequences of the account position, not per-pair special cases. This eliminates P0-8 and the cross-pair contamination, and makes the Hyperliquid `+`/`#` normalization a property of the position key.

### 10.3 One pair state machine

```
FLAT → ENTERING → {HEDGED, UNPROVEN, RESIDUAL}
UNPROVEN/RESIDUAL → REPAIRING → {HEDGED, EXIT_UNKNOWN, EXHAUSTED}
EXHAUSTED → operator flatten / reconciliation → FLAT
```

Invariant: **an unproven quantity never reduces exposure.** `HEDGED` is reachable only by a terminal, confirmed order set or a corroborated position read. The current `_provisional`, `_watching`, `_repair_attempts`, `_latched_trigger`, `_repairing`, `_exited`, `_cancelled` become fields of the episode. This removes the “must happen before any await” comments and most of the special cases.

### 10.4 Durable audit + outbox

- Write an append-only `ExecutionReport`/`ExposureReport` record synchronously before the bus fan-out; the bus and parquet become downstream materializations.
- A drain phase in shutdown: stop producers, await execution, drain sinks, flush, exit.
- Parquet writes: temp file + fsync + atomic rename, run-scoped paths, a lock, schema version and `run_id`.
- A dead-letter store for failed writes and unsubscribed events.

This eliminates P0-10 and P1-13 and makes the audit trail survive a crash.

### 10.5 Fee-aware pricing and sizing

- Fetch/market-review the fee schedule; carry `fee_usdc` on every fill.
- Effective ask = `ask + fee(ask, size)`.
- Detector gate = `effective_cost < payout − min_net_edge`.
- Balance reservation = `notional + expected_fee + buffer`.
- Repair ceiling = `payout − fee − margin`, not 1.00.
- Size = `min(ceil(target / cheapest), max_size, max_pair_notional / Σprice, max_position / price)`.

This eliminates P0-5, P0-6 and the fee portion of P1-29.

### 10.6 Execution quality

- Size-denominated PM limits at the detected ask (or a two-phase PM-first, HL-from-actual-fill hedge).
- Last-look revalidation of signal age, live book and budget immediately before each POST.
- Entry price cushion or a marketable limit with a bounded slippage; measure the bounce rate.
- Per-asset depth reservation across sibling pairs.
- A per-asset lock for shared instruments.

This eliminates P0-16 and P1-12/P1-30 and materially improves the fill rate.

### 10.7 Control plane and operations

- SIGTERM/SIGUSR1; a control file/socket; `--cancel-all`, `--flatten`, `--hedge`, `--resume`; a runbook.
- Mandatory Telegram delivery probe; a secondary pager for `detected`/`halted`/`failed`; a dead-man’s switch.
- A single-instance `flock`/lease; an instance id in every cloid/report.
- Metrics/health: last-book age, queue depth, flush lag, unknown legs, open exposure, breaker state, Telegram drops.
- A shadow/replay mode over the recorded books before any size increase.

This eliminates P0-11, P1-9, P1-15, P1-18, P1-20 and the multi-instance risk.

### 10.8 Identity and config

- TOML schema version, event id, kickoff, card digest, resolution source.
- Pair validation: exact complement or exhaustive/disjoint set; `target == payout`; unit weights; no cooldown 0.
- One-to-one fixture↔contest matching; no `--yes` for live cards.
- Arm-time identity assertion and a hard stop after kickoff.

This eliminates P0-15 and P1-28/P1-29.

---

## 11. Test and verification gaps

The repository has ~218 tests (104 in `tests/test_arb_exec.py`), contradicting the “no tests” policy in `AGENTS.md`. The tests are useful for the planner, exposure math, balance gate and happy-path sinks, but **none** cover the failure modes that have caused the live incidents:

| Missing test | Consequence |
|---|---|
| Unproven leg exactly equals a real fill → must not be flat | P0-1 survives |
| Completion `unknown` → must not be flat | P0-2 survives |
| Ambiguous exit followed by completion → must not buy | P0-3 survives |
| HL position body with `+<encoding>` → must match `#<encoding>` | P0-4 survives |
| `parse_order_response` success without `errorMsg` | P0-13 survives |
| `MATCHED` with missing/zero `size_matched` | P0-14 survives |
| `target=2.0` and non-complement legs are rejected | P0-15 survives |
| PM market order actual fill > requested → residual is recorded | P0-16 survives |
| Shutdown while an attempt is in flight → report reaches parquet/Telegram | P0-10 survives |
| Telegram 401/500 → `--arm` refuses | P0-11 survives |
| SIGTERM → final flush | P1-9 survives |
| Disk full/partial parquet write → part quarantined, rows retained | P1-13 survives |
| Two processes writing the same part | P1-13 survives |
| Feed ack failure / no data → health alert | P1-15 survives |
| Restart with an open order/cloid → arm refuses or reconciles | P1-9 survives |

The `--test-alert` self-test is a good idea but writes synthetic `ArbSignal`/`ExecutionReport` rows into the production `data/` tree and can pass with a skipped report. It should use a temporary output directory and assert the report status.

---

## 12. Operational and security checklist

Before the next armed run:

- [ ] Fix P0-1/P0-2/P0-3 (unproven never flat; completion/exit fenced).
- [ ] Fix P0-4 and prove the HL position form with a live read.
- [ ] Fix P0-5/P0-6 (fees + total notional caps).
- [ ] Fix P0-13/P0-14 (PM accepted-order parsing).
- [ ] Fix P0-15/P0-16 (identity/target + PM FAK sizing).
- [ ] Fix P0-10/P0-11 (shutdown drain + Telegram delivery probe).
- [ ] Rotate/remove the `ssh` credential; `chmod 600 .env` or move it to a secret manager.
- [ ] Add a single-instance lock; run `--test-alert` with a confirmed ack.
- [ ] Verify the account is flat globally or explicitly adopt/ignore old positions.
- [ ] Run the four checks (`ruff format`, `ruff check --fix`, `ruff check`, `ty`) and the test suite on the exact commit to be deployed; do not arm a commit whose final verification is deferred.

Before increasing size:

- [ ] Persistent order/episode journal + startup/periodic reconciliation.
- [ ] Account-level outcome ledger / no shared-instrument `max` dedupe.
- [ ] Fee-aware detector, basis, ladder and PnL.
- [ ] SIGTERM, kill switch, `--flatten`/`--hedge`, runbook, secondary pager.
- [ ] Feed health/metrics/dashboards; dead-letter and replay.
- [ ] Shadow/replay validation over the recorded books.
- [ ] Two-person arm approval + `--max-notional` + `--run-for`.
- [ ] Restrict cross-venue pairs to a separate resolution-risk budget (or disable them).

---

## 13. Open questions and venue assumptions to verify

| Assumption | Where | Risk if wrong |
|---|---|---|
| HL outcome spot balances use `+<encoding>` | live read | P0-4 (confirmed) |
| HL outcome `reduceOnly` is honored | `hyperliquid/execution.py:290` | All automated exits rejected |
| HL outcome minimum notional is $1, not $10 | `MIN_NOTIONAL`, docs conflict | Small exits rejected/latched |
| HL IOC can return a partial fill with `filled` status | `_parse_order_response` | A partial fill reported as error → naked leg |
| PM success always includes `errorMsg` | `parse_order_response` | P0-13 |
| PM `size_matched` is always present on MATCHED/terminal | `parse_order_status` | P0-14 |
| PM 404 means absent | `resolve_order` | P1-21 |
| PM `/v2/positions` zero is proof of flat | absence rule | Dust/archived holding cleared |
| PM `tick_size`/`neg_risk` never change mid-run | metadata cache | Local rejection/latch |
| PM deposit wallet is signature type 3; no proxy/Safe | `resolve_signature_type` | Every order rejected |
| The match card is correct for the current fixture | config | Wrong outcome identity (P0-7/P0-15) |
| The two venues resolve the same event identically | cross-venue pairs | Total loss on resolution divergence |
| The $2 target is a total cap | `plan.py` | P0-6 |
| Fees are negligible | no fee model | P0-5 |
| A restart is a safe reset | in-memory state | P1-9 |

---

## 14. Appendix — spec/code contradictions and evidence index

### 14.1 Contradictions that matter

| Contradiction | Evidence |
|---|---|
| “No automatic retry, cancel, sell” vs repair ladder/cancel/unwind | `spec/012:35,40`; `spec/015`; `spec/017`; `spec/019`; `_repair`/`_unwind`/`_cancel_stuck_fak` |
| “Balance gate never latched” vs pair latch | `spec/013:7,32`; `spec/015:48` |
| “Arm requires every configured asset zero” vs “dust is flat and fires again” | `service.py:874-880` vs `1704-1709`; spec 020 |
| “Local accounting is authoritative intra-run” vs venue reconciliation | `spec/015:139-146`; spec 017/019 |
| “One exit per instrument per run” vs “a rejected order claims nothing” | `spec/015:163,279`; `spec/020:123`; `service.py:2153-2160` |
| “No tests” vs 218 tests and specs requiring `unittest` | `AGENTS.md:71-73`; `spec/019:276`; `spec/020:292` |
| “Only the Human can commit” vs agent commits/back-filled hashes | `AGENTS.md:40`; git log |
| “Each task is a permission gate” vs spec 019/020 tasks 1–5 shipped in a day with final verification deferred | `spec/019:276`; `spec/020:292` |
| “The arm banner says no sell” vs `_repair`/`_unwind` | `__main__.py:650-655` |
| “The Hyperliquid client does not need order resolution” vs `orderStatus`/`userFills` exist and a transport timeout is unresolved | `spec/017:131`; `hyperliquid/execution.py` |

### 14.2 Evidence index

- Code: all paths in the function tables above; line numbers are the local working tree at `d77b8b9`.
- Specs: `spec/012`, `013`, `015`, `016`, `017`, `019`, `020`; `review/001`, `review/002`.
- Production logs: `logs/arb_exec/2026-11-14_17-*.log`, `2026-11-14_21-*.log`, `2026-11-13_21-38-35.log`; counts from all 148 files.
- Parquet: `data/exposure_report/bucket=1970-01-01T00-00/asset_id=` (7 files); `data/execution_report` correct time buckets.
- Live reads: HL `spotClearinghouseState` (`+14740`, 40.0, entryNtl 4.412); PM `/v2/positions` (7.2258 Georgia draw YES with fees 0.07728; 6.0 Leeds No with fees 0.07068).
- Tests: `tests/test_arb_exec.py` (104 tests), `test_polymarket_execution.py` (51), `test_hyperliquid_execution.py` (26), `test_arb_config.py` (37).

### 14.3 Glossary

- **Phantom hold** — a quantity the local ledger believes is held but no venue position or terminal fill proves.
- **False flat** — a pair reported flat while one leg is unproven or the account position is nonzero.
- **Unknown leg** — a submission whose outcome could not be established after transmission; held at full request, no oid to resolve.
- **Provisional hold** — the exact contribution of a `pending`/`resting` leg, recorded so a terminal resolution can replace it.
- **Ladder** — the `repair_costs` array; its length is the number of repair attempts per exposure episode.
- **Rung** — one ceiling in the ladder; attempt *i* completes only when blended cost is strictly below `repair_costs[i-1]`.
- **Watch set** — pairs that exhausted the ladder and are resolved but never traded again until flat.
- **Exit** — a sell of an over-held leg; at most one per `(venue, asset)` per run in the current design.
- **Reset** — a restart whose arm read finds every configured asset flat; it does not reconcile orders, cloids or unconfigured inventory.

---

## 15. Final go/no-go

**No-go for a new armed run at size.** The current code can be fixed enough for a small attended demo by closing the P0 list, but the safety model still cannot answer “what is my real account position?” without a venue read it currently mis-parses. The largest risks are not edge or latency; they are **false flat**, **unknown completion**, **unproven exit**, and **invisible Hyperliquid inventory**. Those are structural, not cosmetic.

**Recommended sequence:**

1. P0-1/P0-2/P0-3 + P0-13/P0-14: make “flat” a verified terminal state, not a quantity equality. This is the minimum before any live order.
2. P0-4 + P1-8: make the arm gate see the real account position, or explicitly adopt/ignore it. A live HL position already exists and is invisible.
3. P0-5/P0-6/P0-15/P0-16: fee-aware edge, USD caps, complement/target validation, PM size-denominated orders. Without these the strategy is not the trade it claims.
4. P0-10/P0-11 + P1-9: durable audit, drain on shutdown, verified alerting, single-instance, SIGTERM, restart reconciliation.
5. P1-1/P1-2/P1-3/P1-9: accounting races, provisional resurrection, breaker truth, one-exit per episode.
6. Then the architecture in §10: order registry, account-level ledger, pair state machine, fee-aware pricing, controls.
7. Only then a shadow/replay run, then one same-venue pair at minimum size with a human watching.

**What can wait:** depth walking, requoting, maker strategies, analytics polish, UI/theming, and cross-venue expansion. They are not the reason the system loses money today.

---

*End of review. No orders, cancels, transfers or approvals were made during this work. All venue calls were read-only. The production logs are from the host's `8a5614a`; the local code is `d77b8b9`.*

