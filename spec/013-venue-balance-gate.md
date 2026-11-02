# spec: 013 — Armed-run venue balance gate — what we doing

## Overall task

Stop `arb_exec` from sending an order to one venue while the same attempt cannot be covered on the other. Review of `data/` and `logs/arb_exec/*.log` confirmed the failure mode: with $20 seeded on each venue, armed attempts placed the cheap leg (e.g. Polymarket $2) while the expensive leg was rejected by the venue (`Insufficient margin` on Hyperliquid, `not enough balance` on Polymarket) — 44 `partial`, 22 `unknown` and 11 `error` attempts in the run logs are all one-sided buys caused by missing balance context.

Add an account-level USDC balance read per venue (an optional `BalanceQuery` capability next to the existing `CloidCancellable` protocol), seed it at arm time, and gate every armed attempt: a plan whose legs require more than a venue's known balance for any leg venue is published as a `skipped` report with no order built. The gate is judged **per attempt and never latched**: no pair is paused, blocked or disabled. As soon as the ledger shows both venues can cover the pair again (after fills settle, a refresh adopts a topped-up venue balance, or the pair prices shift onto funded venues), the next fired signal trades normally.

The ledger is the hot path's truth source and does no network I/O: gate checks read `available = balance − reserved_in_flight`, and a passing attempt **reserves its required notional the moment it is accepted**, before any order is built. Event data shows activity in bursts — four attempts fired within ~25 ms in the run logs across pairs — so a decrement-at-settle accounting is not enough: two overlapping attempts would each read the idle balance and double-book the same USDC, reproducing the `Insufficient margin` storm at burst scale. With reserve-on-accept, in-flight attempts are priced into `available` before the next signal's gate runs. Balance values are (re)fetched at arm time, after every settled attempt, on venue rejection evidence, and by a periodic maintenance refresh bounded by `balance_refresh_ms`; each settled attempt releases exactly its own reservation, so the ledger converges on every attempt path.

The one-leg-not-filling problem (a leg IOC/FAK fill against a leg that never went out or was rejected for non-balance reasons) is explicitly deferred — it is exposure management, not balance gating.

## Adjacent tasks (out of scope)

- One-leg-not-fill handling: hedging, compensation, reconciliation of ambiguous legs, or any sell/exit logic. Balance gating only prevents sending; it does not manage exposure once a leg has gone out.
- Automatic top-up, funding transfers, or balance/allowance auto-repair. The operator tops venues up manually; the ledger adopts what the venue reports.
- Per-asset or position-aware balances. Both venues price every configured leg in USDC, so one account-level USDC number per venue is the whole model. No Hyperliquid margin-requirement arithmetic beyond notional, no Polymarket allowance maths.
- Persisting the ledger across runs. Every run re-seeds from the venue at arm time; a restart is the operationally proven refresh.
- Reconciliation of unknown/ambiguous leg outcomes beyond the conservative ledger adjustment; that stays with the existing report-only policy from spec 012.
- Any change to sizing, the equal-quantity planner's gates, IOC/FAK semantics, or the observability stack. Reports reuse the existing `skipped` shape and sinks unchanged; no new parquet dataset and no new Telegram event.

## Design decisions

- **Optional capability protocol, not a breaking one**: add a standalone `BalanceQuery` protocol in `src/execution/client.py` beside `CloidCancellable` with one method, `available_balance() -> Decimal`, meaning the venue's account-level USDC unencumbered for trading. Only armed venue clients implement it; observation mode constructs no clients and stays untouched.
- **Fail closed, never open**: an armed run that cannot seed a venue's balance is refused before any order — same pattern as the existing `--arm` secret/metadata refusals. A venue with no known balance cannot trade, because a $20 account that overdraws is worse than a $20 account that idles.
- **Gate placement is service-level, plan stays pure**: `ArbExecutionService` sums the plan's required notional per venue (`planned legs on that venue`) and requires `available[venue] >= that sum` for every venue the plan touches, raising `PreflightError` after `plan_signal` returns. The quantity and legs are therefore already derived, and the skip report carries the check's numbers in its reason text (e.g. `hyperliquid balance 4.10 < required 16.00 for its legs: attempt skipped until the venue can cover the order`). The skip reuses the existing `PreflightError`/`skipped` report path, so `requested_size` stays null and the numbers live in the reason string — same shape as every other preflight skip.
- **Reserve on accept, release on settle**: a passing gate acceptance is atomic with booking the attempt's reservation. Each attempt owns a reservation — keyed by an incrementing `attempt_seq` on the service — carrying its per-venue required notional, and releases exactly its own reservation when it settles, so overlapping attempts cannot clobber each other's accounting. The accept critical section is guarded by one `asyncio.Lock`: in the current single-loop design a synchronous block cannot be interleaved anyway, but the lock documents the invariant and future-proofs any refactor that someday introduces an `await` into check-and-reserve. There is no OS-thread exposure anywhere in `arb_exec` — every attempt is a task on the one event loop — so `_threading.Lock` is explicitly not the primitive; `asyncio.Lock` (or atomic-by-construction) is. Every attempt path ends in a report (`_attempt` builds one for resolves, rejects and raises alike), so reservation release hangs off the existing settle path and cannot leak.
- **No hot-path I/O**: the gate reads only ledger state. Balance fetches happen at arm time (seed), after each settled attempt (authoritative re-adopt), when a venue rejection carries insufficient-balance evidence (forced re-adopt), and on the TTL maintenance loop. Each of these is off the order path.
- **Settlement accounting order**: when an attempt's report is ready, it first releases its recorded reservation, then adjusts `balance[venue]` by the actual money out — fill cost `filled_size × avg_price` per leg (request notional fallback when `avg_price` is missing; full requested notional for an `unknown` leg, conservative because the order may still have filled) — and *then* refreshes from the venue. On refresh success the venue's answer replaces the estimate; on failure the adjusted estimate stays and the failure is logged.
- **Rejection evidence**: when a leg's error text matches the insufficient-balance markers, the service force-refreshes that venue's balance immediately and adopts the venue's answer. The ledger is never incremented or decremented against a venue's word.
- **Periodic maintenance loop**: the service runs a background refresh task at `execution.balance_refresh_ms` (default `60000`) for every armed venue, keeping top-ups discoverable within one interval. Failures there keep the last known value and log a warning.
- **Per-attempt, never latched**: the gate has no blocked/paused state. A skipped attempt costs one skip report; the very next signal for that pair re-evaluates from scratch. Recovery paths (fills settling, a settle refresh adopting a top-up, or the pair's legs moving to funded venues) all shorten the skip window automatically.
- **Whole attempt or nothing**: if any leg venue is short, no leg is submitted — including legs on funded venues. Placing only the funded legs is the one-sided exposure this gate exists to prevent. Multi-leg pairs with two legs on the same venue (e.g. pair 1's two Polymarket legs) must sum to one venue requirement.
- **Observation mode unaffected**: no clients → no `BalanceQuery` → no gate. Planning continues exactly as spec 012.

## Known execution risks

- **Reserve-not-decrement keeps bursts safe.** The pair-level `_inflight` map serializes repeats of one pair, but cross-pair bursts are real (four overlapping attempts in 25 ms in the run logs). With decrement-at-settle accounting two overlapping attempts would each read the idle balance and double-book the same USDC; with reserve-on-accept the second attempt's gate reads `available = 20 − 16 = 4` and is skipped *before* any order is built. The burst race is resolved by accounting that prices in-flight attempts, not by serialization: pairs stay concurrent exactly as spec 012 designed them.
- **Conservative bias: under-trade, never overdraw.** Between accept and settle, further attempts read a reserved ledger and may skip. The only direction this can move a trade is skip, not send. Given `pair_notional ~ 18` against `balance = 20`, any overlapping attempt is skipped — correct and intended for this plan size.
- **An `unknown` leg's cost guess may not match what the venue eventually charged.** The reservation release plus the forced and settle refreshes converge on the venue's own number; the conservative interim adjustment bounds the damage in between.
- **The gate is best-effort, not a guarantee.** A venue can still reject for other reasons (its own minimum, a book change between plan and place); those keep the report-only failure path unchanged from spec 012.
- **TTL staleness window.** An externally topped-up venue is invisible for up to `balance_refresh_ms` unless a settle or rejection refresh fires first. At current single-digit-notional sizes, one cycle of idleness is acceptable deliberately.
- **The gate is not a performance optimization.** Because it only reads state, it adds no measurable pre-submit latency — the point of the ledger design that makes the whole feature compatible with a 1000 ms freshness window.

## Key constants / config

| Item | Value |
|---|---|
| New optional protocol | `BalanceQuery.available_balance() -> Decimal` in `src/execution/client.py`, beside `CloidCancellable` |
| Hyperliquid balance source | unsigned info `POST https://api.hyperliquid.xyz/info` with `{"type": "clearinghouseState", "user": <eoa>}`; parse `withdrawable` |
| Polymarket balance source | signed `GET https://clob.polymarket.com/balance-allowance?asset_type=COLLATERAL` with the existing derived L2 credentials; parse `balance` |
| Gate rule | for every venue the plan touches: `available[venue] >= sum of that venue's planned legs' notional`, where `available = balance − reserved_in_flight` |
| Reservation model | one reservation per attempt, keyed by the service's incrementing `attempt_seq`; booked synchronously at gate accept under an `asyncio.Lock` with no `await` inside; released only by the owning attempt at settle |
| Skip reason text | `<venue> balance <available> < required <required> for its legs: attempt skipped until the venue can cover the order` |
| Fill cost | `filled_size × avg_price` when present, `requested_notional` otherwise; `requested_notional` for `unknown` legs |
| Insufficient-balance evidence | case-insensitive markers `"insufficient margin"`, `"not enough balance"`, `"insufficient balance"` in a leg's error text |
| Refresh triggers | arm-time seed (mandatory for each armed venue); post-settle refresh per venue spent from; forced refresh on evidence; TTL loop |
| New config field | `[execution].balance_refresh_ms = "60000"` (int ms, validated `> 0` strict TOML as usual) |
| Fail-closed rule | `--arm` refuses before any order when a venue's seed balance cannot be fetched; runs keep the last known balance on any refresh failure |

## Service topology (target state)

| Service | Extra state in/out coin | Subscribes/Publishes |
|---|---|---|
| `ArbExecutionService` | holds one ledger `dict[Venue, _LedgerBalance]` (`balance: Decimal`, `last_refresh_ms: int`), an in-flight reservation map `dict[int, dict[Venue, Decimal]]` keyed by `attempt_seq`, and one `asyncio.Lock` serializing accept-reserve; runs one maintenance task from `run()` | unchanged `(ArbSignal,) → (ExecutionReport,)` |
| `HyperliquidExecutionClient` | gains `available_balance()` (unsigned info call, no nonce, no sign) | unchanged protocol surface |
| `PolymarketExecutionClient` | gains `available_balance()` (reuses existing `_ensure_credentials` L2 auth) | unchanged protocol surface |

No new services, no new event types, no new sinks; the ledger, reservation map and maintenance loop live inside `ArbExecutionService` alongside its existing per-pair in-flight map.

## Files touched

| File | Change |
|---|---|
| `spec/013-venue-balance-gate.md` | new — this design and staged TODO |
| `src/execution/client.py` | add — optional `BalanceQuery` protocol with `available_balance()`, documented as a capability implementations may offer, reusing the `CloidCancellable` |
| `src/venues/hyperliquid/execution.py` | implement — `available_balance()` building a stateless unsigned info request and parsing `withdrawable` |
| `src/venues/polymarket/execution.py` | implement — `available_balance()` building a signed L2 GET `/balance-allowance` request and parsing `balance` |
| `src/strategies/arb_exec/service.py` | change — per-venue balance ledger with `available = balance − reserved`, `attempt_seq` reservation bookkeeping at gate accept under an `asyncio.Lock`, settle release/adjust/refresh, evidence forced refresh, TTL maintenance task, ledger logging at arm time |
| `script/arb_exec/config.py` | add — strict `[execution].balance_refresh_ms` field, solve pass-through into `ResolvedExecution` |
| `script/arb_exec/__main__.py` | change — arm flow seeds each venue's balance, refuses before any order on seed failure, logs per-venue seeded values |
| `tests/test_arb_exec.py` | extend — ledger math, gate skip with reason text, same-venue multi-leg summing, reserve-on-accept burst interleaving, settle release/re-adopt, evidence force-refresh, TTL maintenance |
| `tests/test_hyperliquid_execution.py` | extend — offline `clearinghouseState` body parsing and `withdrawable` extraction |
| `tests/test_polymarket_execution.py` | extend — offline `/balance-allowance` COLLATERAL body parsing with existing L2 auth hooks |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify execution adapters, the strategies, the configs, or any tests. The next task cannot begin until the human reviews this spec and explicitly authorizes the first implementation task.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, including never-latched per-attempt gating, reserve-on-accept burst handling, whole-attempt-or-nothing skip, fail-closed arm seeding, and the deferred one-leg-not-fill work | Human confirms gate rules, the accept/reserve race analysis, no hot-path I/O, skip reason values, and that pairs never get paused; approves the deferred list | 3b5d1d7 |
| 1 | Add the optional `BalanceQuery` capability and implement `available_balance()` on the Hyperliquid client against the info `clearinghouseState` payload, with offline parse-only unit tests | `uv run python -m unittest discover -s tests` passes; crafted Hyperliquid fixtures parse to the right Decimals, malformed bodies raise a typed error; no network request in tests and the live leg does not yet gate trading (no observable behavior change in any `uv run python -m script.arb_exec` run) | d1a0c1b |
| 2 | Implement `available_balance()` on the Polymarket client against the signed `/balance-allowance` COLLATERAL endpoint, with offline parse-only unit tests | Same offline-test bar as task 1; `uv run python -m script.arb_exec <config> --dry-run` still produces planned reports and makes no execution HTTP calls | 40c4fd4 |
| 3 | Add the per-venue ledger, reserve-on-accept and the per-attempt gate to `ArbExecutionService` with unit tests: short venue skips the whole attempt (not just the unfunded leg), same-venue multi-leg summing, skip reason carrying both numbers, and a burst case where two overlapping attempts share one venue and the second is skipped from the first's reservation | Tests prove the gate fires and reserves before any `place_order`, the skipped report carries both balance and required notional in its reason, a funded pair trades unchanged, an in-flight attempt's reservation makes a second attempt on its venue skip, and no pair ever enters a paused/blocked state; a `--dry-run` run is unchanged (no ledger exists without clients) | 22b9096 |
| 4 | Wire arm-time seed with fail-closed refusal, settle release/adjust/refresh, evidence-matched force refresh, and the `balance_refresh_ms` TTL maintenance loop into the armed run; log per-venue seeded balances at arm time | `--arm` without a fetchable balance exits with a clear refusal before any order; a short armed read of the real venues prints one seeded balance line per venue; unit tests simulate the four refresh triggers offline | b360d6e |
| 5 | Final verification and retrospective | `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, and `uv run ty check` all pass; the human reviews the retrospective and any papercuts | — |

Each row is a separate permission gate. The human reviews and commits each completed task before the next row begins; commit hashes are back-filled only after the human commits.

## Deferred follow-up

One-leg-not-fill handling is the named next task after this one: a leg that fills while its partner never went out, was rejected for non-balance reasons, or timed out ambiguously. It belongs to exposure management — selling or hedging a residual leg, reconciling `unknown` legs via cloid, and possibly re-pricing a leg mid-attempt — and should be specced with its own observed log evidence rather than extended from this gate.
