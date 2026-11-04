# Review: PR #1 (spec 013 — venue balance gate)

**Scope:** structural / seam audit of the merged tree `origin/main` = `307a3a4`  
**PR range reviewed:** `5216d71..307a3a4` (~1,750 insertions)  
**Spec of record:** `spec/013-venue-balance-gate.md`  
**Known overlap:** `spec/014-balance-query-into-core-protocol` (findings it resolves are labelled)  
**Review type:** read-only — no code changes, no commits

---

## Baseline (reviewed tree `origin/main` = `307a3a4`)

Ran against an extracted copy of the merge commit, not the `spec/014` working branch:

| Check | Result |
|---|---|
| `uv run ruff format --check .` | pass — 107 files already formatted (`format .` would write, so `--check` was used) |
| `uv run ruff check .` | pass |
| `uv run ty check` | pass |
| `uv run python -m unittest discover -s tests` | pass — 126 tests |

The current `spec/014` branch is also green (129 tests). No fixes applied.

---

## Findings

| file:line | class | what misstates what | severity | concrete fix |
|---|---|---|---|---|
| `src/strategies/arb_exec/service.py:406-456` (branch at `544-548`; also `script/arb_exec/__main__.py:831-832,913-936`) | 3 / 4 | `balances` is optional independently of `clients`, so an **armed service with no ledger trades ungated** (`if ledger is not None` at `544`, `_start_maintenance`'s `ledger is None` at `816`). Spec 013 says “gate every armed attempt” and “an armed run that cannot seed a venue's balance is refused before any order” — the only enforcement is `_arm_seeded_run` in the CLI. The PR even pins the fail-open shape with `test_clients_without_a_seed_trade_ungated` and documents it at line 431. This is the `BalanceQuery` mistake in ledger form: a fatal requirement modelled as an optional. | **must-fix** (production is safe today only because the CLI always seeds; the seam states the wrong invariant) | **Spec stub:** make the armed runtime one value. `__init__` requires `balances` whenever `clients` is not `None`, and rejects `set(balances) != set(clients)`. Delete `test_clients_without_a_seed_trade_ungated`, change `test_balances_without_clients_are_rejected` into a venue-set test, and seed generous balances in the attempt tests. Keep `_balance_gate`'s `entry is None` guard as belt-and-suspenders. `_execute`'s `if ledger is not None` and `_start_maintenance`'s ledger branch then collapse. |
| `src/strategies/arb_exec/service.py:789-793, 803-805` | 3 | Two impossible guards in `_settle`: `entry = ledger.get(venue); if entry is None: continue`, and `venue in ledger` when building `refreshed`. The gate required every plan-leg venue (`669-687`), report legs are the plan legs (`858-898`), and no code path removes a ledger key (only constructor/`_refresh_venue`/`_settle` assignments). Neither guard has a test. | nice | Direct edit: `entry = ledger[venue]`, and drop `and venue in ledger`. Behavior-identical under the gate's own coverage invariant. |
| `src/venues/polymarket/execution.py:917-950` vs `src/venues/polymarket/auth.py:383-422` | 1 / 4 | The new `available_balance` re-derives `{"asset_type", "signature_type"}` and calls `authenticated_request("GET", BALANCE_ALLOWANCE_PATH, …)` inline; `auth.fetch_balance_allowance` already does exactly that (and is used by the prototype). Two copies of the CLOB balance-read request can drift on path/auth/params. | nice | Direct edit: delegate — `await fetch_balance_allowance(self._transport(), auth, asset_type=COLLATERAL_ASSET_TYPE, signature_type=resolve_signature_type(…), base_url=self._config.base_url, timeout_s=self._config.timeout_s)`, then retain the negative check and USDC scaling. Same request, same errors; adjust `parse_collateral_balance` to accept a `BalanceAllowance`. |
| `script/arb_exec/__main__.py:712-723` | 4 | The `ArmError` refusal is implemented twice — once for `_arm_clients`, once around `asyncio.run(_arm_seeded_run)`. Same log message and exit code in two handlers; a message or code change must be made twice. | nice | Direct edit: one `try` around `_arm_clients` + `_log_arm` + `ensure_sigint()` + `asyncio.run(_arm_seeded_run(...))`, with one `except ArmError` and the existing `KeyboardInterrupt` handler. Behavior-identical. |
| `src/strategies/arb_exec/service.py:96-105, 450, 751, 794` | 3 | `_LedgerBalance.last_refresh_ms` is written but never read. The TTL loop uses its own `asyncio.sleep` (`853-856`), and settle adjustment copies the old stamp forward. The field advertises per-venue freshness that no consumer uses — dead state that looks load-bearing. | nice | Direct edit: delete the field and the two copies (behavior-identical), or actually read it (log age/expiry). If deleted, add a one-line spec-013 topology amendment; do not leave it write-only. |
| `src/strategies/arb_exec/service.py:312-335` | 3 | `requested_notional is None → Decimal(0)` in `_leg_money_out` is unreachable: the helper is called only on attempted report legs (`786`), and both `_submitted_leg` and `_ambiguous_leg` always set `requested_notional=leg.notional`. | leave-alone (low debt) | A total function over an optional field is cheap; if touched, take the notional as `Decimal` at the call site. Not worth a spec. |
| `src/execution/client.py:10-11,121-145`; `src/strategies/arb_exec/service.py:701-714`; `script/arb_exec/__main__.py:607-611` | 2 | `BalanceQuery` + `@runtime_checkable` + `isinstance`, where absence is fatal at arming; plus `_balance_client` as a lookup twin of `_client`. | **already fixed by 014** | No open work. 014 moves `available_balance` onto `ExecutionClient`, deletes the probe, and collapses `_balance_client`; call sites are `_seed_balances` and `_refresh_venue`, so removal is behavior-identical (`_client` survives). |
| `src/strategies/arb_exec/service.py:57-58`; `src/strategies/arb_exec/plan.py:33-38`; `src/strategies/arb/service.py:20` | 5 | `src/` imports `ResolvedPair`, `ResolvedExecution`, `ResolvedPolymarketMarket` from `script/`, i.e. the core depends on the CLI’s config layer. | leave-alone for PR #1 (pre-existing; the PR only threads `balances` through the same imports) | Separate spec: move the resolved config structs into `src/` or a shared module. Not a PR #1 regression. |

---

## Counter-list (suspicious but correct — do not re-flag)

- **`CloidCancellable` stays optional.** Genuine capability: absence only removes the safe reconcile path for an ambiguous timed-out place; trading still works. The mirror-image argument that condemned `BalanceQuery` does not apply.
- **`_balance_gate`'s `entry is None` skip (`672-678`).** Correct fail-closed gate for a partial ledger, and pinned by `test_venue_without_a_ledger_entry_is_fail_closed`. Even after the F1 constructor validation, keep it as belt-and-suspenders.
- **`_settle`'s `report is None` release (`778-780`).** Reachable on cancellation or an unexpected `_attempt` raise; the reservation must be released on every path. Keep.
- **`asyncio.Lock` with no `await` inside the critical section (`670-687`).** Spec 013 explicitly asks for it as documentation of the accept/reserve invariant; it is not a redundant defensive check.
- **`_refresh_venue`'s broad `except Exception` (`741-750`).** Spec's soft-refresh policy: a failed read must never fail the attempt, and the ledger keeps the estimate. Keep.
- **`_release_reservation` (`689-699`).** A one-line wrapper, but it names the “no lock needed on the owning task” concurrency argument. Inlining loses the proof; leave it.
- **`_balance_gate`'s per-venue requirement sum vs `_settle`'s per-venue spend.** Opposite directions, not a duplicated rule: one is planned notional at accept, the other actual outflow at settle.
- **`parse_collateral_balance`'s negative check (`435-436`).** Reachable: `_parse_base_units` accepts negative ints, so the guard is the only rejection of a negative venue answer.
- **`_attempt` re-calls `self._client(leg.venue)` after `_plan` checked it (`884-886`).** It is an accessor, not a second gate; `_plan` turns a missing venue into a `skipped` report, `_attempt` only retrieves the already-validated client.
- **`_seed_balances`’ `except Exception → ArmError` (`612-615`).** The fail-closed refusal mechanism after 014; a broken fake’s `AttributeError` lands here too. Not capability probing.

---

## Method notes

- Every “dead / unreachable” claim above was checked with `git grep -n <name> -- '*.py'` against `307a3a4` plus a constructor → wiring → call-site trace.
- “Already fixed by 014” was verified against the `spec/014-balance-query-into-core-protocol` diff, not assumed from the spec text.
- The baseline was measured on an extracted `307a3a4` tree so the working branch (`spec/014`) did not influence the result.
