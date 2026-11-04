# spec: 014 — Balance reporting becomes a core execution duty — what we doing

## Overall task

Promote `available_balance()` from the optional `BalanceQuery` capability protocol into the core `ExecutionClient` protocol, and delete `BalanceQuery`. Spec 013 shipped balance as an optional capability beside `CloidCancellable`; in practice the armed path already refuses to trade a venue that cannot report a balance (`script/arb_exec/__main__.py::_seed_balances` raises `ArmError` on a missing capability or a failed read), so the capability is de facto mandatory. The optional shape misstates the invariant and forces every caller to turn a static requirement back into a runtime `isinstance` probe.

The trigger for revisiting: the capability's own rationale — "not every venue offers a readable USDC balance" — is hypothetical. Both implemented venues (Hyperliquid unsigned info `clearinghouseState`, Polymarket signed L2 `/balance-allowance`) implement it, and per the codebase's own fail-closed philosophy a venue you cannot read is a venue you should not trade, so it would not deserve an execution client in the first place.

The symmetry with `CloidCancellable` is the argument to break, not to preserve. The two optionals are not the same kind of thing:

- `CloidCancellable` is a genuine capability: absence degrades gracefully (you can still trade; you only lose the safe reconcile of an ambiguous timed-out place).
- `BalanceQuery` absence has no graceful path — arming refuses. When missing a "capability" is fatal, it is a requirement, and requirements belong in the core protocol where `ty` enforces them statically instead of a `runtime_checkable` probe verifying method presence at runtime.

Behavior is unchanged everywhere: same method, same semantics (venue's own account-level USDC unencumbered for trading, re-read every call, never cached), same fail-closed arming, same soft refresh failure handling. This is a seam-shape correction, not a feature change.

**Extension — the strategy seeds its own ledger (from the PR #1 review).** This spec corrected *who must answer* the balance question; it left *who asks* in the CLI. `_seed_balances` reads every armed venue before the pipeline starts and passes the numbers into `ArbExecutionService.__init__` as a second, independent optional (`balances` beside `clients`). "Armed but unseeded" is therefore a representable state, the service branches on it (`if ledger is not None` in `_execute` and `_start_maintenance`), and the suite pins the fail-open shape with `test_clients_without_a_seed_trade_ungated` — the same optional-that-is-really-required mistake this spec exists to correct, one layer up. The armed service now seeds its ledger from the clients it already owns, at the top of `run()`, before it consumes a signal; the constructor takes `clients` only. Gate math, reservations, refresh triggers and the soft refresh policy are untouched. The one deleted piece of state is `_LedgerBalance.last_refresh_ms`, which no consumer ever read.

This spec amends one design decision of spec 013 ("Optional capability protocol, not a breaking one"); spec 013 stays as the historical record and is not edited.

## Adjacent tasks (out of scope)

- Any change to the balance gate itself: ledger math, reserve-on-accept, settle release/adjust/refresh, evidence-matched force refresh, the `balance_refresh_ms` TTL loop. Spec 013 owns all of it; this spec changes who is required to answer the question, and (in the extension above) who asks it and when — the gate's arithmetic, triggers and skip text stay 013's.
- Any change to `CloidCancellable` or to the cancel-by-cloid recovery story. It stays an optional capability — its absence genuinely degrades gracefully.
- Any change to the refresh failure policy. `_refresh_venue` keeps the last known value and warns on a failed read; that softness is correct and untouched. Only the "armed client without the capability" branch disappears, because after this change there is no such client.
- Adding balance semantics beyond the account-level USDC number: no per-asset, no margin arithmetic, no per-asset allowances. The method's meaning moves verbatim.
- New venue adapters or a third venue. The hypothetical "venue with no readable balance" future is handled by design (see risks), not by re-adding an optional protocol.
- Persisting the ledger, auto top-up, or exposure management. All remain out of scope per spec 013.

## Design decisions

> Superseded decisions are struck through and followed by what actually landed; the spec is a living document until task 6 closes it, so a reader executing a row must not follow a struck bullet. The seed move described in the Overall task's extension paragraph is the authoritative account of tasks 4–5.

- **The method moves into `ExecutionClient`; the probe dies.** `available_balance() -> Decimal` becomes a declared duty of every execution client, with its docstring moved verbatim. The seed path calls it directly; `ty` statically rejects an armed client that cannot answer, which is the check the runtime probe was approximating.
- **Consumers stop probing, not stop refusing.** The fail-closed arming rule is untouched: a balance read that fails for any reason still refuses the run before any order. What disappears is the separate `isinstance` branch — after the move, "cannot report a balance" can only manifest as the read itself raising (`AttributeError` for a broken fake, `ExecutionError` for a real transport/malformed-body failure), and the existing `try/except` already converts any of those into a refusal. Same refusal, one mechanism instead of two. **Superseded in part by the extension (task 4):** the refusing `try/except` now lives in `_seed_ledger` inside `ArbExecutionService.run()` and raises `BalanceSeedError`, not `ArmError`; `_arm_run` keeps one handler that catches both types.
- **~~`_balance_client` collapses.~~ Superseded by `5a39513`.** The original plan was for `ArbExecutionService._balance_client` to return `ExecutionClient | None` (None only when the run is unarmed or the venue has no client), with the capability-absent skip branch removed from `_refresh_venue`. The wrapper was deleted instead: `_refresh_venue` inlines `self._clients.get(venue)`, keeps the None-not-armed warning (reworded) and the exception case that keeps the ledger estimate exactly as today.
- **A future venue with no readable balance still fails closed.** Its adapter implements `available_balance()` by raising `ExecutionError("venue does not expose a readable balance")`; the seed's try/except turns that into a refusal (`ArmError` before the extension below, `BalanceSeedError` after it) and the run refuses. The invariant "armed ⇒ readable balance" survives without an optional protocol.
- **The seed moves to the owner (extension).** `ArbExecutionService.__init__` takes no `balances`. Its ledger is a plain `dict[Venue, _LedgerBalance]` created empty, and observation mode never fills or reads it, because the armed branch is the only one that gates. An armed run therefore cannot exist without a seed attempt, and a seeded ledger cannot exist without an armed run.
- **Seed in `run()`, refuse before the pump (extension).** `run()` awaits `_seed_ledger()` before starting the maintenance loop or reading a signal: it reads each armed client once, logs the same operator line spec 013 introduced (`armed {venue}: seeded USDC balance {value}`), and raises `BalanceSeedError` on the first failure with no partial ledger left behind. `BalanceSeedError` lives in `src/strategies/arb_exec/service.py`; `src/` must not import the CLI's `ArmError`. A refused run surfaces through `run_all`, which cancels and shuts down the other services and re-raises, so `_arm_run` keeps one handler catching `(ArmError, BalanceSeedError)` and still exits 1 with `--arm refused before any order: ...`.
- **The impossible branches go with the optional (extension).** `_execute` gates unconditionally on the armed path, `_start_maintenance` keys off `self._clients`, and `_settle` indexes `ledger[venue]` directly: every leg venue is an armed client (already required by `_plan`) and every armed client was seeded or the run refused.
- **`last_refresh_ms` is deleted, not read (extension).** Nothing consumed it; the TTL loop keeps its own interval and settle copied the old stamp forward. Deleting it leaves `_LedgerBalance` a single-field wrapper, kept so the ledger's meaning stays named in one place.
- **Staged so every task leaves the tree green.** `BalanceQuery` is referenced by three consumer files, so it cannot be deleted until they stop referencing it. The ladder: (1) declare the duty on the core protocol while temporarily keeping `BalanceQuery`, (2) migrate consumers off the probe, (3) delete the protocol and sweep docstrings. No intermediate state has a broken import. (Executed as tasks 1–3; the extension adds tasks 4–5 and the sweep of dead ledger state.)
- **Docstrings tell the true story.** The `client.py` module docstring currently ends by calling balances "the same kind of optional capability" — that sentence becomes wrong and is rewritten. Venue module/class docstrings say "implements the optional `BalanceQuery` capability"; they are reworded to the duty phrasing. The `script/info/balances` docstrings reference the capability by name; reworded (its local `BalanceClient` structural protocol — which also checks the async-context-manager shape — stays).
- **No behavior change is the acceptance bar.** Every task's verifiable end state includes: the test suite passes, `ty` is clean, and an unarmed `--dry-run` run behaves exactly as before. The one test whose mechanism changes is the arm-refusal case (`del client.available_balance`): it still exits non-zero, now via the read raising a refusal rather than the probe. **Superseded in part by the extension (task 4):** the refusal test now drives the service instead of `main()` — a fake missing `available_balance` makes `_seed_ledger` raise `BalanceSeedError`, which `_arm_run` maps to the same non-zero exit. The `--dry-run` leg has no checked-in arb_exec config (the repo TOMLs are detector-only), so it records intent rather than an executable check.

## Known execution risks

- **The probe was doing one thing the type system cannot: catching broken fakes.** A test double that forgets `available_balance` fails the seed via `AttributeError` inside the seed try/except — same refusal, uglier cause text. The updated test pins this so the error path stays exercised. (After the extension the surface is `BalanceSeedError` from `run()`, and the test lives with the service that raises it.)
- **`runtime_checkable` import hygiene.** `client.py` imports `runtime_checkable` solely for `BalanceQuery`; deleting the class without dropping the import trips ruff F401. The deletion task carries both.
- **Docstring drift is the real risk of this task.** The capability story is written in at least nine places (module docstrings, class docstrings, service docstrings, fixture docstrings, spec 013 references in comments). The deletion task ends with `git grep -n BalanceQuery -- '*.py'` returning zero hits as the mechanical check (plain `grep` also matches stale `__pycache__` bytecode).
- **No hot-path impact.** Balance reads remain off the order path (arm seed, settle, evidence, TTL) — this spec changes none of the triggers, and the gate still reads ledger state only.
- **Spec 013's test fixture wording outlives the protocol.** `tests/test_arb_exec.py`'s scripted-balance fake documents itself as "implements `BalanceQuery`"; its docstring is updated in the consumer task so the fixture describes what it does (answers `available_balance` reads), not which protocol it satisfies.
- **The refusal is now nested in `run_all` (extension).** The feeds' `run()` tasks are created before the execution service seeds, so a refused run may dial a venue and then be cancelled. Cleanup order is unchanged and nothing is published or ordered. The alternative — an explicit `await service.seed()` before `run_all` — reintroduces exactly the forgettable call-order seam this task removes.
- **Fixtures must now fund their fakes (extension).** A `_FakeExecutionClient` with no scripted balance means "unreadable venue"; every armed test that expects a trade needs a funded script, and every refresh script gains one leading seed value. The `_one_report` / `_service` helpers absorb this by priming each fake's script from their existing `balances` argument, so test bodies keep their meaning and the arm-refusal tests move to the service that now owns the refusal.

## Key constants / config

| Item | Value |
|---|---|
| Moved method | `available_balance() -> Decimal` — from `BalanceQuery` into `ExecutionClient` in `src/execution/client.py`; semantics verbatim: venue's account-level USDC unencumbered for trading, re-read on every call, never cached, raises `ExecutionError` on transport/non-200/malformed |
| Deleted protocol | `BalanceQuery` (and its `@runtime_checkable` decorator; the `runtime_checkable` import goes with it if now unused) |
| Hyperliquid balance source | unchanged — unsigned info `POST https://api.hyperliquid.xyz/info` `{"type": "clearinghouseState", "user": <eoa>}`, parse `withdrawable` |
| Polymarket balance source | unchanged — signed `GET https://clob.polymarket.com/balance-allowance?asset_type=COLLATERAL`, parse `balance` |
| Arm-time refusal | unchanged — a balance read that fails for any reason refuses the run before any order; the isinstance branch is removed, the try/except remains. Superseded by the extension: `_seed_balances` no longer exists; `_seed_ledger` raises `BalanceSeedError` from `run()` (see Seed failure) |
| Refresh policy | unchanged — failed refresh keeps the last known ledger value and logs a warning; never moves the ledger against a venue it could not hear from |
| New config | none — `execution.balance_refresh_ms` and everything else from spec 013 untouched |
| Ledger seed owner (extension) | `ArbExecutionService.run()` — one read per armed client before the pump; the constructor takes no balance values |
| Seed failure (extension) | `BalanceSeedError(f"{venue} balance seed failed: {exc}")` raised from `run()`; `_arm_run` catches it with `ArmError` → exit 1, `--arm refused before any order: ...` |
| `_LedgerBalance` (extension) | `balance: Decimal` only — `last_refresh_ms` deleted, no consumer ever read it |

## Files touched

| File | Change |
|---|---|
| `spec/014-balance-query-into-core-protocol.md` | new — this design and staged TODO |
| `src/execution/client.py` | change — `available_balance` declared on `ExecutionClient`; module + protocol docstrings rewritten; `BalanceQuery` deleted in the final task along with the `runtime_checkable` import if unused |
| `src/venues/hyperliquid/execution.py` | change — module and class docstrings reworded from "optional BalanceQuery capability" to a core-duty phrasing; method body unchanged |
| `src/venues/polymarket/execution.py` | change — same docstring rewording; method body unchanged |
| `src/strategies/arb_exec/service.py` | change — ~~`_balance_client` returns `ExecutionClient \| None` without the probe~~ (superseded by `5a39513`: the wrapper is deleted and `_refresh_venue` inlines the lookup); `_refresh_venue` drops the capability-absent branch (None-not-armed warning kept, reworded); import and docstrings updated. Extension: the service owns the seed — `__init__` takes clients only, `run()` seeds the ledger through `_seed_ledger` raising `BalanceSeedError`, the `ledger is not None` branches and `_settle`'s impossible guards disappear, and `_LedgerBalance.last_refresh_ms` is deleted |
| `script/arb_exec/__main__.py` | change — `_seed_balances` drops the isinstance branch, keeps the try/except → `ArmError`; import and docstring updated. Extension: `_seed_balances` and `_arm_seeded_run` are deleted, `_wire`/`_execution_service` lose `balances`, and `_arm_run` keeps one refusal handler for `ArmError` + `BalanceSeedError` |
| `script/info/balances/__main__.py` | change — docstring references to the capability reworded; its local `BalanceClient` protocol and behavior unchanged |
| `tests/test_arb_exec.py` | change — fixture docstring reworded; the arm-refusal case updated to the new mechanism (method absent → read raises → refusal, still non-zero exit) — superseded by the extension: the refusal is `BalanceSeedError` from the service, so those tests move with the seed. Extension: armed attempts seed through the fake clients, refresh scripts gain one leading seed value, and the unseeded/fail-open tests are deleted |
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
| 4 | Move ledger seed into the service: drop `balances` from `ArbExecutionService.__init__`, seed in `run()` from the armed clients with `BalanceSeedError`, delete the `ledger is not None` branches, delete `_seed_balances`/`_arm_seeded_run` and the duplicate refusal handler in `_arm_run`; re-point the gate/refresh/attempt/arm tests to seed through fake clients | `uv run python -m unittest discover -s tests` passes; an armed service whose venue read fails raises before publishing any report and places no order; `grep -n "balances" src/strategies/arb_exec/service.py` shows no constructor parameter; `--arm` with an unreadable balance still exits 1 with the same refusal text; `ruff format`, `ruff check` and `ty` clean | `fe3a633` |
| 5 | Retire the dead ledger state: index `ledger[venue]` directly in `_settle`, drop the `venue in ledger` filter, delete `_LedgerBalance.last_refresh_ms` and its two copies | `grep -n "last_refresh_ms" src/strategies/arb_exec/service.py` returns nothing; suite passes with unchanged skip-reason text; `ruff format`, `ruff check` and `ty` clean | `0af452f` |
| 6 | Final verification and retrospective | All four checklist commands pass; the human reviews the retrospective and any new papercuts | — |

Each row is a separate permission gate. The human reviews and commits each completed task before the next row begins; commit hashes are back-filled only after the human commits.

## Amendment log

- 2026-11-04 — Extension folded in from the PR #1 review: the strategy seeds its own ledger, so tasks 4–5 were appended and `_seed_balances`, `_arm_seeded_run` and the `balances` constructor parameter were removed.
- 2026-11-04 — Post-completion sweep: superseded design-decision bullets struck (the `_balance_client` wrapper was deleted by `5a39513`, and the refusal moved from `ArmError` to `BalanceSeedError`), the arm-time-refusal constant row and the `service.py` files-touched row corrected, and the `--dry-run` acceptance leg noted as intent-only because no arb_exec config is checked in.

## Deferred follow-up

None named. The natural successor remains spec 013's own deferred item — one-leg-not-fill exposure handling — which should be specced from observed log evidence, not extended from this seam correction.
