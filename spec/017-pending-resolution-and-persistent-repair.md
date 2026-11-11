# spec: 017 — pending resolution and a persistent repair ladder — what we doing

## Overall task

Spec 015 built a repair that runs **once**, immediately after the attempt that
created the exposure, and decides what it may do from the **submission reply** of
each leg. On 2026-11-07 that made four arbitrage attempts unrecoverable, and the
operator had to hedge by hand. `TODO.md` already names the gap:

> looks like state still holds historical unbalanced exposure, i manually
> rebalanced twice, both on hyperliquid. so rebalance needs to be persistent and
> not a one attempt. break is when consistent attempt at matching fails and we
> have built a risk threshold usdc position, without hedge

### Incident record (`logs/arb_exec/2026-11-07*`)

Four armed attempts, all on one run armed at 17:42 local:

| UTC | pair | Hyperliquid leg | HL answer | Polymarket leg | PM answer |
|---|---|---|---|---|---|
| 12:35:01 | 2 | BUY `#249480` @ 0.35 | `IocCancel` | BUY HOME-NO @ 0.62 | `delayed` -> `pending` |
| 13:00:04 | 10 | BUY `#249500` @ 0.356 | `IocCancel` | BUY AWAY-NO @ 0.62 | `delayed` -> `pending` |
| 13:05:19 | 1 | BUY `#249481` @ 0.73022 | `IocCancel` | BUY HOME-YES @ 0.24 | `delayed` -> `pending` |
| 13:07:22 | 9 | BUY `#249501` @ 0.51819 | `IocCancel` | BUY AWAY-YES @ 0.46 | `delayed` -> `pending` |

Every Hyperliquid leg came back, verbatim and four times:

```
Order could not immediately match against any resting orders. asset=1002494xx
```

i.e. an IOC pinned **exactly on the detected top ask** never crossed: the level
had moved. The operator's own manual fills on the same assets, 1–2 cents higher,
prove the direction was fine and the price was not (`userFills`, read-only):

| UTC | coin | side | px | result at settlement |
|---|---|---|---|---|
| 12:43:08 | `#249480` | Buy 6 | 0.368 | +3.792 |
| 13:18:19 | `#249500` | Buy 6 | 0.358 | −2.148 |

Every Polymarket leg came back `status: delayed` (`execution.py:550-554`) and was
recorded as a `pending` leg **with no fill size**, although that body already
carries `makingAmount`/`takingAmount`.

What the repair then did, per pair, from `data/exposure_report`:

| pair | PM held | hedge ask | blended cost | gate | outcome |
|---|---|---|---|---|---|
| 1 | 9 @ 0.24 | 0.73022 | 0.97022 | pass | hedge IOC re-rejected (`IocCancel`) |
| 2 | 6 @ 0.62 | 0.35 | 0.97 | pass | hedge IOC re-rejected (`IocCancel`) |
| 9 | 5 @ 0.46 | 0.52322 | 0.98322 | blocked | unwind refused on `pending` |
| 10 | 6 @ 0.62 | 0.38222 | 1.00222 | blocked | unwind refused on `pending` |

Two independent findings, both fatal:

1. **`pending` is held but never sellable.** `exposure.py:65-73` counts it as
   held at the full request, while `_exit_refusal` (`service.py:1309-1313`) only
   trades `filled | partial`. So the residual latches and the remove-the-risk
   order is structurally refused: `no confirmed fill, residual 6 left latched`.
2. **Nothing ever looks again.** The repair is reachable only from the attempt
   that created the exposure (`service.py:840-841`); every later signal for a
   latched pair is skipped before `_execute` (`service.py:806-810`), and there is
   no maintenance loop for exposure, unlike balances. At 13:18 the market was
   back inside the edge (`0.62 + 0.358 = 0.978`); the service had no way to
   notice, and the operator's hand hedge captured what the machine could not.

Ground truth from the next arm's position seed: the two `delayed` Polymarket
orders on pairs 2 and 10 **did fill** (`= 6.0` and `= 6.0`), and the two on pairs
1 and 9 **never filled** (`= 0`). The ledger was wrong in both directions —
position invented (1, 9) and position it refused to touch (2, 10). The second arm
then died: `--arm refused before any order: polymarket holds 6.0 of 6943…`.

Note the two pairs the gate blocked (9, 10) were blocked at **`0.98322` and
`1.00222` against one ceiling of `target - edge = 0.98`**. The first was 0.3 of a
cent outside a threshold that had one value for the entire rescue; the second was
outside it and came back inside 18 minutes later. A single ceiling cannot express
"pay a little more each time the market refuses me".

This spec closes the loop with three changes:

1. **Resolve an unresolved leg against the venue.** Read the CLOB's own order
   status for the order hash we already hold — before the attempt is reported,
   and again on **every repair pass** — so a leg that was `delayed`, or that is
   still resting at one deadline, is either a real holding or nothing at all
   before any repair decision is made.
2. **Let the latch act on a reconciled holding.** A leg the venue's position read
   proves is held may be completed or sold; a leg proven absent stops stranding
   its pair.
3. **Make repair persistent and graded.** The immediate repair stays as the fast
   path, and a repair loop keeps re-evaluating every latched pair on an interval
   through a **ladder of accepted repair costs** — three attempts, each allowed a
   slightly worse price than the last, ending at break-even. The ladder is a
   config array, so permitting a repair **at a small loss** later is a config
   change, not a code change.

No price cushion is applied to orders in this spec. The ladder replaces it: a
bounced IOC is retried on the next pass at the **refreshed** touch, which is what
the cushion was standing in for.

## Adjacent tasks (out of scope)

- **Entry price cushion / crossing the ask on an entry.** Deferred. Entries keep
  pricing at the detected top ask, exactly as today.
- **Hedging a leg while its partner is still in flight.** Still post-hoc: the
  repair acts on a settled attempt only.
- **Cancelling orders.** No cancel, no reprice of a resting order, no
  cancel-on-timeout beyond the resolve reads. `cancel_by_cloid` remains a
  reconciliation tool, not part of this loop.
- **Outcome-equivalence classes across pairs** (deferred by spec 015). The
  ledger stays keyed per `(pair_id, asset_id)`; sibling pairs can still trade
  into one instrument.
- **Adopting a position at arm.** A restart still requires a flat account.
- **Depth walking, order splitting, or repricing through the book.**
- **Fee, rebate and slippage PnL accounting.**
- **Allowance repair, transfers, top-ups.**
- **Any change to detection, sizing, the planner's gates, the balance gate or
  its reservations.**

## Design decisions

- **`delayed` is an accepted order with provisional amounts, not a blank.**
  `parse_order_response` keeps mapping `delayed` -> `pending`, and additionally
  fills `OrderResult.filled_size` / `avg_price` from `takingAmount` /
  `makingAmount` (buy: shares = `takingAmount`, USDC = `makingAmount`; sell: the
  reverse), the same fixed-math scaling `_filled_size` already uses. These are
  **provisional**: the resolve read below is authoritative, and the ledger takes
  the resolved numbers whenever it has them. If the exchange echoes the request
  rather than a fill, the provisional figure is wrong and the resolve read
  corrects it — that ordering is the whole reason the read exists.
- **A resolve capability, not a new core duty.** Only Polymarket has a post-hoc
  order-status read, and Hyperliquid's IOC resolves synchronously inside
  `place_order`. So this is an optional seam, following `CloidCancellable`:

  ```python
  @runtime_checkable
  class OrderResolvable(Protocol):
      async def resolve_order(self, oid: str) -> OrderResult: ...
  ```

  `PolymarketExecutionClient` implements it over one signed
  `GET /data/order/{orderID}`; the service probes `isinstance(client,
  OrderResolvable)` and leaves venues without the capability untouched.
- **Resolve before publish, and on every repair pass.** `_execute` gains one
  step between `_attempt` and `_detect_exposure`: every leg that is still
  unresolved **and carries an order id** is resolved, and the resolved legs
  replace those in the report that is then published and applied to the ledger.
  The predicate is set membership plus the oid, never a hard-coded list of status
  names:

  ```python
  leg.status in UNRESOLVED_LEG_STATUSES and leg.oid_text is not None
  ```

  which today means `pending` and `resting`. Writing it as the set means a status
  added to `UNRESOLVED_LEG_STATUSES` later is resolved rather than stranded, and
  the oid clause is what excludes `unknown`: `_ambiguous_leg` builds that status
  from a raised submission, so it carries a cloid and **no oid**, and there is
  nothing to resolve. A `resting` leg is not terminal — a `LIVE` answer at one
  deadline can be `MATCHED` at the next — so resolving only `pending` would leave
  the `resting` hold in the ledger, refused by both `_completion_candidates` and
  `_exit_refusal`, and strand the pair forever.

  The **same** routine runs at the top of every repair pass. Resolution is
  therefore a per-pass precondition of the repair decision, not a one-shot
  afterthought. Because the repair decision reads the *stored* trigger's legs
  (`trigger_legs`), the resolved legs must replace the legs of the report held in
  `_latched_trigger`, not a throwaway copy — and `ExecutionReport` is
  `frozen=True`, so that means `msgspec.structs.replace(report, legs=...)`,
  updated once per pass. A per-pass resolve that only rewrites a local variable
  leaves the ladder refusing on the original `pending` forever.
- **Bounded resolve polling per call.** Up to `risk.pending_resolve_attempts`
  reads spaced `risk.pending_resolve_interval_ms` apart (default 3 x 250 ms, so
  at most ~0.75 s added to one attempt, off the other pairs' path because
  attempts are already per-pair tasks). The first terminal status wins; the
  deadline itself is not a failure, it is a `resting` leg, which the next pass
  will look at again.
- **CLOB status mapping.** `MATCHED` -> filled at `size_matched`; `CANCELED`,
  `INVALID`, `CANCELED_MARKET_RESOLVED` -> filled/`partial` at `size_matched`
  when it is above zero, otherwise `error` carrying the status text; `LIVE` after
  the deadline -> `resting` holding the whole request. A resolved result is
  assembled as a normal `OrderResult` and run through the existing `_leg_status`,
  so a short `size_matched` still downgrades to `partial` with no new rule.
- **Provisional holds are reversed, not guessed at.** A `pending`/`resting` leg
  is still held conservatively at its full request (spec 015's rule, which keeps
  an ambiguous exit from looking flat), but the contribution is now recorded as
  `self._provisional[(pair_id, asset_id)] = (size, cost)`. When resolution
  reports a terminal state the provisional entry is consumed exactly once and
  re-applied at the resolved size and price: a leg that never filled removes its
  phantom holding, and a leg that filled partially keeps only what it filled.
  Without this reversal a resolved pair could not go flat. This holds for a
  `resting` leg exactly as for a `pending` one, since both are held at the full
  request. The reversal is **idempotent while the answer is non-terminal**: a
  leg that resolves `LIVE` again on the next pass is still `resting`, so that
  pass neither consumes nor re-applies — one entry per `(pair_id, asset_id)`,
  overwritten in place, consumed only on a terminal status. A second
  apply-on-top-of-apply would subtract a position that is really there.
- **A resolved `pending`/`resting` leg is no longer special.** Once resolution
  has run, neither status reaches the repair decision, so `_exit_refusal`'s
  `filled | partial` rule stays as strict as it is today. That rule is not
  loosened.
- **Reconciled holdings may be traded.** A latched leg is sellable when, in
  addition to the reply rule, the leg's venue client (`open_positions`) reports a
  nonzero holding for that exact `(venue, asset)`. This is a **read on the repair
  path only**, used as evidence, never to overwrite the whole ledger: spec 015's
  "local accounting is authoritative intra-run" still holds for ordinary fills,
  and the lag race it guarded against cannot apply because the read happens after
  the attempt settled, on a pair already proven unmatched. The evidence is
  **one-directional**: nonzero proves a holding, zero only fails to prove one
  (see the reconcile risk below), so a zero or failed read leaves the pair latched
  exactly as today. The read covers what resolution cannot: it is the only
  evidence available for an `unknown` leg, which has no oid to resolve. It
  applies to a leg whose reply is `pending` **or** `resting`; without `resting`,
  the resolve step above would produce legs that resolution cannot clear and
  reconcile would not vouch for.
- **Repair is a ladder, and the ladder is the budget.** `risk.repair_costs` is an
  ordered array of ceilings (default `["0.98", "0.99", "1.00"]`). Attempt `i`
  (1-based) may complete the pair only when the blended per-contract completion
  cost is **strictly below** `repair_costs[i-1]`. The first attempt runs
  immediately after the attempt settles — the existing fast path, now graded by
  `repair_costs[0]` instead of `pair.target - pair.edge` — and the rest run from
  the repair loop at `repair_interval_ms` apart. There is no separate
  `repair_retries` knob: **the length of the array is the number of attempts**,
  so the count and the ceilings can never drift apart, and "3 retries" is three
  entries. A ceiling above `1.0` accepts a deliberate loss on the pair; the
  default stops at break-even.
- **Why graded rather than one ceiling.** The incident's blocked pairs were
  `0.98322` and `1.00222` against a single `0.98`. A ladder lets the first pass
  insist on the entry edge, the second concede a cent, and the third accept
  break-even — which is exactly the decision a human made by hand when the market
  came back to `0.978`.
- **The unwind stays the fallback inside every pass.** `complete_else_unwind`
  keeps its meaning per attempt: if the completion is refused by that attempt's
  ceiling, unfunded, rejected or short, the over-held confirmed side is sold at
  the live bid under the existing floor, `reduce_only` on Hyperliquid and the
  same one-exit-per-instrument rule. The ladder governs the completion ceiling
  only; the unwind does not become more permissive with the ladder.
- **One exit per instrument per run still holds.** `self._exited` is unchanged,
  so the ladder can repeat a *completion buy* on later passes but never a second
  sell of the same `(venue, asset)`.
- **A partial pass consumes its attempt.** If a completion or unwind fills short
  and the pair stays latched, that pass counts as used; the budget is not
  refreshed. Otherwise a repeatedly partial fill would loop forever.
- **Ladder state is scoped to one exposure episode.** The fast path *is* rung 1:
  it sets `_repair_attempts[pair_id] = 1` and stores the trigger, so the loop's
  first tick is rung 2 and a pair never receives a fourth attempt. When a pass
  observes the pair flat — by completion, by unwind, or by resolution — it pops
  both `_repair_attempts[pair_id]` and `_latched_trigger[pair_id]` in the same
  synchronous step that records flat, so a later incident on the same pair starts
  again at rung 1. A second incident inheriting a spent budget would be silent and
  wrong. `_exited` is **not** cleared by any of this: it is per `(venue, asset)`
  per run by design, and it is what makes the second sell impossible.
- **One pass at a time per pair, and the unlatch is the last step.** Two gates,
  both needed. The loop skips any pair whose `_inflight` task is not done — which
  covers the fast path, since it runs inside `_execute`'s task — and never starts
  a second pass for a pair whose previous pass is still running: it awaits each
  pass before moving on, and holds a per-pair `_repairing: set[int]` marker for
  the duration. The second gate covers the window the first cannot: the pass
  applies its legs to `_held` *before* `await self._apply_cash(...)`, so a latch
  dropped at the moment the pair looks flat would let a fresh signal through
  `_blocked_reason` while this pass is still suspended on cash — and
  `_balance_gate` would then reserve against a stale balance, a double-spend, not
  merely a double buy. So `_blocked_reason` also refuses a pair in `_repairing`
  ("repair pass in flight"), the marker is held across the cash apply, and the
  ladder state is dropped as the pass's final synchronous step. `_dispatch` keeps
  refusing a latched pair as it does today.
- **A pass reports only when it changes what the operator can do.** A pass
  leaves the pair flat -> it publishes its one `ExposureReport`
  (`completed`/`unwound`). A pass is the terminal rung and the pair is still
  latched -> it publishes the one `failed` report. Every other pass is a log line
  only: `repair attempt {i}/{n} ceiling {ceiling}: {refusal}`. Publishing
  `failed` on every latched pass would emit one report per rung and contradict
  the "exactly one `failed`" criterion; publishing nothing at all would hide the
  recovery.
- **The action names the mechanism that ended the exposure.** Flat with at least
  one exit leg submitted this pass is `unwound`. Flat with no exit leg is
  `completed` — whether a completion buy leveled the pair or a resolution proved
  the leg was never held, with `legs=[]`, `exposure_after=0`, `error=None` and
  `status="flat"`. Not flat is `failed`. `completed` therefore means *this pass
  left the pair flat without submitting a sell*, and `unwound` means *it left the
  pair flat by selling*; the identity survives both the phantom-cleared-on-pass-2
  case and the resolved-partial-rotates-the-hold case. This is behaviour
  preserving: today `_repair` is only reached when `_detect_exposure` returned a
  report, so *flat + no legs + no exits* is unreachable, and the new rule only
  decides the case that is new. No new `action` value is added.
- **The loop bypasses the breaker and the latch gate.** A repair reduces
  exposure; refusing it because the breaker tripped would be perverse. The loop
  calls the same repair routine as the fast path, and every completion buy still
  passes through the balance gate.
- **Exhaustion is an explicit event, not silence.** When the ladder is spent and
  the pair is still latched, one final `ExposureReport` with action `failed` is
  published, its `error` prefixed with the budget derived from the config, never
  from a literal:

  ```python
  f"repair attempts exhausted ({used}/{total}): operator action required: flatten ..."
  ```

  where both numbers come from `len(self._risk.repair_costs)` (they are equal by
  construction, which is exactly why a hard-coded `3/3` would lie the first time
  the array is edited). The same step removes the pair from the loop's watch set,
  so it is not re-attempted, not re-resolved and not re-published every interval:
  after exhaustion the pair is terminal for the run. The phantom then stays
  latched until the operator flattens at the venue, which is fail-closed and
  consistent with "no further attempts, no timers".
- **Reports carry the truth.** `ExecutionReport` keeps one report per fired
  signal and now carries resolved leg numbers. `ExposureReport` keeps its current
  fields; the attempt number and its ceiling appear in the **pass log line** and
  in the exhaustion report's `error`, rather than in new columns, so the
  `exposure_report` dataset schema does not change.
- **Observation mode is unaffected.** No clients -> no resolution, no ladder, no
  loop. `--dry-run` output is byte-identical.

## Known execution risks

- **Every pass still prices on the touch.** With no cushion, a completion buy
  sits exactly on the live ask and can bounce again, which is precisely what
  happened on 2026-11-07 to pairs 1 and 2. Three passes give three chances at a
  refreshed price, not a guaranteed fill. If the ladder proves too bouncy in
  practice, a cushion becomes the next change — that is why it is deferred rather
  than dropped.
- **The ladder can be spent quickly.** Three passes at 2 s cover ~4 s of market
  movement after the immediate attempt. The 13:18 recovery in the incident was 18
  minutes later. The ladder turns a permanent stall into a prompt automatic
  rescue; it does not remove the need for the Telegram escalation when the window
  is missed.
- **The top ladder rung is a decision about risk appetite.** At `1.00` a rescue
  is break-even under perfect execution and a small loss after any slippage; a
  rung above `1.00` is an explicit acceptance of loss. The default never accepts
  one, and `repair_costs` must be reviewed whenever it is raised.
- **A ladder whose entries are not increasing is a misconfiguration.**
  `resolve` rejects an empty array and any entry below its predecessor, so "the
  third attempt is stricter than the first" cannot be expressed.
- **`delayed` amounts may echo the request.** The CLOB doc does not say whether
  `makingAmount`/`takingAmount` on a `delayed` body are matched or requested
  amounts. Treating them as a fill would overstate the position. The resolve read
  is authoritative for that reason; if a run ever shows a resolved size smaller
  than the provisional one, the provisional value must never be trusted alone.
- **The resolve read can lag a fill.** `GET /data/order` is the CLOB's own view,
  but a fill that lands between the read and the ledger update is not seen until
  the next repair pass, at most `repair_interval_ms` later. This is a further
  reason resolution runs per pass.
- **Reversing a provisional hold is the one place the ledger can go wrong.**
  Consuming a provisional entry twice would remove a real position, and not
  consuming it leaves a phantom one. The entry must be popped in the same
  synchronous step that re-applies the resolved contribution, before any `await`,
  exactly like the rest of the exposure update — and only on a **terminal**
  answer, because re-applying on a second `resting` answer subtracts a position
  that is really there.
- **`LIVE` on a FAK is an anomaly we do not cancel.** A fill-or-kill order should
  never rest. If the resolve read returns `LIVE` after the deadline, the leg is
  reported `resting`, its whole request is held conservatively and the order
  keeps resting at the venue. Surfacing it loudly is the correct v1 behaviour,
  and the next pass resolves it again rather than treating `resting` as final.
- **A reconciled `resting` leg can still fill after its sell.** An unfilled
  `LIVE` order is absent from `/positions`, so a nonzero read on a `resting` leg
  means it did fill — but the order may still be live at the venue and fill again
  after the exit is submitted. This spec does not cancel, so that extra position
  would appear on the next pass and may find the ladder already spent. It is the
  honest cost of resolving by evidence instead of by cancel.
- **A zero holding read is not proof of flat.** `open_positions` is the Data API
  `/v2/positions` walk with `status=OPEN`, which applies a 0.1-share dust floor
  and drops archived markets. A sub-0.1 residual, an archived or near-resolved
  market, and any asset the endpoint does not list all read `0` while the token
  is still held. So a nonzero read **proves** a holding and a zero read only
  **fails to prove** one: zero stays latched and escalates. That is the safe
  direction, and it must not later be read as "nonzero -> sellable" implying
  "zero -> flat". The read is also account-wide per `(venue, asset)` rather than
  per pair, so a nonzero can be a sibling pair's holding; it is only used to
  permit selling the quantity the ledger already attributes to *this* pair, which
  keeps the dependency inside the deferred outcome-equivalence work.
- **A holding read is not a fill price.** `open_positions` returns quantity, not
  cost. For a leg resolved from a position read rather than a fill, the cost
  basis falls back to the order's limit price, which overstates the loss on a
  sell decision — conservative, and the exit floor is computed from it.
- **The rescue ceiling permits a losing pair once the ladder is extended.**
  Completing at `1.01` against a `1.00` payout is a deliberate loss that bounds
  an unbounded directional risk; the ceiling bounds the *price*, not the outcome.

## Key constants / config

| Item | Value |
|---|---|
| Resolve seam | `@runtime_checkable class OrderResolvable(Protocol)` in `src/execution/client.py` with `async resolve_order(oid: str) -> OrderResult`; implemented by `PolymarketExecutionClient` only; probed with `isinstance` |
| Resolve source | signed `GET https://clob.polymarket.com/data/order/{orderID}`; fields `status` (`LIVE`, `INVALID`, `CANCELED_MARKET_RESOLVED`, `CANCELED`, `MATCHED`), `size_matched`, `original_size`, `price`, `side` (all decimal strings in shares, no 1e6 scaling) |
| Resolve timing | before the attempt report is published, **and again at the top of every repair pass** |
| Resolve scope | every leg with `status in UNRESOLVED_LEG_STATUSES` **and** an `oid_text` — today `pending` and `resting`; `unknown` carries a cloid and no oid, so it is never resolved. Resolved legs replace the legs of the report held in `_latched_trigger` (`msgspec.structs.replace`, `ExecutionReport` is frozen) |
| Resolve polling | `risk.pending_resolve_attempts = "3"`, `risk.pending_resolve_interval_ms = "250"`; first terminal status wins, deadline means `resting` |
| CLOB status map | `MATCHED` -> filled at `size_matched`; `CANCELED`/`INVALID`/`CANCELED_MARKET_RESOLVED` -> filled/`partial` at `size_matched` when `> 0`, else `error` with the status text; `LIVE` after deadline -> `resting` holding the whole request |
| `delayed` body | keep `pending`, additionally `filled_size` from `takingAmount` (buy) / `makingAmount` (sell) over `10^6`, `avg_price = making / taking` (buy) — provisional only |
| Provisional hold | `provisional[(pair_id, asset_id)] = (size, cost)`, for `pending` **and** `resting`; overwritten in place while the answer is non-terminal; consumed exactly once on a terminal status, replacing the hold with the resolved size and price |
| Repair ladder | `risk.repair_costs = ["0.98", "0.99", "1.00"]`: non-empty, non-decreasing decimal strings, each `> 0`; attempt `i` may complete only when the blended per-contract cost is **strictly below** `repair_costs[i-1]`; **array length = attempts per pair per run** |
| Ladder rungs | default rung 1 = the previous `target - edge` (0.98), rung 2 = 0.99, rung 3 = break-even (1.00); any rung above `1.0` accepts a deliberate loss on the pair |
| Ladder lifecycle | the fast path consumes rung 1; rung and trigger are popped the moment a pass observes the pair flat, so the next incident restarts at rung 1; `_exited` is never cleared |
| Repair interval | `risk.repair_interval_ms = "2000"` between passes; attempt 1 is immediate after the attempt settles |
| Attempt budget | one pass per ladder rung; a pass that completes or unwinds partially still consumes its rung |
| Per-pair concurrency | the loop skips a pair whose `_inflight` task is not done and holds `_repairing: set[int]` across the whole pass, cash apply included; `_blocked_reason` refuses a pair in `_repairing` |
| Publish rule | a pass publishes only when it leaves the pair flat or is the terminal rung; every other pass logs `repair attempt {i}/{n} ceiling {ceiling}: {refusal}` |
| Action rule | not flat -> `failed`; flat with >= 1 exit leg -> `unwound`; flat with no exit leg -> `completed` (`legs=[]`, `exposure_after=0`, `error=None`, `status="flat"`). No new `action` value |
| Reconcile source | `ExecutionClient.open_positions([asset])` on the repair path when a leg's reply is `pending` **or** `resting`; nonzero -> sellable; zero or a failed read -> **no conclusion**, stays latched (0.1-share dust floor, archived markets excluded) |
| Exhaustion report | `ExposureReport` action `failed`, `error` begins `repair attempts exhausted ({used}/{total}): operator action required: flatten ...`, both numbers derived from `len(risk.repair_costs)`; the pair then leaves the loop's watch set |
| Actions after exhaustion | none — no attempt, no resolve, no timer; the pair stays latched until the operator flattens and the run restarts |
| Unchanged | `risk.max_unmatched_usdc = "20"`, `risk.exit_mode = "complete_else_unwind"`, `risk.max_exit_slippage = "0.05"`, `risk.exit_book_max_age_ms = "1000"`, `execution.leg_notional_target`, `execution.max_signal_age_ms`, `execution.balance_refresh_ms`; entries price at the detected top ask; one exit per `(venue, asset)` per run |
| Config shape | all new keys optional with the defaults above and resolved in `script/arb_exec/config.py`; `script/arb_config/render.py` emits them in generated configs |

## Service topology (target state)

| Service | Extra state | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | adds `_provisional: dict[(int, str), tuple[Decimal, Decimal]]`, `_repair_attempts: dict[int, int]`, `_latched_trigger: dict[int, ExecutionReport]` and `_repairing: set[int]`; runs one extra repair-loop task beside the balance TTL task; keeps the ledger, reservations, latch, breaker and books unchanged | unchanged subscriptions; unchanged publications |
| `PolymarketExecutionClient` | implements `OrderResolvable` and keeps a provisional fill on a `delayed` reply | unchanged elsewhere |
| `HyperliquidExecutionClient` | no change (IOC resolves synchronously) | unchanged |
| `ParquetSink` / Telegram | no change; no new dataset, no new formatter | unchanged |

No new services, no new event types, no new datasets, and no change to the
planner.

## Files touched

| File | Change |
|---|---|
| `spec/017-pending-resolution-and-persistent-repair.md` | new — this design and staged TODO |
| `src/execution/client.py` | add the `OrderResolvable` runtime-checkable capability protocol |
| `src/venues/polymarket/execution.py` | keep `delayed` -> `pending` with provisional amounts; add `resolve_order()` over `GET /data/order/{orderID}` plus its fail-closed parser |
| `src/strategies/arb_exec/exposure.py` | pure helpers for the provisional hold and its reversal |
| `src/strategies/arb_exec/service.py` | resolve every unresolved leg with an oid before publishing and on every repair pass, rewriting the stored trigger; provisional reversal; reconciled sellability; `_repair_loop`, `_repair_attempts`, `_latched_trigger`, `_repairing`; the `repair_costs` ladder; the action rule; exhaustion report; docstrings |
| `script/arb_exec/config.py` | `RiskConfig.repair_costs`, `repair_interval_ms`, `pending_resolve_attempts`, `pending_resolve_interval_ms`; resolution and validation (non-empty, non-decreasing) |
| `script/arb_config/render.py` | emit the new `[risk]` keys in generated configs |
| `script/arb_exec/epl_lee_tot.toml` | regenerate (or hand-add) the new keys once the generator is updated; the file still loads without them via defaults |
| `tests/*` | extend the existing suites for the resolve mapping, the provisional reversal, the ladder ceilings and the attempt budget |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify the execution
adapters, the strategies, the configs or any test. The next task cannot begin
until the human reviews this spec and explicitly authorizes the first
implementation task.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, especially the `repair_costs` ladder as the attempt budget, the default rungs `0.98 / 0.99 / 1.00`, 2 s between passes, provisional-hold reversal, resolution running on every pass, the action rule, and exhaustion being terminal for the pair | Human confirms the three rungs and that the array length is the retry budget, that a rung above `1.0` is the only way to permit a loss, that no price cushion lands in this spec, that a resolution-only clear is `completed` with empty legs (no new `action` value), that exhaustion ends the pair for the run, and that only a flat or a terminal pass publishes | — |
| 1 | Resolve pending legs: provisional amounts on a `delayed` reply, the `OrderResolvable` seam, `PolymarketExecutionClient.resolve_order`, the resolve step between `_attempt` and `_detect_exposure`, and the per-pass resolve of every unresolved leg with an oid | On a live armed attempt that returns `delayed`, the published `ExecutionReport` shows a resolved leg (`filled`/`partial` with a real `filled_size`, or `error` naming the cancel) instead of `pending`; one log line per resolved order id states the CLOB status and the resolved size; a leg still `LIVE` at the deadline is `resting` and the **next** pass resolves it again to a terminal status with the ledger corrected, rather than reporting `resting` forever; a resolve transport failure leaves the leg `pending` and latches exactly as today; `--validate` and `--test-alert` unchanged | `255fd82` |
| 2 | Provisional hold reversal plus reconciled sellability: a resolved leg replaces its provisional hold, and a latched leg whose venue position read proves a holding may be completed or sold | Recreating the 2026-11-07 shape on a testnet pair, the leg that answered `delayed` and then never filled clears its phantom exposure and its pair unlatches, publishing one `completed` report with `legs=[]`, `exposure_after=0` and no error; the leg that filled is completed by the repair (`action=completed`, non-empty legs) or unwound (`action=unwound`); no `failed ... no confirmed fill` appears for either; a `pending` leg whose position reads zero leaves the pair latched as before; a second `resting` resolve does not subtract the hold twice | `c6dfa15` |
| 3 | Persistent graded repair: the repair loop, the per-pair rung budget, the `repair_costs` ceilings replacing `target - edge`, resolution at the top of each pass, the publish rule and the exhaustion report | A latched pair logs one pass per rung (`repair attempt 1/3 ceiling 0.98` ...), publishes nothing while it stays latched, completes on the pass whose ceiling the market satisfies, and after the final rung publishes exactly one `failed` report whose error begins `repair attempts exhausted (3/3): operator action required`, on Telegram and in parquet, and nothing further on subsequent ticks; a pass that fills partially consumes its rung; a tripped breaker does not block a repair; a pair cannot be repaired twice at once nor re-enter while its pass is still applying cash; no second sell of one instrument occurs; raising the last rung to `1.01` makes an otherwise-unreachable pair complete; `--dry-run` is byte-identical | `3b36d19` |
| 4 | Final verification and retrospective | `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` and `uv run python -m unittest discover -s tests` all pass; the operator reads the retrospective and any new `PAPERCUTS.md` entries | — |

Each row is a separate permission gate. The human reviews and commits each
completed task before the next row begins; commit hashes are back-filled only
after the human commits.

## Deferred follow-up

- **A price cushion on entries and completions**, once the ladder's bounce rate
  on the touch is measured. The ladder retries at a refreshed price; a cushion
  would buy the first attempt more room instead.
- **Cancel a `LIVE` fill-or-kill order** instead of holding it conservatively,
  once the cancel path is in scope.
- **Fill-accurate resolution from `/data/trades`**, so a resolved partial leg
  carries its true average price rather than the order's limit.
- **Outcome-equivalence classes across pairs** (spec 015's first follow-up), so
  the latch and the breaker can reason about one real outcome instead of a pair's
  legs.
- **Adopting positions at arm**, which also removes the flatten-before-restart
  restriction that made the 2026-11-07 recovery manual.
- **A longer-horizon exposure monitor** that keeps watching a latched pair for
  minutes, not seconds, with operator-configured escalation.

## Amendment log

- 2026-11-10 — First draft: break-even rescue ceiling (`max_repair_cost`), a
  fixed 3-retry budget and a 1-tick price cushion on every buy.
- 2026-11-10 — Revised before approval: the cushion is dropped and deferred;
  the single ceiling and the separate retry count are replaced by the
  `repair_costs` ladder (array length = attempt budget, default
  `0.98 / 0.99 / 1.00`), so a repair at a small loss is a config change; and
  pending resolution is moved from a one-shot pre-publish step to a per-pass
  precondition, backed by reversal of the provisional hold.
- 2026-11-11 — Pre-implementation review (`review/002-spec017-pending-resolution-review.md`),
  six gaps settled. Resolution covers every leg with `status in
  UNRESOLVED_LEG_STATUSES` and an oid (`pending` **and** `resting`), not only
  `pending`, because a `LIVE` answer left in the ledger was refused by both the
  completion and the exit rule and stranded the pair; the resolved legs replace
  the stored trigger's legs (`ExecutionReport` is frozen). A pass that clears by
  resolution publishes `completed` with empty legs, and the action rule is stated
  once for every mechanism. The exhaustion prefix is derived from
  `len(repair_costs)`. Ladder state is scoped to one exposure episode — rung 1 is
  the fast path, the state is dropped the moment a pass observes the pair flat,
  `_exited` never is — and exhaustion removes the pair from the watch set so it
  is not re-attempted or re-published. A per-pair `_repairing` marker joined the
  `_inflight` gate, and both are held across the cash apply because the legs hit
  `_held` before the `await`. Reconcile is stated as one-directional evidence and
  extended to `resting` legs. The per-pass publish rule is now explicit, which is
  what makes "exactly one `failed`" true.
