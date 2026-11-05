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
   positions for the configured instruments (`open_positions`). Arm requires
   every configured instrument to be zero: a venue that already holds inventory
   refuses to arm. During the run the ledger is updated from every confirmed
   order result, so the venue's own fill numbers are the truth.
2. **Repair or exit, once.** After an attempt resolves, the service tries to
   complete the missing leg if the pair is still profitable and the venue can
   fund it; otherwise it unwinds the confirmed filled quantity at the live bid.
   Both are single IOC/FAK submissions with an explicit price bound.
3. **Stop the bleeding.** The affected pair is latched, and a global circuit
   breaker halts every entry when aggregate unmatched notional crosses a
   threshold. Both are notified on Telegram. A pair latch clears on a confirmed
   flat exit; the breaker clears only on a restart that re-reads every venue flat
   — never on a timer and never from the service's own estimates.

Exposure latching deliberately breaks spec 013's "never latched" rule. 013's
rule is about *balance availability*: a venue that cannot fund a pair today may
fund it tomorrow, so a skip must be re-evaluated per attempt. 015's latch is
about *held inventory*, which does not heal by waiting; it clears only when a
position is actually flat.

## Adjacent tasks (out of scope)

- **In-flight reaction.** No hedge or cancel while the partner leg is still
  being submitted. IOC/FAK resolves every leg within one venue round trip and
  `_attempt` already gathers them, so "post-hoc" is effectively immediate.
- **Outcome-equivalence classes across pairs.** Spec 016's generated configs
  make sharing systematic: every one of the six Polymarket tokens and six
  Hyperliquid coins appears in exactly two of the four pairs per outcome
  (ids 1–4 home, 5–8 draw, 9–12 away). V1 matches exposure per pair's own legs
  and per confirmed fill, so two sibling pairs can trade into the same instrument
  and a pair's ledger cannot see a sibling's fill. The correct model — deriving
  outcome identity from the pair graph — is deferred; the worked example below
  states exactly what v1 does instead.
- **Periodic position polling / automatic reconciliation loop.** Position reads
  happen at arm time only and must return zero. A restart is the
  venue-confirmed reset, matching spec 013's
  "restart is the operationally proven refresh".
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
  assets. ~~Polymarket issues one signed
  `GET /balance-allowance?asset_type=CONDITIONAL&token_id=<asset>` per
  configured asset through the existing `fetch_balance_allowance`, scaled from
  base units by the conditional-token decimals (6).~~ Polymarket reads the
  wallet's open book through one public, unauthenticated, keyset-paginated
  `GET https://data-api.polymarket.com/v2/positions?user=<deposit-wallet>&status=OPEN`
  walk (`src/venues/polymarket/positions.py`), matching each requested token to
  its `current_size` in shares. The endpoint's own defaults exclude archived
  markets and holdings under 0.1 shares, so such a holding reads as `0`.
- **Fail closed at arm.** A position read that fails for any reason raises
  `ExposureSeedError` from `run()`, before the pump consumes a signal, exactly
  like `BalanceSeedError`. An armed run that cannot see what it holds must not
  trade.
- **Arm requires a flat account.** Every configured venue-native asset must read
  zero. Any nonzero quantity raises
  `ExposureNotFlatError(f"{venue} holds {qty} of {asset}: flatten before arming")`
  from `run()`, so `_arm_run` exits 1 with `--arm refused before any order: ...`.
  Adopting an existing position is deferred: v1 has no seed valuation, no seeded
  residual and no seeded exit.
- **Exposure is per pair leg, accumulated from confirmed results.** The ledger
  holds `held[(pair_id, asset_id)]` and `cost_basis[(pair_id, asset_id)]` as
  `Decimal`, both starting empty at every arm:

  ```
  on attempt settle:   filled/partial buy -> held += filled_size
                                            cost_basis += filled_size × avg_price
                       unknown leg        -> held += requested_size  (worst case)
                                            cost_basis += requested_size × price
                       error leg          -> held and cost_basis unchanged
  on an exit fill:     confirmed sell     -> held -= filled_size
                                            cost_basis -= filled_size × entry_price
                                            (pre-sell VWAP)
                       completion buy     -> held += filled_size
                                            cost_basis += filled_size × avg_price
  ```

  Buys accumulate; they never overwrite. A pair that completed `2 + 2` and then
  fills 2 more on one leg while its partner errors must end at `held = 4` and
  `2`, not `2` and `2`, or the residual would wrongly read zero.

  The residual for a pair with legs `i` is
  `residual_i = max(0, held_i - min_j held_j)`; with two legs that is
  `|q_a - q_b|`. Pair exposure is `sum(residual_i * entry_price_i)` with
  `entry_price_i = cost_basis_i / held_i` when `held_i > 0` and the report's
  `price` otherwise (an `unknown` leg without a fill price). A pair is flat iff
  every residual is zero.
- **Local accounting is authoritative intra-run.** Position reads happen at arm
  only and must return zero. A fill's own order result is exactly what the venue
  charged, so the ledger is exact for confirmed fills; the only inexact case
  (`unknown`) is deliberately never auto-cleared. This avoids the position-read
  lag race where a positions read taken a moment after a fill would show zero
  and falsely clear the exposure. The next arm is the next reconciliation, and
  it only succeeds once the operator has flattened the venue.
- **Detection is synchronous with the report.** As soon as `_attempt` returns,
  the service updates held quantities and sets the pair's latch before any
  `await`, so no signal dispatched while the repair is awaiting can slip past
  the gate. The normal `ExecutionReport` is published first, so the one-leg
  exposure is visible immediately; the repair runs after `_settle` so the
  balance ledger is truthful before any exit order is priced.
- **Repair is complete-first, then unwind.** With `exit_mode =
  "complete_else_unwind"` (default): if every missing leg has a fresh book and
  `sum(entry_price of filled legs) + sum(live ask of missing legs) <
  pair.target - pair.edge` per contract, submit an IOC buy for the residual on
  each missing leg. That buy goes through the existing balance gate and books its own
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
  pair reaches zero after a confirmed exit or confirmation buy, or after a
  restart whose arm read shows the pair flat (arm itself refuses when any
  configured asset is held).
- **Global circuit breaker.** Aggregate exposure is deduplicated per
  `(venue, asset)` — one naked token counted once, not once per sibling pair —
  and summed. When `aggregate >= risk.max_unmatched_usdc`, every armed attempt on
  every pair is skipped with:

  ```
  circuit breaker: unmatched exposure {total} >= {threshold} USDC across pairs:
  trading halted until the venues confirm flat
  ```

  The trip publishes one `ExposureReport` with `action="halted"` so it reaches
  Telegram and parquet, not only the log. The breaker never clears intra-run.
  Because arm requires every venue flat, the only reset is flattening at the
  venue and restarting; the restart re-reads the venues and refuses to arm while
  any position remains. This is an entry brake, not a forced liquidation.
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

### Shared-leg accounting example (spec 016's generated 12-pair config)

Spec 016 emits four pairs per outcome, and every token appears in exactly two of
them. For the home outcome of `fen_v_liv.toml`:

| pair | legs |
|---|---|
| 1 | PM HOME YES + HL HOME NO |
| 2 | HL HOME YES + PM HOME NO |
| 3 | PM HOME YES + PM HOME NO |
| 4 | HL HOME YES + HL HOME NO |

- Pair 1 fills 2 PM HOME YES and 2 HL HOME NO with no error. Pair 1 is flat
  (`2 − 2 = 0`), and pairs 3 and 4 stay at zero because v1 keys `held` per pair
  and per confirmed fill: one pair's fill is never copied onto a sibling. They
  remain tradable.
- Pair 1 instead fills 2 PM HOME YES and its HL leg errors. Pair 1 latches at
  `2 × 0.10 = 0.20 USDC`; pair 3 may still fire and buy PM HOME YES + PM HOME NO,
  adding to the same venue token. V1 accepts this sibling interaction (outcome
  equivalence is deferred) and bounds it with the breaker and the exit rule
  below.
- The breaker must not count that fill twice. Pair 1's residual and pair 3's
  residual can name the same `(venue, asset)`; `sum(pair exposure)` would report
  `0.40 USDC` for one `0.20` naked position. Aggregate exposure is therefore
  `sum over distinct (venue, asset) of max(residual_i × entry_price_i)` across
  the pairs that name it — `0.20` in this example.
- At most one exit submission is allowed per `(venue, asset)` per run. If two
  pairs hold one-leg fills of the same token, the first confirmed exit consumes
  that pair's residual; the second pair's exit is skipped, its residual stays
  latched and the operator reconciles. This prevents two simultaneous sells of
  one venue position.

## Known execution risks

- **Hyperliquid's outcome-coin form in spot balances is unverified offline.**
  The book feed uses `#<encoding>`, and `spotClearinghouseState.balances`
  entries carry a `coin` field, but the two have not been observed together
  against a real outcome position. Task 1 therefore includes a live short read
  that prints every nonzero non-USDC spot balance with its coin and total so the
  operator can confirm the mapping before it gates anything. If the forms
  differ, a nonzero outcome position would read as zero and arm would wrongly
  succeed; that is the single most important check in this spec.
- **Polymarket positions are an indexed read, not the chain.** The profile Data
  API reports `current_size` in shares, so no base-unit scaling is needed, but
  its defaults hide archived markets and holdings under 0.1 shares, and its
  index can lag a fresh fill. A hidden holding therefore reads as flat at arm;
  the 0.1-share floor is below any configured order size, and the restart rule
  still requires an operator flatten. Selling also requires an exchange
  allowance, which 013 explicitly kept out of scope. A missing allowance turns
  an unwind into a venue rejection -> latch + alert, not a retry. Spec 016's
  same-venue Polymarket pairs (3 of 12) make a PM unwind a routine path, not only
  a cross-venue one.
- **Sibling pairs are systematic, not incidental.** Spec 016 puts every token in
  two of the four pairs per outcome, so pair 1's fill and pair 3's pair both
  reference the same Polymarket token. V1 keys `held` per pair, which keeps a
  completed pair's siblings flat and tradable, but lets a sibling buy into an
  instrument the affected pair is unwinding and makes `sum(pair exposure)`
  double count. The worked example above is the contract: dedupe the breaker per
  `(venue, asset)` and allow one exit per `(venue, asset)`. The
  outcome-equivalence model is the first deferred follow-up.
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
  reliable.** Hyperliquid is one info call; Polymarket is one public,
  keyset-paginated positions walk for the Deposit Wallet, not one signed call
  per configured asset. They are off the order path and happen once.
- **Arm-flat is a hard v1 restriction.** Every restart after an incident begins
  with an operator flatten, even when the existing position is fully hedged; the
  position read refuses to arm otherwise. Adopting or valuing existing inventory
  is deferred with the outcome-equivalence model. That is the operational cost
  of having no seed valuation in v1.

## Key constants / config

| Item | Value |
|---|---|
| New core duty | `ExecutionClient.open_positions(asset_ids: Sequence[str]) -> Mapping[str, Decimal]` in `src/execution/client.py`; every requested asset present, 0 when flat |
| Hyperliquid position source | unsigned info `POST https://api.hyperliquid.xyz/info` `{"type": "spotClearinghouseState", "user": <eoa>}`; per `balances` entry whose `coin` is a requested `#<encoding>`, take `total` |
| Polymarket position source | public `GET https://data-api.polymarket.com/v2/positions?user=<deposit-wallet>&status=OPEN&limit=1000`, following `next_cursor`; take each row's `current_size` in shares; endpoint defaults hide archived markets and holdings under 0.1 shares |
| Seed failure | `ExposureSeedError(f"{venue} position seed failed: {exc}")` from `ArbExecutionService.run()`; `_arm_run` catches it with `ArmError`/`BalanceSeedError` → exit 1, `--arm refused before any order: ...` |
| Arm flatness | every configured asset must read `0`; nonzero -> `ExposureNotFlatError(f"{venue} holds {qty} of {asset}: flatten before arming")` -> exit 1 |
| Held quantities | confirmed buy -> `held += filled_size` and `cost_basis += filled_size × avg_price`; `unknown` leg -> `held += requested_size`, `cost_basis += requested_size × price`; error leg unchanged; confirmed sell -> `held -= filled_size`, `cost_basis -= filled_size × entry_price` (pre-sell VWAP); buys accumulate, never overwrite |
| Residual | `residual_i = max(0, held_i - min_j held_j)`; `entry_price_i = cost_basis_i / held_i` (fallback to the report `price`); pair exposure `sum(residual_i × entry_price_i)`; flat iff all residuals zero |
| Pair latch reason | `pair {id} holds unmatched exposure {exposure} USDC on {venue} {asset}: attempt skipped until the pair is flat` |
| Breaker rule | aggregate over distinct `(venue, asset)` of `max(residual_i × entry_price_i)` across pairs; `aggregate >= risk.max_unmatched_usdc` halts every armed attempt; clears only on a restart whose arm read finds every venue flat |
| Breaker reason | `circuit breaker: unmatched exposure {total} >= {threshold} USDC across pairs: trading halted until the venues confirm flat` |
| Completion rule | fresh book for every missing leg and `sum(entry_price of filled legs) + sum(live ask × residual of missing legs) < pair.target - pair.edge`; size = residual; IOC buy; passes the existing balance gate and reserves |
| Unwind rule | size = residual; IOC sell at the live best bid; limit floored at `entry_price - risk.max_exit_slippage`; `reduce_only=True` on Hyperliquid; at most one exit submission per `(venue, asset)` per run; no order when book missing/stale, floor breached, notional < 1 USDC on Hyperliquid, or venue rejects |
| Exit mode | `risk.exit_mode`: `"complete_else_unwind"` (default) or `"unwind"` |
| New config | optional, defaulted `[risk]`: `max_unmatched_usdc = "20"`, `exit_mode = "complete_else_unwind"`, `max_exit_slippage = "0.05"`, `exit_book_max_age_ms = "1000"`; strict TOML, positive values (`max_exit_slippage` non-negative); a config without `[risk]` uses the defaults, so spec 016 generated files keep loading |
| New event | `ExposureReport` in `src/strategies/arb_exec/models.py`, folder `exposure_report` |
| Exit leg side | `ExecutionLegReport.direction: Direction = "buy"` (additive column) |
| Book staleness | `now_ms - book.received_ts_ms > risk.exit_book_max_age_ms` means no book |

## Service topology (target state)

| Service | Extra state in/out coin | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | adds `held: dict[(pair_id, asset_id), Decimal]` and `cost_basis: dict[(pair_id, asset_id), Decimal]` (both empty after a flat arm), `pair_exposure: dict[pair_id, Decimal]`, `breaker_tripped: bool`, and `books: dict[(Venue, asset_id), Book]`; keeps the balance ledger, reservations, `attempt_seq` and the ledger lock unchanged; runs one extra book pump and keeps the existing TTL maintenance task | subscribes `(ArbSignal, Book)`; publishes `(ExecutionReport, ExposureReport)` |
| `HyperliquidExecutionClient` | gains `open_positions()` on the existing unsigned info call | unchanged elsewhere |
| `PolymarketExecutionClient` | gains `open_positions()` over the public profile Data API positions walk | unchanged elsewhere |
| `ParquetSink` | no code change; gains the `exposure_report` dataset from `PARQUET_MODELS` | unchanged |
| Telegram sink | no code change; gains one formatter registration | unchanged |

No new services. One new event type and one new dataset.

## Files touched

| File | Change |
|---|---|
| `spec/015-single-leg-exposure-safety.md` | new — this design and staged TODO |
| `src/execution/client.py` | add `open_positions` to `ExecutionClient` with its contract docstring |
| `src/venues/hyperliquid/execution.py` | implement `open_positions()` and a `parse_spot_positions()` sibling of `parse_spot_available()` |
| `src/venues/polymarket/execution.py` | implement `open_positions()` delegating to the positions module; drop the conditional balance-allowance parser and scale constant |
| `src/venues/polymarket/positions.py` | new — public Data API positions read: envelope structs, cursor walk and fail-closed parsing |
| `src/strategies/arb_exec/models.py` | add `ExposureReport`, its status/action literals and `ExecutionLegReport.direction` |
| `src/strategies/arb_exec/exposure.py` | new — pure helpers: held/cost-basis update from a report, residuals, per-pair and deduplicated aggregate exposure, completion profitability, latch/breaker decisions |
| `src/strategies/arb_exec/service.py` | change — arm flatness check in `run()`, exposure ledger and latch, breaker, `Book` pump and staleness, repair/exit handler, signed cash flow, `ExposureReport` publishing, docstrings |
| `script/arb_exec/config.py` | add defaulted `RiskConfig`/`ResolvedRisk` and `[risk]` resolution, pass it through `ResolvedArbExec` |
| `script/arb_exec/__main__.py` | wire `risk` into the service, register `ExposureReport` in `PARQUET_MODELS`, add the Telegram formatter/handler, extend the arm-refusal catch |
| `tests/test_arb_exec.py` | extend — exposure math, accumulated buys, latch skip text, deduplicated breaker halt + notify, completion-then-unwind, unwind floor/minimum/stale-book paths, one-exit-per-asset, unknown-leg no-action, arm refusal on nonzero positions, signed cash flow |
| `tests/test_hyperliquid_execution.py` | extend — offline `spotClearinghouseState` position parsing and coin mapping |
| `tests/test_polymarket_execution.py` | extend — offline positions-page parsing, cursor walk, zero-fill and pagination/transport failure cases |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify execution adapters,
the strategies, the configs, or any tests. The next task cannot begin until the
human reviews this spec and explicitly authorizes the first implementation task.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, including the flat-venue arm rule, per-pair residual math, the shared-leg worked example, complete-first/unwind-second repair, unknown-leg no-action, pair latch, manual (venue-confirmed) breaker reset, and the deferred outcome-equivalence work | Human confirms the exposure formula, the breaker dedupe and one-exit-per-asset rules as acceptable v1 conservatism, the exact repair bounds, and that no pair is ever latched by time or by the service's own estimate | — |
| 1 | Add `open_positions()` to both clients with offline parse tests, and make `ArbExecutionService.run()` read every configured asset and refuse to arm on any nonzero quantity (`ExposureSeedError` for a failed read, `ExposureNotFlatError` for held inventory); log every position read and every nonzero non-USDC Hyperliquid balance | Suite, `ruff format`, `ruff check` and `ty` pass; an armed short read on a flat account prints one line per configured asset with `0`, so the operator can confirm the Hyperliquid outcome-coin form and the Polymarket positions read; any nonzero testnet position exits 1 with `--arm refused before any order`; a failed position read also exits 1; trading behavior is unchanged (no latch, no exit orders yet) | `6c663a3`, `517ade4`, `74171e8` |
| 2 | Add accumulated ledger updates (held + cost basis), per-pair latch, deduplicated global breaker, `ExposureReport` (with Telegram + parquet registration) and the halt notification; no exit orders yet | A scripted one-leg attempt latches its pair and the next signal for it is `skipped` with the exposure numbers; a second pair still trades; a pair that completes `2 + 2` and then fills 2 more on one leg with an errored partner reports `held = 4 / 2` and latches; crossing `max_unmatched_usdc` halts every pair and publishes one `halted` exposure report, counting one shared token once; an arm with any held position is refused before any order; no pair is ever unlatched by elapsed time | `8cbf585` |
| 3 | Unwind only: `Book` pump, staleness gate, IOC sell at the bid with the price floor, `reduce_only` on Hyperliquid, venue-minimum handling, signed balance credit, and latch release on a confirmed flat exit | Offline tests prove one sell is submitted for exactly the confirmed residual, nothing is sold on a missing/stale book, below the floor or below 1 USDC, a partial sell keeps the latch, and the pair becomes tradable only after a confirmed flat exit; `exit_mode="unwind"` is the only mode | `26780f3` |
| 4 | Complete-first: add `max_exit_slippage`/`exit_mode` config, the live profitability test, the balance-gated completion buy, and unwind fallback; report both legs in `ExposureReport` | Offline tests prove a still-profitable pair is completed and never sold, an unprofitable pair unwinds, an unfunded completion falls back to unwind, and a partial completion leaves the residual latched; `--dry-run` remains unchanged | `bd5b0eb` |
| 5 | Final verification and retrospective | `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; the human reviews the retrospective and any papercuts | |

Each row is a separate permission gate. The human reviews and commits each
completed task before the next row begins; commit hashes are back-filled only
after the human commits.

## Deferred follow-up

- **Outcome-equivalence classes across pairs.** Spec 016's 12-pair set makes
  this the primary follow-up: every token is in two pairs, and a sibling can
  trade into an instrument another pair is unwinding. Derive outcome identity
  from the pair declarations (or the match card) and match exposure per outcome
  rather than per pair. Replaces the per-pair ledger, the breaker dedupe and the
  one-exit-per-asset rule with one shared position per real outcome.
- **Adopting positions at arm.** Read the venue position, value it at the live
  book, and either adopt it into the ledger or require an explicit operator
  `--adopt`. Removes the flatten-before-restart restriction; needs the
  outcome-equivalence model to avoid latching sibling pairs.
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

## Amendment log

- 2026-11-05 — Polymarket inventory source changed from one signed
  `GET /balance-allowance?asset_type=CONDITIONAL` per asset to one public,
  keyset-paginated `GET /v2/positions` walk (`src/venues/polymarket/positions.py`).
  The core duty, flat-arm rule, fail-closed seed and exposure ledger are
  unchanged; the endpoint's 0.1-share dust floor, archived-market exclusion and
  index lag are recorded in the risks above.
