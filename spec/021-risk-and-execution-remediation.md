# spec: 021 — risk and execution remediation — what we doing

> **Status: superseded by `spec/025-polymarket-fak-usdc-amounts.md`.**
> The Polymarket FAK amount contract decided here (**WP-05**, finding **P0-16**,
> plan 08 in `spec/021-plans.md`; commit `e1d47a5`) is no longer
> the accepted decision: it signed a 4-decimal collateral on a 0.01-tick market
> and the CLOB refused every such order as `invalid amounts` (10 refusals in the
> week of 2026-11-15; pair 23 on 2026-11-26 signed 3.0837 USDC at 5.41 × 0.57
> and 2.0017 USDC at 5.41 × 0.37). FAK signs the 2-decimal
> `compute_market_order_amounts` budget again, restored in `b65135f`; spec 020
> task 3 (`d08cd3e`) is restored, not rewritten. **Only WP-05 is superseded** —
> WP-01–04 and WP-06–11 stand, and their notes below are unaffected. Read the
> WP-05 rows as history, not as guidance.

## Overall task

`review/003-full-risk-and-execution-review.md` found sixteen P0 defects, thirty-five
P1 defects and forty-nine P2 defects in the armed execution path. The common root
causes are:

1. **Flatness is quantity equality in a local ledger, not a verified state.**
   Unproven quantities can cancel a real fill, a completion `unknown` can be
   certified as a hedge, and an ambiguous sell can be followed by a completion
   buy (`P0-1`, `P0-2`, `P0-3`, `P1-2`, `P1-7`).
2. **Venue answers are parsed too optimistically.** A Hyperliquid outcome
   position is keyed `+<encoding>` while the parser asks for `#<encoding>`, and
   Polymarket optional/missing fields are collapsed into definitive fills or
   rejections (`P0-4`, `P0-13`, `P0-14`, `P1-21`, `P1-31`, `P1-32`).
3. **The economics are under-modelled.** Fees are absent, the size target is a
   floor rather than a cap, and the config cannot prove that two legs are
   complements (`P0-5`, `P0-6`, `P0-7`, `P0-15`, `P0-16`).
4. **Inventory is pair-owned while the risk unit is the instrument.** Sibling
   pairs share tokens, the breaker takes `max` instead of `sum`, one run-wide
   exit latch can burn the only sell, and an account-wide position read can
   prove the wrong pair (`P0-8`, `P0-9`, `P1-8`, `P1-10`).
5. **The operator can be blind exactly when it matters.** Shutdown cancels the
   sink before the final report, `--arm` does not verify Telegram delivery, and
   secrets are world-readable (`P0-10`, `P0-11`, `P0-12`, `P1-9`, `P1-14`,
   `P1-16`).

This spec turns the review into ordered, human-verifiable work packages. Each
work package is a separate permission gate and a separate commit. It is a
remediation programme, not a rewrite: the target architecture in review §10 is
the direction, but every task below must leave the system runnable and honest
about what it still does not prove.

## Scope and non-goals

In scope, in this order:

- **WP-01 — Venue parsing and transmission classification.** `P0-4`, `P0-13`,
  `P0-14`, `P1-21`, `P1-31`, `P1-32`, `P2-30`, `P2-31`, `P2-33`, `P2-34`.
- **WP-02 — Proven versus unproven quantity.** `P0-1`, `P0-2`, `P0-3`, `P0-9`,
  `P1-2`, `P1-7`, `P2-9`, `P2-10`, `P2-15`.
- **WP-03 — Risk caps, fees and config proof.** `P0-5`, `P0-6`, `P0-7`, `P0-15`,
  `P1-29`, `P2-41`, `P2-48`, `P2-49`.
- **WP-04 — Account-level exposure and exit ownership.** `P0-8`, `P1-8`,
  `P1-10`, `P1-30`, `P2-3`, `P2-5`.
- **WP-05 — Polymarket size-denominated FAK.** `P0-16`. *Superseded by spec
  025: FAK signs a 2-decimal USDC budget again.*
- **WP-06 — Durable audit and shutdown.** `P0-10`, `P1-13`, `P1-16`, `P2-28`.
- **WP-07 — Alert delivery and operator controls.** `P0-11`, `P1-9`, `P1-18`,
  `P1-20`, `P2-20`, `P2-21`.
- **WP-08 — Secrets and repository hygiene.** `P0-12`.
- **WP-09 — Feed and book integrity.** `P1-5`, `P1-15`, `P1-27`, `P2-35`,
  `P2-36`.
- **WP-10 — Logging and accounting polish.** `P1-14`, `P2-1`, `P2-2`, `P2-12`,
  `P2-14`, `P2-24`, `P2-25`, `P2-26`, `P2-27`, `P2-29`.
- **WP-11 — Remaining P1/P2 backlog.** Everything else named in review §4-§5,
  listed in the backlog table and not silently dropped.

Out of scope for this spec: maker strategies, requoting, depth walking, order
splitting, a dashboard, cross-venue expansion, and the full order-registry /
pair-state-machine rewrite in review §10. Those need their own spec once this
programme has made the current state machine safe enough to run attended.

## Design decisions

### D1 — Proven and unproven are different ledgers

`_held` becomes **confirmed quantity only**. A new `_unproven` map holds the
conservative contribution of `pending`, `resting` and `unknown` legs at their
requested size and limit price. Buying an unproven quantity adds to exposure; it
never levels a confirmed leg. Flatness is:

- every confirmed residual is zero (or within the existing dust tolerance), **and**
- no unproven quantity exists for the pair (any nonzero unproven quantity keeps
  the pair latched), **and**
- no completion or exit submission is non-terminal.

Exposure reporting values confirmed and unproven holdings; trading decisions use
confirmed holdings only. An unproven quantity is cleared only by a terminal
venue answer. This is the invariant the review asks for: *an unproven quantity
may add to exposure; it may never reduce it.*

### D2 — Completions and exits are fenced by the other's ambiguity

A completion buy is forbidden while an exit is non-terminal. An exit is
forbidden while a completion is non-terminal. The fence is a per-pair value, not
a run-wide set, and it is released only by a terminal confirmed answer:

- terminal and filled: apply the fill, then re-evaluate;
- terminal and not filled: release the fence and allow the next rung;
- still unresolved: keep the fence and keep the latch.

The run-wide `_exited` ban is removed. Exits are serialized by the per-pair
repair lock and the fence; a confirmed zero fill no longer burns the episode's
only sell.

### D3 — Every submission has a purpose and a side in its report

`ExecutionLegReport` already carries direction and status. Repair and exit legs
keep their existing fields, but every leg that is submitted is applied through
the same split-ledger path as an entry. A completion or exit `unknown` is
therefore held as unproven (buy) or fenced (sell), never silently certified.

### D4 — Position identity is normalized, and unexpected nonzero is an error

Hyperliquid outcome balances arrive as `+<encoding>`; the parser normalizes both
`+N` and `#N` to the numeric encoding before matching. An entry whose coin
cannot be parsed but whose total is nonzero is a hard `ExecutionError`: an armed
run must never treat an unreadable balance as zero.

### D5 — A success body is never a rejection without positive evidence

Polymarket `parse_order_response` treats only `success is False`, a non-empty
`errorMsg`, or a documented reject status as a rejection. `errorMsg` absent or
empty is success. `success is True` with a missing/unrecognized order id or
status is ambiguous (`ExecutionError`), never `error`. `size_matched` absent or
non-positive on `MATCHED` is malformed, not a zero fill.

### D6 — Risk is measured in USDC at the point of sizing

- `max_pair_notional` caps the sum of all leg notionals per attempt.
- `max_run_notional` caps the sum of all admitted entry and completion notionals
  in a run.
- `fee_buffer` is subtracted from the detector's target and from the repair
  ladder's top rung, so no rung deliberately completes at a guaranteed loss.
- A pair's target must be exactly `1.0` for a binary complement; `edge` must be
  less than `target`; weights must be `1`; `cooldown_ms` must be at least
  `1000`; `max_unmatched_dust_usdc` must be below `max_unmatched_usdc`;
  `max_exit_slippage` must be in `[0, 1)`; every repair rung must be `<= 1.0`.

Cross-venue pairs remain allowed but are labelled as basis trades in the arm
banner. Full outcome-identity verification is a separate spec; this programme
does not pretend a config digest is a resolution guarantee.

### D7 — The ledger aggregates by instrument, by summing

`aggregate_exposure` sums per `(venue, asset)`, not `max`. Two sibling pairs
holding the same naked token are additive. An exit is attributed to the
instrument and serialized; `_holding_proven` must see at least the residual it
is about to sell.

### D8 — Audit survives shutdown

`run_all` stops producers, awaits execution's in-flight attempts, then shuts
down consumers in reverse order and drains each sink's queue before closing it.
`ParquetSink` writes through a temp file + `os.replace`; `ExposureReport` gets a
stamp field so it lands in a real time bucket. Telegram gets a bounded drain.

### D9 — Arm proves delivery, not configuration

`--arm` sends a nonce through the real Telegram service and requires HTTP 2xx
and `{"ok": true}`. A failure refuses the arm. The sink retries 5xx/network
errors with bounded backoff and counts drops.

### D10 — Secrets do not live in the repository

The `ssh` credential file is removed from git's view and the working tree,
`.env` is mode `600`, and the arm path refuses a config whose secret file is
world-readable. Rotation is an operator action recorded in the runbook; the
code cannot rotate a leaked key.

## Work packages

| WP | Findings | Change | Human-verifiable end state |
|---|---|---|---|
| WP-01 | P0-4, P0-13, P0-14, P1-21, P1-31, P1-32, P2-30, P2-31, P2-33, P2-34 | Normalize `+`/`#` HL coin encodings; reject unreadable nonzero balances; fix PM accepted/status parsing; map PM 404 to absent; remove the 3-dp cap; fix SELL amount floor; validate HL side digits and response fields | A live `spotClearinghouseState` body with `+14740: 40.0` reads as `40.0` for `#14740`; a PM success body without `errorMsg` is `filled`, not `error`; a `MATCHED` body with `size_matched: "0"` raises; a 404 reads `absent`; a 0.0025 tick order is not rejected for decimal places |
| WP-02 | P0-1, P0-2, P0-3, P0-9, P1-2, P1-7, P2-9, P2-10, P2-15 | Split confirmed/unproven ledgers; latch on any unproven leg; fence exit/completion ambiguity; remove the run-wide one-exit ban; require terminal legs before dust write-off; treat a `filled` leg without a size as unproven | A pair whose unproven buy equals a confirmed fill stays latched and reports `detected/unknown`; an `unknown` completion never publishes `completed/flat`; an `unknown` sell blocks the next completion; a confirmed zero-fill sell does not burn the next rung |
| WP-03 | P0-5, P0-6, P0-7, P0-15, P1-29, P2-41, P2-48, P2-49 | Add `max_pair_notional`, `max_run_notional`, `fee_buffer`; cap and validate sizes; enforce complement-shaped config (`target=1`, unit weights, bounded edge/cooldown/slippage/ladder); verify signal economics in the planner; reject duplicate legs and non-finite book values | `--target 2.0` is rejected; a pair whose notional exceeds `max_pair_notional` is skipped with both numbers; a plan total above `max_run_notional` is skipped; a 1.00 rung is capped by `fee_buffer`; a non-unit weight is rejected at load, not silently skipped |
| WP-04 | P0-8, P1-8, P1-10, P1-30, P2-3, P2-5 | Sum instrument exposure; adopt/refuse the whole account at arm; require the venue read to cover the residual; floor exits from the marginal lot; reserve top-of-book depth per asset; include venue in the position key; name the owning instrument in exhaustion text | Two sibling pairs holding 8 of the same token report 16; a nonzero unconfigured holding refuses the arm; a read of 5 cannot prove a residual of 8; a 6-share marginal lot is floored at its own basis |
| WP-05 | P0-16 | **(Superseded by spec 025.)** Sign Polymarket FAK orders with the limit-order share amount, not a USDC market amount, so the fill cannot exceed the requested size; if the venue rejects share-denominated FAK, fail closed and leave the size as the plan | A 7-share PM FAK fills at most 7, and the HL leg is sized from the actual fill; no 7.225807 residual appears on a 7-share plan. *Superseded by spec 025: the limit-order contract signs a 4-decimal collateral on a 0.01 tick, which the CLOB refuses as `invalid amounts`; FAK is signed on the 2-decimal market contract again (spec 020 task 3/`d08cd3e` restored).* |
| WP-06 | P0-10, P1-13, P1-16, P2-28 | Two-phase shutdown with sink drain; atomic parquet writes; a stamp field for exposure reports; fail-closed `_execute`; per-service shutdown isolation | Ctrl-C during an in-flight attempt produces a parquet row and (when configured) a Telegram message; a killed write leaves no truncated part; an exception in `_execute` publishes an `unknown` report |
| WP-07 | P0-11, P1-9, P1-18, P1-20, P2-20, P2-21 | Real Telegram delivery probe at arm; 5xx/network retry in the sink; SIGTERM/SIGUSR1; `--cancel-all`/`--flatten` runbook; `script.info.status`; test-alert output outside production data | `--arm` refuses on a 401 bot token; SIGTERM flushes; `script.info.status` prints open exposure, breaker, book ages and open orders; `--test-alert` writes under `data/_test/` |
| WP-08 | P0-12 | Remove the `ssh` credential from the tree and ignore it; chmod `.env`; add a secret scan; document rotation | `git status` is clean after removing `ssh`; `.env` is `600`; a pre-commit scan rejects a PEM or `pw:` line |
| WP-09 | P1-5, P1-15, P1-27, P2-35, P2-36 | HL snapshot timestamp guard; PM book hash/gap validation; PONG deadline; feed health; crossed-book check | A stale `l2Book` snapshot does not move the book backwards; a dropped PM delta forces a resubscribe; a dead feed is visible in `script.info.status` |
| WP-10 | P1-14, P2-1, P2-2, P2-12, P2-14, P2-24, P2-25, P2-26, P2-27, P2-29 | Async log sink with run id; safe Decimal formatting; 6-dp average; cloid in logs; provisional drop log; bus dead-letter; frozen Book; UTF-16 truncation; redacted Telegram URL | Log volume drops without losing alert-relevant lines; every report log carries `cloid=`; a dropped bus event increments a counter |
| WP-11 | Remaining P1/P2 | Backlog table below | Each row has its own acceptance note before implementation |

## Implementation status (2026-11-15)

- **Closed:** P0-1, P0-2, P0-3, P0-4, P0-5, P0-6, P0-8, P0-9, P0-10, P0-11,
  P0-13, P0-14, P0-15, P0-16 (*superseded by spec 025 — see below*); P1-1, P1-2,
  P1-3, P1-5, P1-6, P1-7, P1-8, P1-10,
  P1-13, P1-14, P1-16, P1-20, P1-21, P1-22, P1-25 (adapter emits the event; the
  execution service does not yet consume it), P1-26 (archive/dust parameters),
  P1-27, P1-29 (config and EOA), P1-31, P1-32, P1-34; selected P2 items.
- **Reopened by evidence — P0-16 (WP-05) is superseded by spec 025.** The
  share-denominated FAK fix failed closed on every order it touched: at a 0.01
  tick a 2-dp share size times a 2-dp price is a 4-dp collateral, and the CLOB
  refuses a market buy whose maker amount is not 2 dp. Only 280 of the 10,000
  0.01 × 0.01 grid combinations land on an already-2-dp collateral. Last week's
  `logs/arb_exec` and `data/execution_report` hold 10 PM orders refused with
  `invalid amounts` (pair 23 on 2026-11-26: 5.41 shares at 0.57, signed
  3.0837 USDC; and 5.41 at 0.37, signed 2.0017 USDC). FAK now signs the
  2-decimal `compute_market_order_amounts` budget again, as spec 020 task 3
  (`d08cd3e`) built it; the fix landed in `b65135f` and the reversal is written
  down in spec 025. P0-16 is no longer closed behaviour; the WP-05 commit hash
  `e1d47a5` stays as history.
- **Labelled, not solved:** P0-7 cross-venue outcome identity. The arm banner now
  warns that a cross-venue pair is a basis trade; no runtime resolution-source
  proof exists yet.
- **Deliberately deferred:** the order registry / durable journal (P1-9,
  P1-24), Hyperliquid `orderStatus` resolution and nonce persistence (P1-4),
  live venue probes for `reduce_only`/minimum notional (P1-11), entry price
  cushion (P1-12), allowance preflight (P1-23), per-asset depth reservation
  (P1-30), fixture identity/expiry (P1-28), immutable `Book` (P2-25), sink
  quantization comparison (P2-29) and analytics (P2-38).
- **Verification:** the four-check gate and `--validate` pass on `f0a1292`; no armed order,
  cancel, approval or transfer was sent by this programme.

## TODO

Each row is a permission gate. Commit hashes are back-filled only after the
commit exists.

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec and the work-package order | Human confirms the proven/unproven split, the exit/completion fences, the notional caps, and that cross-venue identity remains a labelled gap rather than a claimed guarantee | `af8d91a` (review commit) |
| 1 | WP-01 venue parsing and transmission classification | `uv run python -c` against the recorded HL and PM bodies prints `40.0`, `filled`, and `absent` for the four defects; `uv run ruff check .` and `uv run ty check` pass | `5919086` |
| 2 | WP-02 proven versus unproven quantity and exit fences | The pair-5 shape from the 2026-11-14 log no longer publishes `completed/flat`; an unproven leg equal to a confirmed fill stays `detected/unknown`; a confirmed zero-fill sell allows the next rung | `a4aa393` |
| 3 | WP-03 risk caps, fees and config proof | `--validate` rejects `target=2.0`, non-unit weights and a 1.50 repair rung; an oversized plan is skipped with `max_pair_notional` named; the detector quote includes `fee_buffer` | `b20949d` |
| 4 | WP-04 account-level exposure and exit ownership | Sibling holdings sum; an unconfigured live holding refuses arm; a marginal exit floor uses the marginal basis | `6b108ac` |
| 5 | WP-05 Polymarket share-denominated FAK | A 7-share PM FAK cannot fill 7.225807; the residual is zero or the order is rejected before transmission. **Superseded by spec 025** (`b65135f`): share-denominated FAK is rejected before transmission 100% of the time — 10 `invalid amounts` refusals in the week of 2026-11-15, pair 23 signing 3.0837 USDC at 5.41 × 0.57 on a 0.01 tick. Spec 020 task 3 (`d08cd3e`) is restored, not rewritten, and the over-fill concern stays covered by spec 020's basis, quantization and dust rules | `e1d47a5` (superseded by `b65135f`) |
| 6 | WP-06 shutdown and parquet durability | Ctrl-C mid-attempt writes the final report; a truncated parquet part is never visible; an `_execute` exception publishes `unknown` | `898559c`, `19bc5dd`, `9c0f9d6` |
| 7 | WP-07 alert delivery and controls | `--arm` refuses on a bad bot token; SIGTERM flushes; `script.info.status` prints the run state; `--test-alert` uses `data/_test/` | `b244bb8`, `a97297f`, `476d7bb`, `f849e46` |
| 8 | WP-08 secrets | `ssh` is gone from the tree and ignored; `.env` is `600`; the scan rejects a committed credential | `49f8577` |
| 9 | WP-09 feed and book integrity | A stale HL snapshot is ignored; a PM out-of-order delta resubscribes; `script.info.status` shows book age | `c123212` |
| 10 | WP-10 logging and accounting polish | Log sink is enqueued; `cloid=` appears in every relevant line; bus drops are counted | `bdc2efc` |
| 11 | WP-11 backlog triage | Every remaining review finding is either fixed, or has a dated reason it is deferred; PM transmission phase split and metadata hardening added | `008cbc7`, `2f63e82` |
| 12 | Final verification | `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; `--validate`, `--dry-run` and `--test-alert` behave as specified; no armed order was placed by this work | `f0a1292` |

## Backlog (WP-11)

These findings are not dropped; they are ordered after the safety packages and
each needs its own acceptance note before code:

| Finding | Why it waits |
|---|---|
| P1-1 stale balance refresh | Needs a ledger sequence/version, best done with the order registry |
| P1-3 breaker auto-clear and truthful text | Needs the account-level ledger from WP-04 and a verified-flat read |
| P1-4 HL order status, cloid reuse, nonce persistence | Needs a durable order journal (WP-06 is the first half) |
| P1-6 HTTP 4xx classification | Partly addressed by WP-01; full phase split needs a transport seam |
| P1-11 HL min notional and `reduce_only` | Needs live venue probes; no order may be sent by this programme |
| P1-12 stale entry pricing and cushion | Economic change; needs a shadow/replay measurement first |
| P1-17 breaker re-check before submit | Depends on WP-03's run cap and WP-04's aggregate |
| P1-19 test coverage/policy contradiction | Repository policy says no tests; resolve the policy before adding fault-injection |
| P1-22 PM pre-POST failure boundary | Follows WP-01's parser work and WP-05's order model |
| P1-23 PM allowance gate | Needs `BalanceQuery` to return allowances; separate integration |
| P1-24 PM precomputed order hash/journal | Needs the order registry |
| P1-25 PM tick change and neg-risk revalidation | Needs a wire-event addition and an arm-time `/book` check |
| P1-26 PM positions dust/archive floor | Needs the signed per-token balance read |
| P1-28, P1-33, P1-34, P1-35, P2-* | Config provenance, adapter gaps, detector re-arm, planner defense-in-depth and polish |

## Key constants / config

| Item | Value |
|---|---|
| `execution.max_pair_notional` | `"25"` USDC per attempt (new; default) |
| `execution.max_run_notional` | `"100"` USDC per run (new; default) |
| `arb.fee_buffer` | `"0.02"` USDC per contract (new; default; mirrored onto each resolved pair and the risk ladder cap) |
| `risk.max_unmatched_dust_usdc` | `"0.10"` (unchanged) |
| `risk.max_unmatched_usdc` | `"20"` (unchanged) |
| `risk.repair_costs` | existing ladders; every rung must be `<= 1.0` and is capped at `1.0 - fee_buffer` |
| `execution.leg_notional_target` | `"2"` (unchanged) |
| `max_signal_age_ms` | `"1000"` (unchanged in this programme) |
| Proven ledger | `_held`: confirmed fills only; `_unproven`: `pending`/`resting`/`unknown` buys at request size and limit price |
| Flatness | confirmed residual zero or dust **and** no unproven **and** no non-terminal submission |
| Fences | per pair: `exit_unknown`, `completion_unknown`; released only by a terminal confirmed answer |
| HL position key | numeric encoding; `+N` and `#N` both normalize to `#N` |
| PM accepted body | rejection only on `success is False`, non-empty `errorMsg`, or documented reject status |
| PM matched body | `size_matched` must be a positive decimal; absent/zero is `ExecutionError` |
| Parquet writes | temp file, fsync, `os.replace`, directory fsync; `run_id` and `schema_version` columns |
| Telegram arm probe | one real `sendMessage`; require 2xx and `{"ok": true}` |
| Secret files | `ssh` removed/ignored; `.env` mode `600`; scan rejects PEM/`pw:` |

## Service topology (target state)

| Service | Extra behaviour | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | confirmed/unproven split; fences; run-notional cap; account-level aggregate; fail-closed `_execute`; drains before close | unchanged |
| `PolymarketExecutionClient` | honest accepted/status parsing; 404 absent; share-denominated FAK; allowance preflight; tick refresh | unchanged |
| `HyperliquidExecutionClient` | `+`/`#` normalization; order-status resolve; strict response parsing | unchanged |
| `ParquetSink` | atomic writes; drains queue on shutdown; stamp for exposure | unchanged |
| `TelegramService` | 5xx/network retry; bounded drain; delivery probe helper | unchanged |
| `run_all` | producer stop → execution await → consumer drain → sink close; isolated shutdown errors | unchanged |

## Files touched

| File | Change |
|---|---|
| `spec/021-risk-and-execution-remediation.md` | new — this programme |
| `src/venues/hyperliquid/execution.py` | coin normalization; strict order/cancel parsing; order status |
| `src/venues/polymarket/execution.py` | accepted/status parsing; 404; tick cap; SELL amounts; share-denominated FAK; allowance |
| `src/venues/polymarket/signing.py` | market-order amount invariants; share-denominated FAK support |
| `src/strategies/arb_exec/exposure.py` | confirmed/unproven split; sum aggregate; marginal basis |
| `src/strategies/arb_exec/service.py` | split ledger, fences, caps, account seed, fail-closed execute, drain |
| `src/strategies/arb_exec/plan.py` | notional caps, economic re-check, duplicate legs |
| `src/strategies/arb_exec/models.py` | any report fields needed for stamps; otherwise unchanged |
| `script/arb_exec/config.py` | limits, fee buffer, validation |
| `script/arb_exec/__main__.py` | Telegram probe, arm checks, status command, test-alert path |
| `src/core/service.py` | two-phase shutdown, SIGTERM |
| `src/sinks/parquet/service.py` | atomic writes, drain, stamps |
| `src/sinks/telegram/service.py` | retry/drain, redaction |
| `src/common/logs.py` | enqueue, run id |
| `src/core/bus.py` | dead-letter counter |
| `.gitignore`, `.env` mode, `ssh` removal | secrets |
| `spec/021-plans.md` | short-fix plans for WP-01, WP-05, WP-07, WP-08 |
| everything else | unchanged by this programme |

## Zero Code

This task writes only the programme spec. It does not modify any adapter, the
strategy, the configs or any test. WP-01 cannot begin until the human reviews
this spec and explicitly authorizes it. The user's instruction to "push fixes for
each" is the authorization for the ordered work packages; each commit remains
atomic and reviewable.

## Amendment log

- 2026-11-15 — First draft from `review/003`. Work packages ordered by the
  review's own go/no-go sequence: parsing, proven/unproven, economics,
  account-level risk, PM order model, durability, alerting, secrets, feeds,
  polish. Cross-venue outcome identity is explicitly left as a labelled gap;
  this programme does not claim to solve it with config hashing.
- 2026-11-15 — Execution log. WP-01/02/03/04/05/08/09/10 and the shutdown,
  alert, status and arm-hardening slices of WP-06/07 are committed. A review
  correction was applied to WP-09: Polymarket `price_change.hash` is the order
  hash, not the book-content hash, so delta continuity is checked by venue
  timestamp and crossed-book validation instead of hash equality. PM
  transmission phases were split in `008cbc7`; the remaining adapter gaps are in
  the implementation-status list above.
- 2026-12-02 — **WP-05 / P0-16 superseded by spec 025.** Restoring the 2-decimal
  market amount contract for FAK (`b65135f`) reverses the WP-05 decision on
  evidence: a 2-dp share size at a 2-dp price is a 4-dp collateral, which the
  CLOB refuses on a market buy, so share-denominated FAK had a 100% rejection
  rate at a 0.01 tick. The over-fill the WP-05 change was meant to prevent is
  absorbed by spec 020's basis, completion quantization and dust tolerance. Spec
  025 carries the reversal; WP-05 rows here and plan 08 in `spec/021-plans.md`
  are marked, with their commit hash preserved.
