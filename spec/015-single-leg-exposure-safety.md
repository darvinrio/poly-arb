# spec: 015 — single-leg exposure safety — what we doing

## Overall task

`arb_exec` already detects a one-leg execution; it does nothing about it. A leg
that fills while its partner rejects, short-fills or resolves ambiguously is
captured per leg (`ExecutionLegReport`) and classified at pair level
(`_attempt_status`: any fill plus any non-fill is `partial`, nothing filled plus
an unresolved leg is `unknown`), then logged, written to the
`execution_report` parquet dataset and pushed to Telegram. That detection is
report-only. Spec 013 named the gap and deferred it:

> One-leg-not-fill handling: hedging, compensation, reconciliation of ambiguous
> legs, or any sell/exit logic. Balance gating only prevents sending; it does
> not manage exposure once a leg has gone out.

The run logs show the exposure is real, not hypothetical. One attempt in
`logs/arb_exec/2026-11-04_07-23-09.log`:

```
execution_report pair_id=2 status=partial size=20 cheapest=2.00 total=18.00
legs=[polymarket:1 ... filled oid=0xabc123 filled=20@0.10,
      hyperliquid:#44650 ... error oid=- filled=-@-] error=Insufficient margin
```

The Polymarket leg filled $2.00 and the Hyperliquid leg never went out. The
next signal for the pair treats the pair as tradable again — the balance gate
released its reservation, and nothing else knows a naked outcome position is
held.

This spec adds three layers of safety around that moment:

1. **Know what is held.** Each armed client answers its own account-level
   positions for the configured instruments (`open_positions`), seeded at arm
   time and updated intra-run from every order result. The venue is the truth at
   arm; the venue's own fill numbers are the truth during the run.
2. **Repair or exit, once.** After an attempt resolves, the service tries to
   complete the missing leg if the pair is still profitable and the venue can
   fund it; otherwise it unwinds the confirmed filled quantity at the live bid.
   Both are single IOC/FAK submissions with an explicit price bound.
3. **Stop the bleeding.** The affected pair is latched, and a global circuit
   breaker halts every entry when aggregate unmatched notional crosses a
   threshold. Both are notified on Telegram, and both clear only when venue
   positions confirm the pairs are flat — never on a timer and never from the
   service's own estimates.

Exposure latching deliberately breaks spec 013's "never latched" rule. 013's
rule is about *balance availability*: a venue that cannot fund a pair today may
fund it tomorrow, so a skip must be re-evaluated per attempt. 015's latch is
about *held inventory*, which does not heal by waiting; it clears only when a
position is actually flat.

## Adjacent tasks (out of scope)

- **In-flight reaction.** No hedge or cancel while the partner leg is still
  being submitted. IOC/FAK resolves every leg within one venue round trip and
  `_attempt` already gathers them, so "post-hoc" is effectively immediate.
- **Outcome-equivalence classes across pairs.** Pairs share legs (pair 1 and
  pair 7 both hold Polymarket "Fulham win YES"; pairs 1/10 and 7 share the
  Hyperliquid equivalents). V1 matches exposure per pair's own legs, which can
  over-latch a sibling pair at arm time. The correct model — deriving outcome
  identity from the pair graph — is deferred.
- **Periodic position polling / automatic reconciliation loop.** Position reads
  happen at arm time only. A restart is the venue-confirmed reset, matching
  spec 013's "restart is the operationally proven refresh".
- **Selling a leg that is not held, shorting, or off-setting with a different
  instrument.** Completion is a buy, unwind is a sell of a confirmed position.
- **Retrying exits, re-pricing loops, or continuing a partial exit.** One
  submission per side; a residual stays latched for the operator.
- **Automatic top-up, transfers, allowance repair, or margin arithmetic.**
  Unchanged from 013.
- **Fee and slippage PnL modelling, and any change to sizing, the planner's
  gates, the balance gate's arithmetic, reservations or the TTL loop.**
- **Detecting a one-leg fill before both submissions resolve, or cancelling a
  partner leg mid-flight.**

## Design decisions

- **Positions are a core execution duty, not an optional capability.** Spec 014
  established the pattern for balances: every armed client must answer.
  `ExecutionClient` gains
  `open_positions(asset_ids: Sequence[str]) -> Mapping[str, Decimal]`, returning
  the held quantity for every requested venue-native asset (0 when none).
  Observation mode constructs no clients and is untouched.
- **Venue sources.** Hyperliquid reuses the existing unsigned
  `POST /info` `spotClearinghouseState` call and reads each `balances` entry's
  `total` for coins in the requested `#<encoding>` set — one call for all
  assets. Polymarket issues one signed
  `GET /balance-allowance?asset_type=CONDITIONAL&token_id=<asset>` per
  configured asset through the existing `fetch_balance_allowance`, scaled from
  base units by the conditional-token decimals (6).
- **Fail closed at arm.** A position read that fails for any reason raises
  `ExposureSeedError` from `run()`, before the pump consumes a signal, exactly
  like `BalanceSeedError`. An armed run that cannot see what it holds must not
  trade.
- **Exposure is per pair leg, seeded from the venue and updated from results.**
  The ledger holds `held[(pair_id, asset_id)]` as `Decimal`:

  ```
  on attempt settle:   filled/partial leg -> held = filled_size
                       unknown leg        -> held = requested_size  (conservative)
                       error leg          -> held unchanged
  at arm:              held = venue position for every configured asset, the
                       same venue quantity copied to each pair that names it
  on an exit fill:     held -= sold filled_size   (confirmed sells only)
                       held += bought filled_size (completion)
  ```

  The residual for a pair with legs `i` is
  `residual_i = max(0, held_i - min_j held_j)`; with two legs that is
  `|q_a - q_b|`. Pair exposure is `sum(residual_i * entry_price_i)` with
  `entry_price_i = avg_price ?? price` from the report. A pair is flat iff every
  residual is zero.
- **Local accounting is authoritative intra-run.** Position reads are not polled
  while trading. A fill's own order result is exactly what the venue charged, so
  the ledger is exact for confirmed fills; the only inexact case (`unknown`) is
  deliberately never auto-cleared. This avoids the position-read lag race where
  a balance-allowance read taken a moment after a fill would show zero and
  falsely clear the exposure. Venue positions are the truth at arm; the next arm
  is the next reconciliation.
- **Detection is synchronous with the report.** As soon as `_attempt` returns,
  the service updates held quantities and sets the pair's latch before any
  `await`, so no signal dispatched while the repair is awaiting can slip past
  the gate. The normal `ExecutionReport` is published first, so the one-leg
  exposure is visible immediately; the repair runs after `_settle` so the
  balance ledger is truthful before any exit order is priced.
- **Repair is complete-first, then unwind.** With `exit_mode =
  "complete_else_unwind"` (default): if every missing leg has a fresh book and
  `sum(filled avg_price) + sum(live ask of missing legs) < pair.target -
  pair.edge` per contract, submit an IOC buy for the residual on each missing
  leg. That buy goes through the existing balance gate and books its own
  reservation — a repair entry is not exempt from funding. Otherwise, or when
  completion is rejected or partial, unwind the over-held side.
- **Unwind sells a confirmed position, once.** Sell `residual_i` at the live
  best bid with `tif="ioc"` and `reduce_only=True` on Hyperliquid. The limit is
  the best bid floored at `entry_price - max_exit_slippage`; a bid below the
  floor, a missing or stale book, a notional below Hyperliquid's $1 minimum, or
  a venue rejection leaves the residual latched and alerts. There is no retry:
  a partial sell reduces the residual and keeps the latch.
- **Unknown legs are never auto-traded.** A leg with an unestablished outcome is
  valued conservatively at its requested notional and latched, but no exit order
  is built for it: we cannot prove we own the position. If its partner filled,
  only the partner side is actionable. Hyperliquid's `cancel_by_cloid` remains
  the way to prove an ambiguous order is gone, not to prove a fill.
- **Pair latch.** `_dispatch` refuses any signal for a pair with a nonzero
  residual, with a `skipped` report whose reason carries the exposure and its
  location:

  ```
  pair {id} holds unmatched exposure {exposure} USDC on {venue} {asset}:
  attempt skipped until the pair is flat
  ```

  The latch is never time-based. It clears when the ledger's residual for the
  pair reaches zero after a confirmed exit or confirmation buy, or after a fresh
  arm seed shows the venue flat.
- **Global circuit breaker.** When `sum(pair exposure) >=
  risk.max_unmatched_usdc`, every armed attempt on every pair is skipped with:

  ```
  circuit breaker: unmatched exposure {total} >= {threshold} USDC across pairs:
  trading halted until the venues confirm flat
  ```

  The trip publishes one `ExposureReport` with `action="halted"` so it reaches
  Telegram and parquet, not only the log. The breaker clears only when a fresh
  arm seed reports every pair flat; it never clears from an intra-run estimate.
  This is an entry brake, not a forced liquidation.
- **Exit orders get their own event, not the execution report.** `ExecutionReport`
  keeps its one-per-fired-signal contract. A new `ExposureReport` carries the
  repair: `pair_id`, `trigger_detected_ts_ms`, `action` (`detected`,
  `completed`, `unwound`, `halted`, `failed`), `status` (`flat`, `partial`,
  `error`, `unknown`), `exposure_before`, `exposure_after`, the exit leg
  reports, `error` and start/complete stamps. It is registered as the
  `exposure_report` parquet dataset and gets a Telegram formatter.
- **Exit legs need a side.** `ExecutionLegReport` gains
  `direction: Direction = "buy"` so an unwind leg is self-describing and the
  ledger can apply signed cash flow. The column is additive to the existing
  dataset; existing constructors keep the default.
- **Balance accounting becomes signed.** The settle path continues to charge
  buys, but a confirmed sell credits the venue balance by
  `filled_size × avg_price` before the venue refresh. Without that, an unwind
  would leave the ledger understating the balance until the next refresh.
- **Books come from the bus, not from the order path.** `ArbExecutionService`
  adds a second type-filtered `Book` subscription and a small pump task that
  keeps the latest book per `(venue, asset_id)`. `SUBSCRIBES_TO` becomes
  `(ArbSignal, Book)`. Exit pricing reads that dictionary only; a book older
  than `exit_book_max_age_ms` is treated as missing.
- **Observation mode is unaffected.** No clients -> no ledger, no positions, no
  latch, no breaker. `--dry-run` output is byte-identical.

## Known execution risks

- **Hyperliquid's outcome-coin form in spot balances is unverified offline.**
  The book feed uses `#<encoding>`, and `spotClearinghouseState.balances`
  entries carry a `coin` field, but the two have not been observed together
  against a real outcome position. Task 1 therefore includes a live short read
  that prints every nonzero non-USDC spot balance with its coin and total so the
  operator can confirm the mapping before it gates anything. If the forms
  differ, the seed would report zero held and be unsafe; that is the single
  most important check in this spec.
- **Polymarket conditional balances need the token's own decimals and
  allowance.** The `/balance-allowance` body is base units; the token is read
  with `asset_type=CONDITIONAL`. Selling also requires an exchange allowance,
  which 013 explicitly kept out of scope. A missing allowance turns an unwind
  into a venue rejection -> latch + alert, not a retry.
- **A known exposure that is economically hedged can still latch a sibling
  pair.** Pair 1's fill holds a Polymarket token that pair 7 also names; at the
  next arm seed pair 7 sees unequal legs and latches even when the venue
  position is complete. This is conservative and documented, and it is why
  outcome-equivalence classes are the first deferred follow-up.
- **Small fills may be unsellable.** Hyperliquid rejects orders under 1 USDC
  notional, so a partial leg like `5 @ 0.10 = 0.50` cannot be unwound there.
  The service must take the latch + alert path; a silent no-op would be worse.
- **The exit order is the riskiest new submission in the system.** A wrong sell
  can realise more loss than the exposure itself. Mitigations are structural:
  confirmed fills only, live bid only, one attempt, price floor, `reduce_only`
  on Hyperliquid, and no loops. A stale or missing book never becomes a blind
  market order.
- **Ambiguous exits keep the conservative quantity.** If an unwind submission's
  outcome is `unknown`, the held quantity is not decremented, the pair stays
  latched and the cloid is reported. A future reconcile must not "fix" this by
  assuming the sell happened.
- **The breaker can stay tripped indefinitely.** If no exit is possible (below
  venue minimum, no book, rejected allowance), trading stays halted until the
  operator flattens at the venue and restarts. That is intended, but it means a
  single small unsellable fill can stop the whole run. The halt notification
  must say why, including the offending pair and quantity.
- **Restart is the reconciliation, so position reads must be cheap and
  reliable.** Hyperliquid is one info call; Polymarket is one signed call per
  configured asset at arm (up to 12 in the current configs). They are off the
  order path and happen once.
- **Shared-leg seeding over-counts before it can under-count.** Copying a venue
  position to every pair that names the asset can only latch too much, never
  miss exposure. That is the correct direction for a safety feature.

## Key constants / config

| Item | Value |
|---|---|
| New core duty | `ExecutionClient.open_positions(asset_ids: Sequence[str]) -> Mapping[str, Decimal]` in `src/execution/client.py`; every requested asset present, 0 when flat |
| Hyperliquid position source | unsigned info `POST https://api.hyperliquid.xyz/info` `{"type": "spotClearinghouseState", "user": <eoa>}`; per `balances` entry whose `coin` is a requested `#<encoding>`, take `total` |
| Polymarket position source | signed `GET https://clob.polymarket.com/balance-allowance?asset_type=CONDITIONAL&token_id=<asset>` with the existing L2 credentials; scale `balance` by the conditional-token decimals (6) |
| Seed failure | `ExposureSeedError(f"{venue} position seed failed: {exc}")` from `ArbExecutionService.run()`; `_arm_run` catches it with `ArmError`/`BalanceSeedError` → exit 1, `--arm refused before any order: ...` |
| Held quantities | confirmed fill -> `filled_size`; `unknown` leg -> `requested_size`; error leg -> unchanged; exit fill -> decrement/increment by its confirmed `filled_size` |
| Residual | `residual_i = max(0, held_i - min_j held_j)`; pair exposure `sum(residual_i * (avg_price ?? price))`; flat iff all residuals zero |
| Pair latch reason | `pair {id} holds unmatched exposure {exposure} USDC on {venue} {asset}: attempt skipped until the pair is flat` |
| Breaker rule | `sum(pair exposure) >= risk.max_unmatched_usdc` halts every armed attempt; clears only on a fresh arm seed that reports every pair flat |
| Breaker reason | `circuit breaker: unmatched exposure {total} >= {threshold} USDC across pairs: trading halted until the venues confirm flat` |
| Completion rule | fresh book for every missing leg and `sum(filled avg_price) + sum(live ask/missing) < pair.target - pair.edge`; size = residual; IOC buy; passes the existing balance gate and reserves |
| Unwind rule | size = residual; IOC sell at the live best bid; limit floored at `entry_price - risk.max_exit_slippage`; `reduce_only=True` on Hyperliquid; no order when book missing/stale, floor breached, notional < 1 USDC on Hyperliquid, or venue rejects |
| Exit mode | `risk.exit_mode`: `"complete_else_unwind"` (default) or `"unwind"` |
| New config | `[risk] max_unmatched_usdc = "20"`, `exit_mode = "complete_else_unwind"`, `max_exit_slippage = "0.05"`, `exit_book_max_age_ms = "1000"`; strict TOML, positive values (`max_exit_slippage` non-negative) |
| New event | `ExposureReport` in `src/strategies/arb_exec/models.py`, folder `exposure_report` |
| Exit leg side | `ExecutionLegReport.direction: Direction = "buy"` (additive column) |
| Book staleness | `now_ms - book.received_ts_ms > risk.exit_book_max_age_ms` means no book |

## Service topology (target state)

| Service | Extra state in/out coin | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | adds `held: dict[(pair_id, asset_id), Decimal]`, `pair_exposure: dict[pair_id, Decimal]`, `breaker_tripped: bool`, and `books: dict[(Venue, asset_id), Book]`; keeps the balance ledger, reservations, `attempt_seq` and the ledger lock unchanged; runs one extra book pump and keeps the existing TTL maintenance task | subscribes `(ArbSignal, Book)`; publishes `(ExecutionReport, ExposureReport)` |
| `HyperliquidExecutionClient` | gains `open_positions()` on the existing unsigned info call | unchanged elsewhere |
| `PolymarketExecutionClient` | gains `open_positions()` over the existing signed balance-allowance transport | unchanged elsewhere |
| `ParquetSink` | no code change; gains the `exposure_report` dataset from `PARQUET_MODELS` | unchanged |
| Telegram sink | no code change; gains one formatter registration | unchanged |

No new services. One new event type and one new dataset.

## Files touched

| File | Change |
|---|---|
| `spec/015-single-leg-exposure-safety.md` | new — this design and staged TODO |
| `src/execution/client.py` | add `open_positions` to `ExecutionClient` with its contract docstring |
| `src/venues/hyperliquid/execution.py` | implement `open_positions()` and a `parse_spot_positions()` sibling of `parse_spot_available()` |
| `src/venues/polymarket/execution.py` | implement `open_positions()` and a conditional-balance parser/scale constant |
| `src/strategies/arb_exec/models.py` | add `ExposureReport`, its status/action literals and `ExecutionLegReport.direction` |
| `src/strategies/arb_exec/exposure.py` | new — pure helpers: held-quantity update from a report, residuals, per-pair and aggregate exposure, completion profitability, latch/breaker decisions |
| `src/strategies/arb_exec/service.py` | change — position seeding in `run()`, exposure ledger and latch, breaker, `Book` pump and staleness, repair/exit handler, signed cash flow, `ExposureReport` publishing, docstrings |
| `script/arb_exec/config.py` | add strict `RiskConfig`/`ResolvedRisk` and `[risk]` resolution, pass it through `ResolvedArbExec` |
| `script/arb_exec/__main__.py` | wire `risk` into the service, register `ExposureReport` in `PARQUET_MODELS`, add the Telegram formatter/handler, extend the arm-refusal catch |
| `tests/test_arb_exec.py` | extend — exposure math, latch skip text, breaker halt + notify, completion-then-unwind, unwind floor/minimum/stale-book paths, unknown-leg no-action, seed from positions, restart latching, signed cash flow |
| `tests/test_hyperliquid_execution.py` | extend — offline `spotClearinghouseState` position parsing and coin mapping |
| `tests/test_polymarket_execution.py` | extend — offline CONDITIONAL balance-allowance parsing and scaling |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify execution adapters,
the strategies, the configs, or any tests. The next task cannot begin until the
human reviews this spec and explicitly authorizes the first implementation task.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, including venue position seeding, per-pair residual math, complete-first/unwind-second repair, unknown-leg no-action, pair latch, manual (venue-confirmed) breaker reset, and the deferred outcome-equivalence work | Human confirms the exposure formula, the shared-leg over-latch as acceptable v1 conservatism, the exact repair bounds, and that no pair is ever latched by time or by the service's own estimate | — |
| 1 | Add `open_positions()` to both clients with offline parse tests, and seed the exposure ledger at arm in `ArbExecutionService.run()` with `ExposureSeedError`; log every seeded held quantity and every nonzero non-USDC Hyperliquid balance | Suite, `ruff format`, `ruff check` and `ty` pass; an armed short read prints one seeded line per configured asset with its held quantity, so the operator can confirm the Hyperliquid outcome-coin form and Polymarket conditional scaling; a failed position read exits 1 with `--arm refused before any order`; trading behavior is unchanged (no latch, no exit orders yet) | |
| 2 | Add the exposure ledger updates, per-pair latch, global breaker, `ExposureReport` (with Telegram + parquet registration) and the halt notification; no exit orders yet | A scripted one-leg attempt latches its pair and the next signal for it is `skipped` with the exposure numbers; a second pair still trades; crossing `max_unmatched_usdc` halts every pair and publishes one `halted` exposure report; an arm seed with held positions latches from the first signal; no pair is ever unlatched by elapsed time | |
| 3 | Unwind only: `Book` pump, staleness gate, IOC sell at the bid with the price floor, `reduce_only` on Hyperliquid, venue-minimum handling, signed balance credit, and latch release on a confirmed flat exit | Offline tests prove one sell is submitted for exactly the confirmed residual, nothing is sold on a missing/stale book, below the floor or below 1 USDC, a partial sell keeps the latch, and the pair becomes tradable only after a confirmed flat exit; `exit_mode="unwind"` is the only mode | |
| 4 | Complete-first: add `max_exit_slippage`/`exit_mode` config, the live profitability test, the balance-gated completion buy, and unwind fallback; report both legs in `ExposureReport` | Offline tests prove a still-profitable pair is completed and never sold, an unprofitable pair unwinds, an unfunded completion falls back to unwind, and a partial completion leaves the residual latched; `--dry-run` remains unchanged | |
| 5 | Final verification and retrospective | `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; the human reviews the retrospective and any papercuts | |

Each row is a separate permission gate. The human reviews and commits each
completed task before the next row begins; commit hashes are back-filled only
after the human commits.

## Deferred follow-up

- **Outcome-equivalence classes across pairs.** Derive which assets represent
  the same outcome from the pair declarations (pair 1 and pair 7 are both
  complements of the shared Polymarket leg, so their other legs are the same
  outcome on different venues) and match exposure per outcome rather than per
  pair. Removes the sibling-pair over-latch.
- **Periodic position reconciliation** in the maintenance loop, with a grace
  window so a just-sent fill cannot be falsely cleared, and an explicit
  `--reconcile` operator command. Replaces "restart is the reset".
- **Residual continuation.** A second, bounded unwind attempt for a partial
  exit, or a rule that decides when holding a residual is better than selling.
- **In-flight protection.** Reacting to a fill while the partner is still in
  flight (cancel/reprice) instead of waiting for the gather.
- **Allowance-aware exits.** Read the conditional-token allowance at arm and
  refuse or warn before a sell can be rejected.
- **Fee and slippage accounting** in the exposure report so the realised repair
  cost is measured, not inferred from prices.
