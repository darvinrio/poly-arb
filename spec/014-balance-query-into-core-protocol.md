# spec: 014 — Balance reporting becomes a core execution duty — what we doing

## Overall task

Promote `available_balance()` from the optional `BalanceQuery` capability protocol into the core `ExecutionClient` protocol, and delete `BalanceQuery`. Spec 013 shipped balance as an optional capability beside `CloidCancellable`; in practice the armed path already refuses to trade a venue that cannot report a balance (`script/arb_exec/__main__.py::_seed_balances` raises `ArmError` on a missing capability or a failed read), so the capability is de facto mandatory. The optional shape misstates the invariant and forces every caller to turn a static requirement back into a runtime `isinstance` probe.

The trigger for revisiting: the capability's own rationale — "not every venue offers a readable USDC balance" — is hypothetical. Both implemented venues (Hyperliquid unsigned info `clearinghouseState`, Polymarket signed L2 `/balance-allowance`) implement it, and per the codebase's own fail-closed philosophy a venue you cannot read is a venue you should not trade, so it would not deserve an execution client in the first place.

The symmetry with `CloidCancellable` is the argument to break, not to preserve. The two optionals are not the same kind of thing:

- `CloidCancellable` is a genuine capability: absence degrades gracefully (you can still trade; you only lose the safe reconcile of an ambiguous timed-out place).
- `BalanceQuery` absence has no graceful path — arming refuses. When missing a "capability" is fatal, it is a requirement, and requirements belong in the core protocol where `ty` enforces them statically instead of a `runtime_checkable` probe verifying method presence at runtime.

Behavior is unchanged everywhere: same method, same semantics (venue's own account-level USDC unencumbered for trading, re-read every call, never cached), same fail-closed arming, same soft refresh failure handling. This is a seam-shape correction, not a feature change.

This spec amends one design decision of spec 013 ("Optional capability protocol, not a breaking one"); spec 013 stays as the historical record and is not edited.

## Adjacent tasks (out of scope)

- Any change to the balance gate itself: ledger math, reserve-on-accept, settle release/adjust/refresh, evidence-matched force refresh, the `balance_refresh_ms` TTL loop. Spec 013 owns all of it; this spec only changes who is required to answer the question.
- Any change to `CloidCancellable` or to the cancel-by-cloid recovery story. It stays an optional capability — its absence genuinely degrades gracefully.
- Any change to the refresh failure policy. `_refresh_venue` keeps the last known value and warns on a failed read; that softness is correct and untouched. Only the "armed client without the capability" branch disappears, because after this change there is no such client.
- Adding balance semantics beyond the account-level USDC number: no per-asset, no margin arithmetic, no per-asset allowances. The method's meaning moves verbatim.
- New venue adapters or a third venue. The hypothetical "venue with no readable balance" future is handled by design (see risks), not by re-adding an optional protocol.
- Persisting the ledger, auto top-up, or exposure management. All remain out of scope per spec 013.

## Design decisions

- **The method moves into `ExecutionClient`; the probe dies.** `available_balance() -> Decimal` becomes a declared duty of every execution client, with its docstring moved verbatim. `_seed_balances` calls it directly; `ty` statically rejects an armed client that cannot answer, which is the check the runtime probe was approximating.
- **Consumers stop probing, not stop refusing.** The fail-closed arming rule is untouched: a balance read that fails for any reason still raises `ArmError` before any order. What disappears is the separate `isinstance` branch — after the move, "cannot report a balance" can only manifest as the read itself raising (`AttributeError` for a broken fake, `ExecutionError` for a real transport/malformed-body failure), and the existing `try/except` already converts any of those into `ArmError`. Same refusal, one mechanism instead of two.
- **`_balance_client` collapses.** `ArbExecutionService._balance_client` returns `ExecutionClient | None` (None only when the run is unarmed or the venue has no client). The "armed client cannot report a balance" skip branch in `_refresh_venue` disappears; the None case (venue not armed) keeps its warning, reworded, and the exception case keeps the ledger estimate exactly as today.
- **A future venue with no readable balance still fails closed.** Its adapter implements `available_balance()` by raising `ExecutionError("venue does not expose a readable balance")`; `_seed_balances`' try/except turns that into `ArmError` and the run refuses. The invariant "armed ⇒ readable balance" survives without an optional protocol.
- **Staged so every task leaves the tree green.** `BalanceQuery` is referenced by three consumer files, so it cannot be deleted until they stop referencing it. The ladder: (1) declare the duty on the core protocol while temporarily keeping `BalanceQuery`, (2) migrate consumers off the probe, (3) delete the protocol and sweep docstrings. No intermediate state has a broken import.
- **Docstrings tell the true story.** The `client.py` module docstring currently ends by calling balances "the same kind of optional capability" — that sentence becomes wrong and is rewritten. Venue module/class docstrings say "implements the optional `BalanceQuery` capability"; they are reworded to the duty phrasing. The `script/info/balances` docstrings reference the capability by name; reworded (its local `BalanceClient` structural protocol — which also checks the async-context-manager shape — stays).
- **No behavior change is the acceptance bar.** Every task's verifiable end state includes: the test suite passes, `ty` is clean, and an unarmed `--dry-run` run behaves exactly as before. The one test whose mechanism changes is the arm-refusal case (`del client.available_balance`): it still exits non-zero, now via the read raising into `ArmError` rather than the probe.

## Known execution risks

- **The probe was doing one thing the type system cannot: catching broken fakes.** A test double that forgets `available_balance` fails arming via `AttributeError` inside the seed try/except after this change — same `ArmError`, uglier cause text. The updated test pins this so the error path stays exercised.
- **`runtime_checkable` import hygiene.** `client.py` imports `runtime_checkable` solely for `BalanceQuery`; deleting the class without dropping the import trips ruff F401. The deletion task carries both.
- **Docstring drift is the real risk of this task.** The capability story is written in at least nine places (module docstrings, class docstrings, service docstrings, fixture docstrings, spec 013 references in comments). The deletion task ends with a repo-wide `grep -rn BalanceQuery` returning zero hits as the mechanical check.
- **No hot-path impact.** Balance reads remain off the order path (arm seed, settle, evidence, TTL) — this spec changes none of the triggers, and the gate still reads ledger state only.
- **Spec 013's test fixture wording outlives the protocol.** `tests/test_arb_exec.py`'s scripted-balance fake documents itself as "implements `BalanceQuery`"; its docstring is updated in the consumer task so the fixture describes what it does (answers `available_balance` reads), not which protocol it satisfies.

## Key constants / config

| Item | Value |
|---|---|
| Moved method | `available_balance() -> Decimal` — from `BalanceQuery` into `ExecutionClient` in `src/execution/client.py`; semantics verbatim: venue's account-level USDC unencumbered for trading, re-read on every call, never cached, raises `ExecutionError` on transport/non-200/malformed |
| Deleted protocol | `BalanceQuery` (and its `@runtime_checkable` decorator; the `runtime_checkable` import goes with it if now unused) |
| Hyperliquid balance source | unchanged — unsigned info `POST https://api.hyperliquid.xyz/info` `{"type": "clearinghouseState", "user": <eoa>}`, parse `withdrawable` |
| Polymarket balance source | unchanged — signed `GET https://clob.polymarket.com/balance-allowance?asset_type=COLLATERAL`, parse `balance` |
| Arm-time refusal | unchanged — `_seed_balances` raises `ArmError` when any armed venue's balance read fails for any reason; the isinstance branch is removed, the try/except remains |
| Refresh policy | unchanged — failed refresh keeps the last known ledger value and logs a warning; never moves the ledger against a venue it could not hear from |
| New config | none — `execution.balance_refresh_ms` and everything else from spec 013 untouched |

## Files touched

| File | Change |
|---|---|
| `spec/014-balance-query-into-core-protocol.md` | new — this design and staged TODO |
| `src/execution/client.py` | change — `available_balance` declared on `ExecutionClient`; module + protocol docstrings rewritten; `BalanceQuery` deleted in the final task along with the `runtime_checkable` import if unused |
| `src/venues/hyperliquid/execution.py` | change — module and class docstrings reworded from "optional BalanceQuery capability" to a core-duty phrasing; method body unchanged |
| `src/venues/polymarket/execution.py` | change — same docstring rewording; method body unchanged |
| `src/strategies/arb_exec/service.py` | change — `_balance_client` returns `ExecutionClient \| None` without the probe; `_refresh_venue` drops the capability-absent branch (None-not-armed warning kept, reworded); import and docstrings updated |
| `script/arb_exec/__main__.py` | change — `_seed_balances` drops the isinstance branch, keeps the try/except → `ArmError`; import and docstring updated |
| `script/info/balances/__main__.py` | change — docstring references to the capability reworded; its local `BalanceClient` protocol and behavior unchanged |
| `tests/test_arb_exec.py` | change — fixture docstring reworded; the arm-refusal case updated to the new mechanism (method absent → read raises → `ArmError`, still non-zero exit); no ledger/gate tests change |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify the execution seam, the venues, the service, the scripts, or any tests. The next task cannot begin until the human reviews this spec and explicitly authorizes the first implementation task.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, including the capability-vs-requirement asymmetry argument, the AttributeError-into-ArmError refusal mechanism, the staged ladder that keeps every tree green, and the amendment-of-013 framing | Human confirms the invariant is "armed ⇒ readable balance", that the refresh softness and gate math are untouched, and that a hypothetical unreadable-balance venue still fails closed via a raised `ExecutionError` | — |
| 1 | Declare the duty on the core seam: move `available_balance()` with its docstring verbatim into `ExecutionClient`, rewrite the `ExecutionClient` docstring and the `client.py` module docstring's final sentence; keep `BalanceQuery` temporarily so no consumer breaks | `uv run ty check` passes with `available_balance` required on the core protocol; `uv run python -m unittest discover -s tests` passes; `grep -n "runtime_checkable" src/execution/client.py` still shows the temporary protocol; an unarmed `uv run python -m script.arb_exec <config> --dry-run` behaves exactly as before | `cd2a393` |
| 2 | Migrate consumers off the probe: `_balance_client`/`_refresh_venue` in the service, `_seed_balances` in the arm path, the scripted-balance fixture and the arm-refusal test in `tests/test_arb_exec.py` | `grep -rn "isinstance" src/strategies/arb_exec/service.py script/arb_exec/__main__.py` shows no capability probe; the arm-refusal test still exits non-zero with a client missing the method; suite, `ruff format`, `ruff check`, and `ty` all pass; `--dry-run` unchanged | `c3239dc` |
| 3 | Delete `BalanceQuery` (and the now-unused `runtime_checkable` import if applicable) and sweep the capability language: venue module/class docstrings, `script/info/balances` docstrings, any remaining references | `grep -rn BalanceQuery` over tracked `.py` files returns zero hits; `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check .`, `uv run ty check` all pass; `uv run python -m script.info.balances` behavior unchanged (same stdout, same exit codes) | `4cff839` |
| 4 | Final verification and retrospective | All four checklist commands pass; the human reviews the retrospective and any new papercuts | — |

Each row is a separate permission gate. The human reviews and commits each completed task before the next row begins; commit hashes are back-filled only after the human commits.

## Deferred follow-up

None named. The natural successor remains spec 013's own deferred item — one-leg-not-fill exposure handling — which should be specced from observed log evidence, not extended from this seam correction.
