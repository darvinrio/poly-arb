# Review: spec 017 — pending resolution and a persistent repair ladder

**Spec of record:** `spec/017-pending-resolution-and-persistent-repair.md`
**Scope:** pre-implementation design review — the six gaps raised by the operator before task 1
**Method:** every claim checked against the current tree, not against the spec's prose
**Review type:** read-only — no code changes, no spec changes, no commits
**Date:** 2026-11-11

---

## Verdict

| # | Gap | Status in code | Verdict |
|---|---|---|---|
| 1 | resting legs never re-resolved | `exposure.py:32` puts `resting` in `UNRESOLVED_LEG_STATUSES`; `service.py:1132` refuses completion on it; `service.py:1309` refuses the sale on it; spec resolves only `pending` | **Confirmed fatal.** Proposed fix is right, with one refinement (§1) |
| 2 | no action for a resolution-only unlatch | `service.py:1081-1083`: flat + no completion legs + no exits ⇒ `unwound` | **Confirmed.** `completed` can be made strictly behaviour-preserving (§2) |
| 3 | literal `3/3` | spec text only, not in code | **Confirmed**, trivial (§3) |
| 4 | ladder state lifecycle | neither dict exists yet | **Confirmed** — plus a second half the gap list does not name: exhaustion must leave the watch set or the loop republishes `failed` every 2 s (§4) |
| 5 | repair vs fresh attempt exclusion | `service.py:776-783` (`_inflight`), `service.py:905` (latch), `service.py:1269` (`_exited` before await) | **Confirmed**, but the dangerous pair is loop-pass vs loop-pass and the `_apply_cash` await, not the latch gate (§5) |
| 6 | reconcile evidence weaker than sold | `polymarket/execution.py:981-986` — `/v2/positions`, `status=OPEN`, 0.1-share dust floor, archived excluded | **Confirmed verbatim**; the spec should state one-directional evidence (§6) |

---

## 1. Resolve every unresolved leg with an oid

The predicate is right; write it as **set membership plus oid**, not as a two-status whitelist, or the next status added to `UNRESOLVED_LEG_STATUSES` is stranded again:

> every leg with `status in UNRESOLVED_LEG_STATUSES` **and** an `oid_text` is resolved — in practice `pending` and `resting`.

`unknown` is naturally excluded and that is correct, not accidental: `_ambiguous_leg` (`service.py:345-383`) builds it from a raised submission, so it carries a cloid and **no oid** — there is no order to resolve. Say that in the spec so nobody "fixes" the exclusion later.

Two consequences that must be written down or task 1 will produce a resolve step that does nothing:

- **The resolved legs must replace the legs of the *stored* trigger.** `_repair` reads `trigger_legs = {leg.asset_id: leg …}` (`service.py:1052`) and both `_completion_candidates` and `_exit_refusal` consult it. `ExecutionReport` is `frozen=True` (`models.py:88`), so the loop must hold a replaced instance (`msgspec.structs.replace(report, legs=…, status=…)`), updated per pass. Resolving into a throwaway copy leaves the ladder refusing on the original `pending` forever.
- **`resting` needs a provisional entry too**, and the reversal must be idempotent: a leg that resolves `LIVE` again on pass 2 is still `resting`, so the pass must *not* consume and re-apply — a repeated set-and-correct would double-subtract. One entry per `(pair_id, asset_id)`, overwritten, consumed only on a terminal status.

Verifiable end state for row 1: a leg that resolves `LIVE` at the deadline is `resting`, and the *next* pass resolves it again to `filled`/`error` with the ledger corrected — not a leg that says `resting` forever.

## 2. The action for a resolution-only clear — `completed`, and it is provably safe

Use `completed`, for a reason stronger than "least wrong":

```
not flat                          -> failed
flat and >= 1 exit leg this pass  -> unwound
flat and no exit leg              -> completed
```

Today's ternary is identical on every path today can reach: `_repair` is only entered when `_detect_exposure` returned a report, i.e. the pair is latched, so *flat + no legs + no exits* is currently unreachable. The new rule only decides the case that is new, so no existing row changes meaning. Define the word once in the spec:

> `completed` means *this pass left the pair flat without submitting a sell* — a completion buy, or a resolution that proved the leg was never held. `unwound` means it left the pair flat by selling.

Publish it with `status="flat"`, `exposure_after=0`, `error=None`, `legs=[]`.

Considered and rejected: adding `"resolved"` to `ExposureAction` (`models.py:42`). It reads better on Telegram (`script/arb_exec/__main__.py:342-365` just interpolates it, and parquet stores strings, so nothing breaks), but it widens a value domain the spec promised not to touch, for a distinction already derivable from `legs == []`.

**The same rule covers "phantom cleared on pass 2" and "resolved partial rotates the hold"**: in both, the pass ends flat or with a smaller residual, and the label is chosen by the flat/no-exit test, not by which mechanism moved the numbers. A partial resolution that leaves a residual is `failed` with the reason — never `completed`.

## 3. Derive the prefix

```
f"repair attempts exhausted ({used}/{total}): operator action required: flatten ..."
```

with `used` and `total` both from `len(self._risk.repair_costs)`. With array-length-as-budget they are equal by construction, which is exactly why the literal is tempting and exactly why it must not be written. Update the two places the spec quotes `(3/3)` — the exhaustion bullet and the Key constants row — to the derived form, or the constraint is re-introduced by the next editor of the spec itself.

## 4. Ladder lifecycle — drop on flat; exhaustion must leave the watch set

Confirmed as assumed:

- **Flat by completion, unwind, or resolution** ⇒ pop `_repair_attempts[pair_id]` **and** `_latched_trigger[pair_id]` in the same synchronous step that records flat, so a later incident starts at rung 1. A second incident inheriting a spent budget would be silent and wrong.
- **`_exited` is not cleared.** It is per `(venue, asset)` per *run* by design (`service.py:1269`), and spec 015's one-exit rule is what protects the account from a double sell. Say explicitly that dropping ladder state never touches `_exited`.
- **The fast path consumes rung 1.** `_repair` is one routine with two callers; the immediate call must set `_repair_attempts[pair] = 1` and store the trigger, so the loop's first tick is rung 2. Otherwise the immediate repair is free and a pair gets four attempts.

The half not named in the gap list: exhaustion needs a terminal marker, not just a report. `_latched_trigger` is also the loop's watch set, so the pair must be removed from it (or a `_repair_exhausted: set[int]` added) at exhaustion. Without it the loop ticks every 2 s, republishes `failed (3/3)` on Telegram and parquet forever, and contradicts row 3's "exactly one `failed` report". Consequence to state: after exhaustion the loop stops resolving that pair too. The phantom then stays latched until the operator flattens — fail-closed, and consistent with "no further attempts, no timers".

## 5. Mutual exclusion — pin the window, not just the double-buy

`_dispatch` already refuses a pair with a live `_inflight` task (`service.py:776-783`), and the fast-path repair runs *inside* that task, so "skip pairs with a non-done `_inflight`" does cover fast path vs loop. Two things it does not cover:

1. **Pass vs pass.** A slow pass (0.75 s of resolve + two venue round trips) can overrun a 2 s tick. `_latched_trigger` alone will happily start a second pass for the same pair. Fix: the loop awaits each pass, never overlaps its own ticks, and takes a per-pair lock (`self._repairing: set[int]` is enough) as a second gate.
2. **The unlatch/cash window.** In `_repair`, the pair's legs are applied to `_held` *before* `await self._apply_cash(...)` (`service.py:1098-1099`). If the latch drops at the moment `pair_is_flat` turns true, a fresh signal can be dispatched and pass `_blocked_reason` while this pass is still suspended on cash — and `_balance_gate` then reads a stale balance, which is a double-spend of the same USDC, not just a double buy. Fix: hold `_repairing` for the whole pass including the cash apply, and make `_blocked_reason` refuse `pair_id in self._repairing` ("pair N repair pass in flight"); drop the ladder state as the *last* synchronous step.

Worth one explicit line in Design decisions quoting both gates, so nobody "simplifies" the busy check down to `_inflight` alone.

## 6. Reconcile is one-directional evidence — say it in the spec

The `open_positions` docstring already says it (`polymarket/execution.py:981-986`): `GET /v2/positions` with `status=OPEN`, a 0.1-share dust floor, archived markets excluded. So:

> A nonzero reading **proves** a holding. A zero reading only **fails to prove** one: a sub-0.1-share residual, an archived or near-resolved market, and any asset the endpoint does not list all read `0`. Zero or a failed read leaves the pair latched and escalates — the safe direction, and not to be read later as "flat".

Change the Key constants row from `nonzero -> sellable, zero or a failed read -> stays latched` to `nonzero -> sellable; zero or a failed read -> no conclusion, stays latched`, and add a Known execution risks bullet. Also extend the reconcile trigger from "when a leg's reply is `pending`" to `pending` **or** `resting`, otherwise §1's fix produces `resting` legs that resolution cannot clear and reconcile will not vouch for.

Three notes that belong next to it, all cheap:

- The read is **account-wide per `(venue, asset)`, not per pair**. A nonzero can be a sibling pair's holding; it is only used to permit selling the quantity the ledger already attributes to *this* pair, which is consistent — but it belongs to the deferred outcome-equivalence caveat, so name the dependency.
- **Reconcile has a residual job even after §1**, and it is the *only* job for `unknown` legs (they have a cloid, no oid, so nothing to resolve). Frame it that way: resolution covers what has an order id, reconcile covers what does not.
- **Selling a reconciled `resting` leg is uncancelled.** An unfilled LIVE order is absent from `/positions`, so a nonzero read on a `resting` leg means it did fill; but the order may still be live at the venue and fill again after the sell. Since this spec does not cancel, say that the extra position would appear on the next pass and may find the ladder already spent. That is an honest cost of resolving by evidence rather than by cancel.

---

## Two more gaps of the same kind, found while reviewing

### 7. The publish rule per pass is undefined, and row 3 depends on it

"One final `failed`" plus "the attempt number and ceiling appear in `error`" cannot both hold if every latched pass publishes `failed` (three per pair). Settle it as: a pass publishes **only** when it leaves the pair flat (→ `completed`/`unwound`) or when it is the terminal pass (→ `failed`); every other pass is the log line `repair attempt i/n ceiling X: <refusal>`. Then row 3's "exactly one `failed` report" follows, and "Reports carry the truth" should say the ceiling appears in the *pass log and the exhaustion report*, not in every report.

### 8. A resolution-only clear should still publish

Even though it trades nothing. It is the event the operator most needs to see (the phantom is gone and the pair is tradable again), and without it the only trace of a successful recovery is a log line.

---

## Open decisions before task 1

1. Confirm `completed` with `legs=[]` for the resolution-only clear — and explicitly *not* a new `resolved` action value.
2. Confirm exhaustion removes the pair from the loop entirely, including its resolve reads.
3. Confirm the publish rule in §7, or specify a report per rung instead.

## Amendment set, pending the three decisions

Targeted edits to `spec/017-pending-resolution-and-persistent-repair.md`:

| Spec location | Change |
|---|---|
| Design decisions — "Resolve before publish, and on every repair pass" | predicate becomes status-set + oid; resolved legs replace the stored trigger's legs |
| Design decisions — "Provisional holds are reversed, not guessed at" | idempotent while non-terminal; `resting` also records a provisional entry |
| Design decisions — "Exhaustion is an explicit event" | derived `(n/n)`; pair leaves the watch set; loop stops resolving it |
| Design decisions — "Reports carry the truth" | ceiling appears in the pass log and the exhaustion report |
| Design decisions — new bullet | `_repairing` gate + `_inflight` gate, held through the cash apply |
| Design decisions — new bullet | action table: not flat → `failed`; flat with a sell → `unwound`; flat with none → `completed` |
| Design decisions — "Reconciled holdings may be traded" | one-directional evidence; trigger includes `resting` |
| Key constants — Provisional hold / Resolve scope / Reconcile source / Exhaustion report | new `Resolve scope` row; reconcile row restated; `(n/n)` derived |
| Known execution risks | new: zero is not proof of flat; a `resting` leg's later fill can arrive after its sell |
| TODO row 1 end state | add: `LIVE` → `resting` and resolved again on the next pass |
| TODO row 3 end state | add: intermediate rungs log, only the terminal rung publishes `failed` |
