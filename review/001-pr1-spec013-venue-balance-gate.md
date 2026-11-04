# Review: PR #1 (spec 013 — venue balance gate)

**Scope:** structural / seam audit of the merged tree `origin/main` = `307a3a4`  
**PR range reviewed:** `5216d71..307a3a4` (~1,750 insertions)  
**Spec of record:** `spec/013-venue-balance-gate.md`  
**Known overlap:** `spec/014-balance-query-into-core-protocol` — executed on `spec/014` through `0af452f` (docs through `e843b92`)  
**Status re-checked:** 2026-11-04, against the executed `spec/014` branch, commit by commit  
**Review type:** read-only — no code changes, no commits

---

## Baseline (original tree `origin/main` = `307a3a4`)

Ran against an extracted copy of the merge commit, not the `spec/014` working branch:

| Check | Result |
|---|---|
| `uv run ruff format --check .` | pass — 107 files already formatted (`format .` would write, so `--check` was used) |
| `uv run ruff check .` | pass |
| `uv run ty check` | pass |
| `uv run python -m unittest discover -s tests` | pass — 126 tests |

## Baseline (after `spec/014`, current `spec/014` = `e843b92`)

| Check | Result |
|---|---|
| `uv run ruff format --check .` | pass — 110 files already formatted |
| `uv run ruff check .` | pass |
| `uv run ty check` | pass |
| `uv run python -m unittest discover -s tests` | pass — 127 tests |

No fixes applied by this review. The test count moved because spec 014 deleted the fail-open tests (`test_clients_without_a_seed_trade_ungated`, `test_balances_without_clients_are_rejected`) and re-pointed the arm-refusal tests at the service.

---

## Findings (with post-014 status)

| file:line (original `307a3a4`) | class | what misstates what | severity | concrete fix | status after 014 |
|---|---|---|---|---|---|
| `src/strategies/arb_exec/service.py:406-456` (branch at `544-548`; also `script/arb_exec/__main__.py:831-832,913-936`) | 3 / 4 | `balances` is optional independently of `clients`, so an **armed service with no ledger trades ungated** (`if ledger is not None` at `544`, `_start_maintenance`'s `ledger is None` at `816`). Spec 013 says “gate every armed attempt” and “an armed run that cannot seed a venue's balance is refused before any order” — the only enforcement is `_arm_seeded_run` in the CLI. The PR even pins the fail-open shape with `test_clients_without_a_seed_trade_ungated` and documents it at line 431. This is the `BalanceQuery` mistake in ledger form: a fatal requirement modelled as an optional. | **must-fix** (production is safe today only because the CLI always seeds; the seam states the wrong invariant) | **Spec stub:** make the armed runtime one value. `__init__` requires `balances` whenever `clients` is not `None`, and rejects `set(balances) != set(clients)`. Delete `test_clients_without_a_seed_trade_ungated`, change `test_balances_without_clients_are_rejected` into a venue-set test, and seed generous balances in the attempt tests. Keep `_balance_gate`'s `entry is None` guard as belt-and-suspenders. `_execute`'s `if ledger is not None` and `_start_maintenance`'s ledger branch then collapse. | **Resolved — `fe3a633` (spec 014 task 4), via the service-owned seed rather than constructor validation.** `__init__` takes `clients` only and creates an empty `_ledger`; `run()` awaits `_seed_ledger()` (`service.py:474-496`) before the pump, raising `BalanceSeedError` on the first failed read and publishing the ledger only after every venue answered. `_execute` gates whenever `_clients is not None` and `_start_maintenance` keys off `_clients`, so "armed without a seed" is no longer representable. `test_clients_without_a_seed_trade_ungated` and `test_balances_without_clients_are_rejected` are deleted. `_balance_gate`'s `entry is None` skip was kept as recommended. |
| `src/strategies/arb_exec/service.py:789-793, 803-805` | 3 | Two impossible guards in `_settle`: `entry = ledger.get(venue); if entry is None: continue`, and `venue in ledger` when building `refreshed`. The gate required every plan-leg venue (`669-687`), report legs are the plan legs (`858-898`), and no code path removes a ledger key (only constructor/`_refresh_venue`/`_settle` assignments). Neither guard has a test. | nice | Direct edit: `entry = ledger[venue]`, and drop `and venue in ledger`. Behavior-identical under the gate's own coverage invariant. | **Resolved — `0af452f` (task 5).** `_settle` indexes `ledger[venue]` directly (`793-794`) and the `venue in ledger` filter is gone; the `refreshed` loop now only de-duplicates the spent/evidence list. |
| `src/venues/polymarket/execution.py:917-950` vs `src/venues/polymarket/auth.py:383-422` | 1 / 4 | The new `available_balance` re-derives `{"asset_type", "signature_type"}` and calls `authenticated_request("GET", BALANCE_ALLOWANCE_PATH, …)` inline; `auth.fetch_balance_allowance` already does exactly that (and is used by the prototype). Two copies of the CLOB balance-read request can drift on path/auth/params. | nice | Direct edit: delegate — `await fetch_balance_allowance(self._transport(), auth, asset_type=COLLATERAL_ASSET_TYPE, signature_type=resolve_signature_type(…), base_url=self._config.base_url, timeout_s=self._config.timeout_s)`, then retain the negative check and USDC scaling. Same request, same errors; adjust `parse_collateral_balance` to accept a `BalanceAllowance`. | **Open.** Spec 014 explicitly scoped the venue method body as unchanged ("same method, same semantics"), so `available_balance` (`execution.py:917-946`) still issues its own `GET /balance-allowance`; `auth.fetch_balance_allowance` (`auth.py:383`) remains unused by it. This is the only actionable finding left by this review; it needs a small follow-up outside 014. |
| `script/arb_exec/__main__.py:712-723` | 4 | The `ArmError` refusal is implemented twice — once for `_arm_clients`, once around `asyncio.run(_arm_seeded_run)`. Same log message and exit code in two handlers; a message or code change must be made twice. | nice | Direct edit: one `try` around `_arm_clients` + `_log_arm` + `ensure_sigint()` + `asyncio.run(_arm_seeded_run(...))`, with one `except ArmError` and the existing `KeyboardInterrupt` handler. Behavior-identical. | **Resolved — `fe3a633` (task 4).** `_seed_balances` and `_arm_seeded_run` were deleted; `_arm_run` (`650-661`) now has one `try` around arming + running and one `except (ArmError, BalanceSeedError)`, then the untouched `KeyboardInterrupt` handler. |
| `src/strategies/arb_exec/service.py:96-105, 450, 751, 794` | 3 | `_LedgerBalance.last_refresh_ms` is written but never read. The TTL loop uses its own `asyncio.sleep` (`853-856`), and settle adjustment copies the old stamp forward. The field advertises per-venue freshness that no consumer uses — dead state that looks load-bearing. | nice | Direct edit: delete the field and the two copies (behavior-identical), or actually read it (log age/expiry). If deleted, add a one-line spec-013 topology amendment; do not leave it write-only. | **Resolved — `0af452f` (task 5).** `_LedgerBalance` (`service.py:103-111`) is `balance: Decimal` only; `grep -n last_refresh_ms src/strategies/arb_exec/service.py` returns nothing, and the TTL loop still owns its own interval. |
| `src/strategies/arb_exec/service.py:312-335` | 3 | `requested_notional is None → Decimal(0)` in `_leg_money_out` is unreachable: the helper is called only on attempted report legs (`786`), and both `_submitted_leg` and `_ambiguous_leg` always set `requested_notional=leg.notional`. | leave-alone (low debt) | A total function over an optional field is cheap; if touched, take the notional as `Decimal` at the call site. Not worth a spec. | **Open — unchanged, still leave-alone.** `_leg_money_out` (`service.py:317-345`) keeps the `None → Decimal(0)` fallback; 014 did not touch this helper. |
| `src/execution/client.py:10-11,121-145`; `src/strategies/arb_exec/service.py:701-714`; `script/arb_exec/__main__.py:607-611` | 2 | `BalanceQuery` + `@runtime_checkable` + `isinstance`, where absence is fatal at arming; plus `_balance_client` as a lookup twin of `_client`. | **already fixed by 014** | No open work. 014 moves `available_balance` onto `ExecutionClient`, deletes the probe, and collapses `_balance_client`; call sites are `_seed_balances` and `_refresh_venue`, so removal is behavior-identical (`_client` survives). | **Resolved as predicted — `cd2a393` (task 1), `c3239dc` (task 2), `4cff839` (task 3), `5a39513`.** `available_balance` is declared on `ExecutionClient`; `BalanceQuery` and its `runtime_checkable` import are gone (`grep -rn BalanceQuery -- '*.py'` is clean); `_balance_client` was deleted rather than collapsed, and `_refresh_venue` inlines `self._clients.get(venue)`. |
| `src/strategies/arb_exec/service.py:57-58`; `src/strategies/arb_exec/plan.py:33-38`; `src/strategies/arb/service.py:20` | 5 | `src/` imports `ResolvedPair`, `ResolvedExecution`, `ResolvedPolymarketMarket` from `script/`, i.e. the core depends on the CLI’s config layer. | leave-alone for PR #1 (pre-existing; the PR only threads `balances` through the same imports) | Separate spec: move the resolved config structs into `src/` or a shared module. Not a PR #1 regression. | **Open — unchanged, out of scope.** 014 did not move the resolved-config structs; the same `src/ → script/` imports remain. Still needs its own spec. |

---

## Verification of the post-014 status

Checked against `spec/014` at `e843b92`, not assumed from the spec text:

- `grep -rn "BalanceQuery" -- '*.py'` → zero hits.
- `grep -rn "last_refresh_ms" src/` → zero hits; `_LedgerBalance` is single-field.
- `grep -rn "_seed_balances\|_arm_seeded_run" src/ script/ tests/` → zero hits.
- `grep -rn "test_clients_without_a_seed_trade_ungated\|test_balances_without_clients_are_rejected" tests/` → zero hits.
- `service.py:542-576` gates on `self._clients`, not on a ledger optional; `run()` seeds before the pump.
- `0af452f` diff confirms the `_settle` direct index and the field deletion.
- 127 tests, `ruff format --check`, `ruff check`, `ty check` all pass on `e843b92`.

---

## Counter-list (suspicious but correct — do not re-flag)

- **`CloidCancellable` stays optional.** Genuine capability: absence only removes the safe reconcile path for an ambiguous timed-out place; trading still works. The mirror-image argument that condemned `BalanceQuery` does not apply.
- **`_balance_gate`'s `entry is None` skip (`690-696`).** Correct fail-closed guard, kept as belt-and-suspenders per F1's fix. After 014 the seed is all-or-nothing, so a partial ledger is no longer reachable by construction and the old pinning test (`test_venue_without_a_ledger_entry_is_fail_closed`) is gone; the guard is deliberately defensive, not load-bearing. Keep it, but do not cite a test that no longer exists.
- **`_settle`'s `report is None` release (`782-783`).** Reachable on cancellation or an unexpected `_attempt` raise; the reservation must be released on every path. Keep.
- **`asyncio.Lock` with no `await` inside the critical section (`688-705`).** Spec 013 explicitly asks for it as documentation of the accept/reserve invariant; it is not a redundant defensive check.
- **`_refresh_venue`'s broad `except Exception` (`743-752`).** Spec's soft-refresh policy: a failed read must never fail the attempt, and the ledger keeps the estimate. Keep.
- **`_release_reservation` (`707-717`).** A one-line wrapper, but it names the “no lock needed on the owning task” concurrency argument. Inlining loses the proof; leave it.
- **`_balance_gate`'s per-venue requirement sum vs `_settle`'s per-venue spend.** Opposite directions, not a duplicated rule: one is planned notional at accept, the other actual outflow at settle.
- **`parse_collateral_balance`'s negative check (`435-436`).** Reachable: `_parse_base_units` accepts negative ints, so the guard is the only rejection of a negative venue answer.
- **`_attempt` re-calls `self._client(leg.venue)` after `_plan` checked it (`884-886`).** It is an accessor, not a second gate; `_plan` turns a missing venue into a `skipped` report, `_attempt` only retrieves the already-validated client.
- **`_seed_ledger`'s `except Exception → BalanceSeedError` (`service.py:490-493`).** The fail-closed refusal mechanism after 014; a broken fake’s `AttributeError` lands here too. Pinned by `test_unreadable_venue_refuses_the_run_before_any_report` and `test_arm_refuses_a_client_that_cannot_report_a_balance`. Not capability probing. (Replaces the pre-014 `_seed_balances → ArmError` bullet.)

---

## Method notes

- Every “dead / unreachable” claim in the findings table was checked with `git grep -n <name> -- '*.py'` against `307a3a4` plus a constructor → wiring → call-site trace.
- The post-014 status was verified by reading `spec/014` at `e843b92` and its task commits (`cd2a393`, `c3239dc`, `4cff839`, `5a39513`, `fe3a633`, `0af452f`), plus the greps above — not from the spec text.
- The original baseline was measured on an extracted `307a3a4` tree so the working branch (`spec/014`) did not influence it; the post-014 baseline was measured on the branch HEAD.
