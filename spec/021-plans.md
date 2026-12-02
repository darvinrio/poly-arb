# plans: 021 — short fixes

These are the short, isolated fixes from `review/003` that do not need a
multi-turn spec of their own. Each plan is a single commit and a single
verification command. The multi-turn safety work lives in
`spec/021-risk-and-execution-remediation.md`.

## Plan 01 — Hyperliquid outcome position form (`P0-4`)

**Problem.** `parse_spot_positions` keys requested coins as `#<encoding>` and
matches the body's `coin` string exactly. The venue returns outcome balances as
`+<encoding>`. A live read on 2026-11-15 returned `+14740: 40.0`, and the parser
returned `{"#14740": 0}`. The arm-flat gate, repair proof and breaker are blind.

**Change.**

- Add `_coin_encoding(coin: object) -> int | None`: strip a leading `+` or `#`,
  require decimal digits only (no underscores/signs), return the integer.
- Build a map from numeric encoding to total for every non-USDC balance entry.
- Match each requested `#N` by encoding. Keep the raw coin string in the log.
- If a nonzero balance's encoding cannot be parsed, raise `ExecutionError`
  rather than ignoring it.
- If two entries map to the same encoding with different totals, raise.

**Acceptance.** A recorded body with `{"coin": "+14740", "total": "40.0"}`
parsed with `["#14740"]` returns `40.0`; a malformed nonzero coin raises.

## Plan 02 — Polymarket accepted-order parsing (`P0-13`)

**Problem.** `parse_order_response` requires `errorMsg == ""`. The field is
optional; a success body that omits it is returned as `status="error"`, so a
real fill becomes no fill and the repair can trade against a false ledger.

**Change.**

- Rejection only when `success is False`, `errorMsg` is a non-empty string, or a
  documented reject status.
- `errorMsg is None` or `""` is success.
- `success is True` with a missing/empty `orderID` or an unrecognized status
  raises `ExecutionError` (ambiguous), never `error`.
- Validate the oid with `validate_oid` and include a hash of the raw body in the
  error text for forensics.

**Acceptance.** A body `{"success": true, "orderID": "0x...64hex", "status":
"matched", "makingAmount": "...", "takingAmount": "..."}` with no `errorMsg`
returns `filled`; `{"success": true, "status": "matched"}` raises.

## Plan 03 — Polymarket terminal status without a matched size (`P0-14`)

**Problem.** `MATCHED` with missing or `"0"` `size_matched` returns
`filled_size=0`; a terminal `CANCELED` with a missing field returns `error`.
Both release a provisional hold while the shares exist.

**Change.**

- `MATCHED`: require `size_matched` to be a positive finite decimal; otherwise
  raise `ExecutionError`.
- Terminal statuses: a missing `size_matched` is a read failure, not zero; a
  positive value is a fill, an explicit `"0"` is a proven non-fill.
- Reject negative sizes and sizes above a sanity bound derived from the signed
  share amount.
- `LIVE`: a missing size is allowed (no fill yet).

**Acceptance.** `{"status": "MATCHED"}` and `{"status": "MATCHED",
"size_matched": "0"}` both raise; `{"status": "CANCELED", "size_matched": "0"}`
returns `error` with `filled_size=0`; a matched `"7.0"` returns `filled`.

## Plan 04 — Polymarket 404 and price cap (`P1-21`, `P1-31`)

**Problem.** A documented `404 Order not found` becomes `ExecutionError`, so an
absent order is never cleared. `_validate_price` rejects more than 3 decimal
places before the tick grid is consulted, blocking `0.0025` and `0.0001` ticks.

**Change.**

- `resolve_order`: map a 404 with the documented `Order not found` body to
  `OrderResult(status="error", absent=True, error="order record not found")`.
  Keep 5xx/transport as `ExecutionError`.
- `_validate_price`: keep finite and `[0, 1]`; remove the fixed 3-dp cap. The
  tick-grid validator enforces the market's own decimal count.

**Acceptance.** A 404 body returns `absent=True`; a `0.0025` price on a `0.0025`
tick validates.

## Plan 05 — Polymarket SELL amount floor (`P1-32`)

**Problem.** `compute_market_order_amounts` floors the USDC collateral to 2 dp
for both sides. On a SELL that lowers the implied price below the requested
limit; spec 020 requires a sell never receives less.

**Change.** For SELL, round the taker (USDC) amount up to the 2-dp grid, then
floor shares to the share grid so `taker / shares >= price`. Add the invariant
to the helper's docstring and raise if it cannot be met.

**Acceptance.** 6.46 shares at 0.317 yields `taker / shares >= 0.317`.

## Plan 06 — Secrets hygiene (`P0-12`)

**Problem.** `ssh` is mode `644`, untracked, not ignored, and contains a root
password. `.env` is mode `644`.

**Change.** Remove `ssh` from the working tree, add `/ssh` and `/.env` patterns
to `.gitignore`, chmod `.env` to `600`, and add a `script/security/scan.py`
pre-commit-style scan that rejects PEM blocks, `pw:` lines and 64-hex private
keys in tracked files. Rotation is an operator action, recorded in
`COMMANDS.md`.

**Acceptance.** `git check-ignore ssh` prints the path; `.env` is `600`; the
scan exits non-zero on a fixture PEM.

## Plan 07 — Arm-time Telegram delivery (`P0-11`)

**Problem.** `_telegram_available` only checks that credentials are non-empty.
A revoked token, wrong chat id or 401 passes the arm gate.

**Change.** Add `TelegramService.probe()` that sends one nonce through the real
client and requires HTTP 2xx plus `{"ok": true}`. `--arm` awaits it before
constructing venue clients and refuses on failure, logging the `message_id`.
The sink retries 5xx and network errors with bounded backoff and counts drops.

**Acceptance.** A 401 probe refuses the arm; a 200 `{"ok": true}` probe logs the
message id and continues.

## Plan 08 — Polymarket share-denominated FAK (`P0-16`)

> **Superseded by `spec/025-polymarket-fak-usdc-amounts.md`.** Do not implement
> this plan. Signing FAK with `compute_limit_order_amounts` makes the maker
> amount a 4-decimal collateral at a 0.01 tick, which the CLOB refuses as
> `invalid amounts`; `b65135f` restores the 2-decimal market amount contract for
> FAK. Kept as history only.

**Problem.** A FAK buy is signed as a USDC market order; the venue derives
shares from the fill, so a 7-share request can fill 7.225807 and leave a
fractional naked residual while the Hyperliquid leg fills 7.

**Change.** Sign FAK with `compute_limit_order_amounts` (maker = shares, taker =
USDC at the limit) instead of `compute_market_order_amounts`. The FAK time-in-
force is unchanged. If the venue rejects the share-denominated body, the
existing rejection path leaves no hold; the plan does not retry.

**Acceptance (withdrawn by spec 025).** A 7-share FAK signs
`makerAmount=7000000` (share scale) and cannot fill more than 7; the client's own
size validation still rejects off-grid sizes. *Withdrawn: the CLOB refuses this
body on a 0.01 tick, so the acceptance cannot be met by any live order.*

## Plan 09 — Config proof and notional caps (`P0-6`, `P0-15`, `P1-29`)

**Problem.** `target` is unbounded above, weights may be non-unit, `cooldown_ms`
may be `0`, dust may exceed the breaker, slippage may be `>= 1`, repair rungs
may exceed `1.0`, and `leg_notional_target` sizes the cheapest leg with no USD
cap on the pair.

**Change.**

- Validation: `target == 1` for `arb_exec`; `edge < target`; weight `== 1`;
  `cooldown_ms >= 1000`; `dust < max_unmatched_usdc`; `0 <= slippage < 1`;
  every repair rung `<= 1.0`.
- New `execution.max_pair_notional` and `execution.max_run_notional` (defaults
  `25` and `100`).
- Planner: derive size from the target, then cap by `max_pair_notional / Σ ask`
  and by `max_size`; skip the whole attempt if the cap binds below the minimum.
- Planner re-checks `cost < target - edge`, `signal.target == pair.target`,
  `signal.edge == pair.edge`, `signal.size >= pair.min_size`, and rejects
  duplicate `(venue, asset)` signal legs.
- Detector/repair ceiling subtracts `risk.fee_buffer`; the top rung cannot
  exceed `1 - fee_buffer`.
- Service tracks admitted entry/completion notional and refuses above
  `max_run_notional`.

**Acceptance.** `--validate` rejects `target=2.0`, weight `2`, cooldown `0`, a
1.50 rung and dust `20`; a plan whose expensive leg pushes total notional over
`25` is skipped with both numbers; the third repair rung is capped at `0.98`.

## Plan 10 — Account-level arm and instrument aggregation (`P0-8`, `P1-8`)

**Problem.** The arm gate reads only configured assets; the live account held
40 HL `+14740` and two PM positions. `aggregate_exposure` takes `max` per
instrument, so sibling pairs undercount.

**Change.**

- Add `open_positions(None)`/`all_positions()` to both clients: read the whole
  account, return every nonzero instrument.
- `_seed_positions` reads the whole account and logs every nonzero balance, but
  refuses only a holding in an instrument this config trades. One key may serve
  other strategies or manual trading, so inventory on an instrument this run
  cannot trade must not block it; a leftover in an instrument it *can* trade
  still does, because the repair path reads the account position for exactly
  that instrument. `--ignore-position venue:asset` stays deferred: the scoped
  refusal makes it unnecessary for unrelated inventory, and an adoption path for
  a same-instrument leftover belongs with the order journal.
- `aggregate_exposure` sums per `(venue, asset)`.
- `_holding_proven(leg, residual)` requires `held >= residual`.
- Exits are serialized per instrument with an in-flight set; the run-wide
  `_exited` ban is removed.

**Acceptance.** With two sibling pairs each holding 8 of one token, the breaker
reports 16; a live holding on an unconfigured instrument is logged and does not
refuse arm, while a holding on a configured one does; a position read of 5 does
not prove a residual of 8.

**Decision (2026-11-15).** The first draft refused any nonzero balance in the
whole account. Arming `eng_v_esp.toml` was blocked by a leftover DRAW-YES from
`unl_geo_hun.toml`, which made "this key is used by exactly one config" an
undocumented precondition of the gate. The refusal is now scoped to the
instruments the run configures; the whole-account read is kept for the log.

## Plan 11 — Shutdown drain and atomic parquet (`P0-10`, `P1-13`, `P1-16`)

**Problem.** `run_all` cancels sinks before `exec.shutdown()` publishes the final
report. Parquet writes in place, and exposure reports have no timestamp so they
land in 1970.

**Change.** Add `Service.drain()` (default no-op). `run_all`: cancel producers,
gather, shut each service down with its own `try/except`, then drain every sink
and close it. `ParquetSink.drain()` writes every queued row; `shutdown()` drains
before closing. `ExposureReport` gains `started_ts_ms` in the stamp chain or a
`partition_ts_ms` field. Writes go to `.tmp`, fsync, `os.replace`, directory
fsync. `_execute` gets an `except Exception` that publishes an `unknown` report.

**Acceptance.** Ctrl-C mid-attempt writes the final exposure row under today's
bucket; a killed write leaves no `part-*.parquet`; an `_execute` exception
publishes `unknown` with the traceback text.

## Plan 12 — Feed/book integrity and logging (`P1-5`, `P1-14`, `P1-15`, `P1-27`)

**Problem.** A stale `l2Book` snapshot replaces a fresher delta book; PM deltas
have no hash check; no PONG deadline; the file log is synchronous and huge.

**Change.** Track `last_applied_time` per HL coin and ignore an older snapshot;
track the venue timestamp per PM asset and ignore an out-of-order delta (the
delta `hash` is the order hash, not the book-content hash, so equality against a
snapshot is not a valid check); reject a crossed book; require a PONG within two
intervals; log a feed-health line per minute; `setup_logging` uses
`enqueue=True` and a run id, and hot-path book lines move to DEBUG.

**Acceptance.** A 1-second-old snapshot does not move `timestamp_ms` backwards;
an out-of-order delta or crossed book forces a resubscribe; log volume falls
without losing `EXEC`/`EXPOSURE` lines.

## Plan 13 — Status command and control surface (`P1-18`, `P1-20`)

**Problem.** The operator has no status view, no flatten/cancel tool and no
runbook.

**Change.** Add `script/info/status` printing open exposure by instrument,
breaker state, last-book ages, open orders, today's fills and PnL. Add
`--cancel-all` (journaled orders only) and `--flatten` (reuses the grid/price
floor/reporting). Add SIGTERM/SIGUSR1 handling and a one-page runbook to
`COMMANDS.md`. All transaction commands print their intent first and end with
`tx made` only when a transaction was actually sent.

**Acceptance.** `uv run script/info/status` prints the current state read-only;
`--flatten --dry-run` prints the exact orders it would send and sends nothing.

## Plan 14 — Logging/accounting polish (`P2-*`)

**Change.** `_report_value` catches `InvalidOperation`; publish `avg_price` at
6 dp; `cloid=` in every report line; log provisional drops; bus dead-letter
counter; freeze `Book` or copy on publish; UTF-16 truncation for Telegram;
redact the bot token from URLs; compare quantized values and log any change.

**Acceptance.** A huge Decimal does not lose the report; every `EXEC` line
carries the cloid; a 4096-emoji message is split, not truncated.
