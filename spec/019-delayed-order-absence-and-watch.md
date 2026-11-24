# spec: 019 — delayed order absence and a watched spent pair — what we doing

## Overall task

Spec 017 taught the repair to resolve an unresolved leg against the venue. On
2026-11-14 that machinery met an answer it cannot parse and turned a harmless
rejection into an unhedged position reported as flat.

### Incident record (2026-11-14 22:40:20 local, `script/arb_exec/unl_geo_hun.toml`, `--arm`)

Pair 1 (cross-venue long HOME WIN YES on Polymarket + HOME WIN NO on `#312591`,
Georgia vs. Hungary), one attempt, 8 contracts:

| leg | request | venue answer | leg status |
|---|---|---|---|
| Polymarket HOME WIN YES | BUY 8 @ 0.25 (2.00 USDC) | `POST /order` -> `status: delayed`, `orderID 0xfbeaa3f1…c886` | `pending` |
| Hyperliquid `#312591` | BUY 8 @ 0.72362 (5.789 USDC) | `Order could not immediately match against any resting orders.` | `error` |

What followed, in Telegram and in the ledger:

1. `EXEC pair 1 unknown`: polymarket `pending` (held provisionally at 2.00),
   hyperliquid `error` (0 fill).
2. `EXPOSURE pair 1 detected/unknown: before=0 after=2.00`.
3. `EXPOSURE pair 1 completed/flat: before=2.00 after=0` — with one leg:
   `hyperliquid #312591: buy filled price=0.735 size=8 filled=8.0@0.735`.

The 5.88 USDC Hyperliquid buy in step 3 was a **repair completion**, and it
existed only because the ledger believed the Polymarket leg held 8 contracts.
Rung 1 refused it (blended cost 0.985 vs ceiling 0.98) and refused the unwind
(the Polymarket position read was 0, so the holding was unproven); rung 2 at
ceiling 0.99 accepted 0.985, bought the Hyperliquid side, saw both legs level,
published `completed/flat` and unlatched the pair.

Read-only ground truth, taken afterwards with the operator's own credentials:

```
GET /data/order/0xfbeaa3f1…c886   -> 200, body: null      (no order record)
GET /data/orders?id=0xfbeaa…      -> {"data": [], "count": 0}   (not resting)
open_positions(HOME WIN YES)      -> 0
available_balance()               -> 33.627366 USDC       (the 2.00 was never spent)
```

So the Polymarket leg never filled and never rested, the run nevertheless
reported a matched flat pair, and the account was left long 8 × `#312591` at
0.735 with no hedge. The operator reconciled that by hand (a 25-cent limit buy on
the Polymarket YES leg).

### Root cause

`GET /data/order/{orderID}` answers `200` with a **`null`** body when the CLOB has
no record of the order. `parse_order_status` (`polymarket/execution.py:607`)
raises `ExecutionError: unexpected order status shape: None`, `_read_order`
(`service.py:1040-1048`) treats that as a failed read, and the leg keeps
`pending` forever. Resolution — the whole point of spec 017 — can never reach a
terminal answer for an order the CLOB does not hold, so the provisional hold is
never cleared. On every pass the ladder then saw a phantom 8 contracts as real
inventory.

### Why a repair could act on it

`_completion_candidates` (`service.py:1375-1386`) requires an established outcome
**only for the leg it is about to buy**. The leg that already "holds" quantity —
here the Polymarket phantom — is never checked. The pair was levelled against a
hold no venue ever confirmed, and `_drop_provisional` (`service.py:1320`) then
discarded the only record that the hold had never been verified.

This is the pre-017 failure mode with the sign flipped: not "a phantom that can
never be cleared", but "a phantom that is quietly matched with a real buy".

### The five changes

1. **An unresolved leg never levels a pair.** A pair may be completed only when
   every leg of the triggering attempt has an established outcome. Fail-closed
   floor; this is the hotfix and it ships alone first.
2. **A missing order record is a terminal answer, once it is old enough.** A
   `null` status body becomes an explicit *absent* result rather than a read
   failure, and absence clears a provisional hold only after
   `risk.unresolved_grace_ms` **and** a zero venue position read — evidence in
   conjunction, never either alone.
3. **A spent pair keeps watching.** Exhaustion stops trading, not resolving: the
   pair stays in the resolve set (never re-priced, never traded) so a late venue
   answer can still clear it and unlatch it without a restart.
4. **An anomalous live fill-or-kill order is cancelled.** `LIVE` on a FAK is a
   venue anomaly; after the same grace the run cancels it once and reports it,
   instead of holding a phantom that can fill at any time — including after a
   restart has forgotten it.
5. **Reports carry the truth.** The exhaustion text must distinguish a proven
   holding from nothing proven, and a completion whose basis included an
   unresolved leg must say so, because the message in the incident read exactly
   like a hedged pair.

## Adjacent tasks (out of scope)

- **Entry and completion price cushion.** Still deferred from spec 017.
- **Fill-accurate resolution from `/data/trades`**, so a resolved partial leg
  carries its true average price.
- **Adopting an existing position at arm.** A restart still requires a flat
  account.
- **Outcome-equivalence classes across pairs** (spec 015's deferred item).
- **`delayed` replies that omit their amounts.** This incident's `delayed` body
  carried neither `makingAmount` nor `takingAmount` (`filled=-@-`), so the
  provisional hold was pure request notional at the limit price. Spec 017 assumed
  those amounts exist. Behaviour is already safe (the hold is conservative);
  only the docstring promise is wrong. Recorded, not changed here.
- **Depth walking, order splitting, repricing through the book.**
- **Any change to detection, sizing, the planner's gates, the balance gate or
  its reservations.**
- **Fee, rebate and slippage PnL accounting.**

## Design decisions

- **A veto over the whole attempt, not over the bought leg.** The completion
  gate currently inspects only the legs it is about to buy. The new rule is
  symmetric and simpler to reason about: if **any** leg of the triggering
  attempt is `pending`, `resting` or `unknown`, the pair's true quantity on that
  side is unknown, so completing the other side is a guess. The veto is
  re-evaluated on every pass, so it lifts by itself the moment resolution
  produces a terminal answer (`filled`/`partial`/`error`). Nothing else in the
  ladder changes: ceilings, unwind fallback, one-exit-per-instrument and the
  attempt budget stay exactly as spec 017 defined them.
- **`absent` is a field, not a status string.** `OrderResult` gains
  `absent: bool = False`. A `null` body parses to
  `OrderResult(status="error", absent=True, error="order record not found")`.
  The default keeps every existing construction site and Hyperliquid unchanged,
  and the service can branch on a typed flag instead of matching venue prose. No
  new `OrderStatus` literal: the vocabulary that reaches the ledger and the
  dataset stays the spec-017 set.
- **Absence needs age and a second witness.** A `delayed` order may have no
  record yet — delayed matching is asynchronous and this run's resolve window is
  only ~0.5 s (`3 × 250 ms`). Treating the first `null` as absent could clear a
  hold that is about to fill. So a leg becomes *cleared by absence* only when
  both hold:
  - `now - leg.submitted_ts_ms >= risk.unresolved_grace_ms`, and
  - `client.open_positions([asset])` **succeeded** and reports `0`.

  A failed position read proves nothing (spec 017's rule) and leaves the leg
  unresolved, exactly as a failed status read does today. A nonzero read is
  evidence the other way: the order did fill or is filling, so the quantity is
  venue-backed, logged with its size, and the pair stays latched for the
  operator. Neither branch ever builds an order on its own.
- **Clearing by absence is reported, not silent.** The resolved leg keeps
  `status="error"` with the error text naming both evidence facts
  (no order record, venue holding zero). Spec 017's action rule then makes the
  pass that finds the pair flat publish one `completed` with `legs=[]`,
  `exposure_after=0`, `error=None`, which is precisely the criterion spec 017
  set for a phantom that never filled.
- **Exhaustion stops trading, not resolving.** Today a spent pair leaves
  `_latched_trigger` and is never looked at again (`service.py:1937`), so a
  `null` that becomes a `CANCELED` thirty seconds later is invisible. New
  state: `_watching: set[int]`, entered instead of dropped on exhaustion. Each
  `risk.repair_interval_ms` tick re-runs resolution (and only resolution — no
  completion candidates, no unwind, no cash movement) and applies the absence
  rule. The pair stays latched for trading (`_blocked_reason` unchanged) and
  leaves `_watching` when it goes flat or the run ends. One report is published
  when that happens (`completed`), and nothing on any other tick, so the
  "exactly one `failed`" rule from spec 017 still holds.
- **A `LIVE` FAK is cancelled, once.** A fill-or-kill order that resolves `LIVE`
  is resting when it should never rest. After
  `now - leg.submitted_ts_ms >= risk.unresolved_grace_ms` the run cancels it
  through the existing `ExecutionClient.cancel(venue, asset_id, oid)` seam, at
  most once per `(venue, asset)` per run (a new `_cancelled` set beside
  `_exited`), and logs the oid, the cancel result and the position read. The
  provisional hold stays until a terminal status read or an absence clear: a
  cancel does not prove no fill. The cancel is a transaction and is reported like
  one. `risk.cancel_stuck_fak = false` disables it for an operator who would
  rather hold and escalate.
- **Reporting distinguishes proven from unproven.** `_exhaustion_error` gains two
  variants: a pair whose residual is venue-backed ends with
  `operator action required: flatten pair N at the venue`; a pair with no proven
  holding on any leg ends with `nothing is proven held; no venue action: waiting
  for the order-status answer`. A completion pass whose basis included a leg that
  was ever `pending`/`resting`/`unknown` carries
  `error="completion basis included an unverified leg"` on the report while still
  being `flat`/`completed`, so the dataset and Telegram both show it. No new
  `ExposureAction` value; only `error` text changes.
- **`_drop_provisional` logs every discarded entry.** Dropping a provisional
  record is the moment the run stops being able to distinguish a phantom from a
  fill; it stays a debug-level detail of the flat path but now names the pair,
  the asset and the quantity it discarded.
- **Observation mode is unaffected.** No clients -> no resolution, no ladder, no
  absence rule, no cancel, no watch set. `--dry-run` and `--test-alert` output is
  byte-identical.
- **No new service, no new event, no dataset change.** `_watching` and
  `_cancelled` are service state only; `ExecutionReport`/`ExposureReport` keep
  their field sets, so the parquet schemas are untouched.

## Known execution risks

- **Absence is a negative claim.** A `null` order record plus a zero position
  read is strong evidence for an 8-contract leg, but spec 017's rule still
  applies: `/v2/positions` has a 0.1-share dust floor and drops archived markets,
  so a sub-0.1 residual could be cleared while technically held. The bound is
  under a cent; the alternative (holding a phantom forever) is worse.
- **An absent-then-filling order.** A record can be missing at the grace deadline
  and match a moment later. The pair then unlatches and the fill is unsupervised.
  Task 4 narrows this (a rest order is cancelled, not waited on) but does not
  remove it; the next mitigation, if it ever bites, is a post-clear watch horizon
  rather than a longer grace.
- **A different L2 owner reads `null`.** `/data/order/{id}` is answered per
  authenticated account. Credentials are derived per address, so a second machine
  reads the same orders — but if an operator ever arms with a second API key for
  the same wallet, absence could be reported for an order that exists. The
  position read is the guard: an order that filled shows a holding and is never
  cleared.
- **Cancelling a `LIVE` FAK races the fill.** A cancel that arrives after the
  match reports an error result and changes nothing, which is why the hold is
  kept until a status read or an absence clear rather than released on the
  cancel.
- **Restart still forgets.** Latch, provisional, `_exited` and `_cancelled` are
  in-memory. A restart forgets a `LIVE` order it never cancelled. Task 4 reduces
  the window to `unresolved_grace_ms` but only task 3's watch keeps a live process
  honest; persistence is out of scope.
- **The grace deadline is the safety knob.** Too short clears live holds, too
  long strands pairs. 5 s is chosen against a delayed-matching answer of about a
  second in the 2026-11-07 record, with the position read as the second witness.
- **A watched pair never trades again.** `_watching` is deliberately not a
  re-arm: the pair stays latched while it is watched, so a market that moves back
  inside the edge cannot be traded until the pair is flat. This is the spec 017
  latch rule, unchanged.

## Key constants / config

| Item | Value |
|---|---|
| Completion veto | refuse when any leg of the triggering attempt has `status in {"pending", "resting", "unknown"}`; refused as `reason` text, no order built |
| Absent result | `OrderResult.absent: bool = False` in `src/execution/models.py`; `null`/missing `/data/order` body -> `status="error"`, `absent=True`, `error="order record not found"` |
| Absence clear | requires `now - leg.submitted_ts_ms >= risk.unresolved_grace_ms` **and** a successful `open_positions([asset])` reporting `0`; clears the provisional hold and resolves the leg to `error` naming both facts |
| Absence refusal | failed position read, or nonzero holding -> leg stays unresolved / stays latched; no order is built |
| Grace | `risk.unresolved_grace_ms = "5000"` (new key; also the stuck-FAK cancel deadline) |
| Stuck-FAK cancel | `LIVE` answer on a leg submitted `ioc`, older than the grace -> one `ExecutionClient.cancel(venue, asset, oid)` per `(venue, asset)` per run, result logged and reported; hold kept until terminal |
| Cancel switch | `risk.cancel_stuck_fak = true` (new key, boolean) |
| Watch set | `_watching: set[int]`; a pair enters on ladder exhaustion, is resolved (only) every `risk.repair_interval_ms`, leaves on flat or run end; one `completed` report on clearing, nothing otherwise |
| Report text | exhaustion with a proven holding: `operator action required: flatten pair N at the venue`; exhaustion with nothing proven: `nothing is proven held; no venue action: waiting for the order-status answer`; completion with an unverified basis: `error="completion basis included an unverified leg"` |
| Unchanged | `risk.max_unmatched_usdc = "20"`, `exit_mode = "complete_else_unwind"`, `max_exit_slippage = "0.05"`, `exit_book_max_age_ms = "1000"`, `pending_resolve_attempts = "3"`, `pending_resolve_interval_ms = "250"`, `repair_costs = ["0.98","0.99","1.00"]`, `repair_interval_ms = "2000"`, `execution.leg_notional_target`, `max_signal_age_ms`, `balance_refresh_ms`; entry pricing at the detected top ask; one exit per `(venue, asset)` per run |
| Datasets | unchanged — `execution_report` and `exposure_report` keep their field sets |

## Service topology (target state)

| Service | Extra state | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | adds `_watching: set[int]` and `_cancelled: set[tuple[Venue, str]]`; `_completion_candidates` vetoes on any unresolved leg; `_resolve_leg` applies the absence rule; the repair loop also sweeps `_watching` | unchanged subscriptions and publications |
| `PolymarketExecutionClient` | `parse_order_status` maps a `null` body to `absent=True` instead of raising | unchanged |
| `HyperliquidExecutionClient` | unchanged (IOC resolves synchronously; `absent` stays default `False`) | unchanged |
| `ParquetSink` / Telegram | unchanged wiring; only `error` text on existing fields differs | unchanged |

## Files touched

| File | Change |
|---|---|
| `spec/019-delayed-order-absence-and-watch.md` | new — this design and staged TODO |
| `src/execution/models.py` | `OrderResult.absent: bool = False` with its docstring |
| `src/venues/polymarket/execution.py` | `parse_order_status` returns an absent result for a `null`/recordless body; module docstring reflects it |
| `src/strategies/arb_exec/service.py` | completion veto over every leg; absence-with-evidence clearance in `_resolve_leg`; `_watching` and its sweep; stuck-FAK cancel via `_cancelled`; exhaustion and completion report text; provisional-drop log; docstrings |
| `src/strategies/arb_exec/exposure.py` | unchanged — existing provisional helpers are reused |
| `script/arb_exec/config.py` | `RiskConfig.unresolved_grace_ms`, `RiskConfig.cancel_stuck_fak`; resolution and validation (positive integer; boolean) |
| `script/arb_config/render.py` | emit both new `[risk]` keys in generated configs |
| `script/arb_exec/*.toml` | regenerate (or hand-add) the two keys; files still load without them via defaults |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify the execution
adapters, the strategy, the configs or any test. Task 1 cannot begin until the
human reviews this spec and explicitly authorizes it.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec: the completion veto over every leg, absence needing age **and** a zero position read, the 5 s grace, `_watching` keeping a spent pair resolving without trading, the once-per-instrument stuck-FAK cancel behind `risk.cancel_stuck_fak`, and the two report-text variants | Human confirms the veto lifts only by terminal resolution, that absence never clears on a single `null` or a failed read, that a watched pair never trades again, and that the cancel is a reported transaction with its own switch | — |
| 1 | Completion veto (hotfix): refuse completion while any leg of the triggering attempt is `pending`, `resting` or `unknown`; docstring updated | Recreating the 2026-11-14 shape, all three rungs refuse completion, no Hyperliquid order is sent, exactly one `EXPOSURE … failed` report names the unestablished leg, and pair 1 stays latched; a pair whose legs both establish still completes normally on the next pass; `uv run python -m script.arb_exec <cfg> --validate` unchanged | `3591d0d` |
| 2 | Absent order record: `OrderResult.absent`, the `null`-body mapping, and the absence rule (grace + successful zero position read) clearing the provisional hold into a resolved `error` leg | Recreating the incident, the Polymarket leg turns `error` naming "no order record" and "holding 0" after ~5 s, the pair publishes one `completed` with `legs=[]`, `exposure_after=0` and no error, unlatches, and can fire again without a restart; a leg with a nonzero holding read stays latched; a failed position read leaves the leg unresolved | `cef97e2` |
| 3 | Watched spent pair: `_watching`, entered on exhaustion instead of dropping the latch, resolving only, leaving on flat | A pair exhausted while its leg is still `pending` publishes exactly one `failed` and then nothing; when the CLOB later answers `CANCELED` (or absence clears) the pair publishes exactly one `completed` with `legs=[]` and is tradable again with no restart; no order of any kind is built from a watched pair; a pair that never answers publishes nothing further until the run ends | `1e0a77c` |
| 4 | Stuck-FAK cancel: `_cancelled`, the once-per-instrument cancel behind `risk.cancel_stuck_fak`, the log and its exposure-report leg | An anomalous `LIVE` answer on a Polymarket FAK older than the grace produces one cancel for that oid with its result logged, the leg's hold is kept until a terminal read, and no second cancel of the same instrument is attempted; `risk.cancel_stuck_fak = false` suppresses the cancel and keeps the current behaviour; the recovery is visible in `exposure_report` | `b6c72f6` |
| 5 | Report truth: the two exhaustion variants and the unverified-basis completion note | The two shapes produce visibly different Telegram `EXPOSURE` messages (flatten-at-venue vs nothing-proven), and a completion whose basis included an unresolved leg carries the note while remaining `completed`/`flat`; `execution_report`/`exposure_report` parquet schemas are unchanged | `4d6df85` |
| 6 | Final verification | `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; `--validate`, `--dry-run` and `--test-alert` behave as before; the operator has read the retrospective and any new `PAPERCUTS.md` entries | deferred |

Each row is a separate permission gate. The human reviews and commits each
completed task before the next row begins; commit hashes are back-filled only
after the human commits. Task 1 is the hotfix and may ship on its own, with tasks
2-5 following as the cure.

## Amendment log

- 2026-11-14 — First draft, from the 2026-11-14 22:40 incident: the hotfix veto
  is task 1, absence-with-evidence is the cure, `_watching` keeps a spent pair
  honest, and the stuck-FAK cancel closes the restart-forgets-a-live-order hole.
- 2026-11-14 — Tasks 1-5 implemented and committed. Task 6 (final verification)
  deferred to the operator: the four lint/type checks and `--validate` pass, but
  `--dry-run` and `--test-alert` are left for the next operator session, and the
  retrospective and `PAPERCUTS.md` review are the human's call.
