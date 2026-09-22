# spec: 010 — Hyperliquid order execution SDK — what we doing

## Overall task
A standalone, in-memory **execution SDK**: a venue-agnostic `StandardOrder` (`venue, asset_id, direction, size, price` + limit controls) and an `ExecutionClient` protocol, implemented for Hyperliquid HIP-4 outcomes only. It is **not wired to the event bus** — a future service subscribed to the bus constructs it once and calls it. The client validates and converts a standardized order into Hyperliquid's accepted grid, signs it (ported from the official SDK), and POSTs it async. New entry point `uv run python -m script.exec` places/cancels manually so every task has a human-verifiable state. v1 is limit-only, single-order, mainnet, master EOA; cancels by oid and by cloid.

## Adjacent tasks (out of scope)
- Batch orders, market orders, trigger/TP-SL, grouping, `expiresAfter`, builder fee.
- Vault/subaccount signing (`vaultAddress`), API/agent wallets.
- Testnet.
- Polymarket execution implementation (the protocol is the seam; no PM code here).
- Any bus-facing `ExecutorService` / strategy wiring — this spec ships the SDK + CLI only.
- Rate-limit modeling, retries, order-state tracking / reconciliation.
- Per-venue fee modeling.

## Design decisions
- **Venue-agnostic seam, one impl**: `StandardOrder`/`OrderResult`/`CancelResult` + `ExecutionClient` protocol live in `src/execution/`; the Hyperliquid implementation lives in `src/venues/hyperliquid/execution.py`. Standard structs are msgspec `Struct`s (repo rule), no pydantic/dataclasses.
- **Standalone, bus-free**: the client is constructed with a config struct, owns one long-lived `httpx.AsyncClient` (lazily created), exposes `aclose()` and works as an async context manager. No `Service` base, no `EventBus`.
- **Standard order** carries: `venue`, `asset_id` (venue-native string, the same `#<encoding>` as `Book.asset_id`), `direction` (`buy`/`sell`), `size` (`Decimal`), `price` (`Decimal`), `order_type` (`limit`), `tif` (`gtc`/`ioc`/`alo`, default `gtc`), `reduce_only` (default `False`), optional `client_order_id` (auto `0x` + 32 hex if absent).
- **Asset identity**: `asset_id` is `#<encoding>`; the client converts to Hyperliquid asset id `100_000_000 + encoding` (`docs/hyperliquid/infra/Asset_Ids.md`).
- **HIP-4 grid is owned by us**: `outcomeMeta` exposes no `szDecimals`/tick (verified live), and the official SDK's `asset_to_sz_decimals` only covers `spotMeta` (no outcome entries). Rule locked from live books: **price ≤ 5 decimal places, size integral (szDecimals = 0), notional ≥ 10 USDC, 0 < price ≤ 1**.
- **Fail-closed validation**: the client validates and converts pre-sign; if quantization would change the value (price beyond 5 dp, fractional size), it **rejects** rather than silently rounding. Also rejects unknown venue, malformed `#<encoding>`, non-positive size/price, price > 1, notional < 10.
- **Signing is ported, not hand-rolled**: port `action_hash` / phantom-agent EIP-712 / `sign_l1_action` from `hyperliquid-python-sdk` verbatim (msgpack action hash → `source="a"`, chainId `1337`, domain `Exchange` v1, `verifyingContract=0x0`). Deps `msgpack`, `eth-account`, `eth-utils`. No sync `requests`/`websocket-client`.
- **Exact msgpack field order**: action `{"type":"order","orders":[{a,b,p,s,r,t[,c]}],"grouping":"na"}` built in insertion order; price/size encoded as plain decimal strings (no exponent, no trailing-zero drift).
- **Nonce**: monotonic epoch-ms counter held in the client (`max(now_ms, last + 1)`), assigned with no intervening `await` so concurrent calls cannot collide or regress. No `expiresAfter`.
- **Error boundary**: non-200 or top-level `{"status":"err","response":...}` (bad signature, rate limit) raises `ExecutionError` (carrying the assigned `client_order_id` when present). Per-order `statuses` entries — `resting`, `filled`, or `{error}` — become an `OrderResult`; the documented batch-level single-error case maps onto the single order's result. Cancel `statuses` become `CancelResult`.
- **No automatic retries (v1)**: the client performs exactly one POST per call and never resubmits. `client_order_id` is still sent as `c` (a generated cloid when absent) so a failed transport can be manually reconciled or cancelled. Transport and non-200 failures raise `ExecutionError` carrying the assigned `client_order_id`.
- **Failure taxonomy** (drives the no-retry rule):

| Failure | Processed? | Policy |
|---|---|---|
| `ConnectError`, `ConnectTimeout`, `PoolTimeout`, DNS/TLS | No — never left the client | future-safe retry candidate; v1 surfaces anyway |
| HTTP `429` (rate limit) | No — rejected pre-processing | future-safe retry candidate; v1 surfaces |
| HTTP `200` top-level `{"status":"err"}` | No | definitive failure → `ExecutionError` |
| HTTP `200` per-order `{error}` | No | definitive → `OrderResult(status="error")` |
| `ReadTimeout`/`WriteTimeout`/`ReadError`/`RemoteProtocolError`, any post-send failure, `5xx` | Unknown — may have landed | **never** silently retried; surface `ExecutionError` + `client_order_id` |

- A timed-out place is the dangerous case: **assume it landed**, so the operator's only safe recovery is `cancelByCloid` (idempotent — succeeds if present, `MissingOrder` if absent) followed by a re-place. Cancels are idempotent — a duplicate cancel returns `MissingOrder` ("never placed, already canceled, or filled", `docs/hyperliquid/orders/Errors.md`).
- **cloid semantics (verified, TODO 5)**: a reused cloid is **accepted**, not rejected. The exchange re-binds the cloid to the newest order, so the prior order loses its cloid reference and can only be cancelled/referenced by `oid`. The exchange therefore does **not** guard idempotency and we never rely on a rejected reuse. Treat an ambiguous place as if it landed: recover with `cancelByCloid` before re-placing.
- **Single-live-order invariant**: never place a second order under a cloid while an order referencing it rests, or the first order is orphaned to `oid`-only cancellation. Enforcing cloid uniqueness is the caller's responsibility in v1; a future client-side live-cloid registry (optionally reconciled from `openOrders` / `orderUpdates`, resynced on reconnect) is the structural follow-up.
- **cloid on errors**: `ExecutionError` carries `client_order_id` (`str | None`); the client logs it on any ambiguous transport failure so a timed-out place is recoverable without retrying.
- **Secrets**: `DOSAI_PK` read from env via `load_dotenv` in `script/exec/config.py` (same pattern as `src/sinks/telegram/config.py`); the private key is never logged. The wallet address is derived with `eth_account.Account.from_key(...).address`, lowercased.
- **Offline signing proof**: `--selfcheck` recovers the signer from a signed action and asserts it equals the configured address — catches the `SigningIssues.md` failure class without touching the exchange.
- **Mainnet only**: `base_url` fixed to `https://api.hyperliquid.xyz/exchange`; dummy account + small live trade is the confirmation gate for the inferred grid.

## Key constants / config
| Item | Value |
|---|---|
| Exchange endpoint | `https://api.hyperliquid.xyz/exchange` |
| Info endpoint (not used in v1) | `https://api.hyperliquid.xyz/info` |
| Outcome asset id | `100_000_000 + int(asset_id.removeprefix("#"))` |
| Price grid | ≤ 5 decimal places, `0 < price ≤ 1` |
| Size grid | integral (`szDecimals = 0`), `size > 0` |
| Min notional | `size * price ≥ 10` USDC |
| TIF wire map | `gtc → Gtc`, `ioc → Ioc`, `alo → Alo` |
| EIP-712 | domain `Exchange` v1, chainId `1337`, `verifyingContract 0x0`; source `a` (mainnet) |
| Nonce | monotonic epoch ms |
| cloid | `0x` + 32 hex (128-bit); reuse is accepted and re-binds to the newest order, orphaning the prior order to `oid`-only |
| Automatic retries (v1) | `0` |
| Default timeout | 10s (per-command `--timeout <s>` overrides it, for forcing a transport timeout) |
| Env var | `DOSAI_PK` |
| Deps added | `msgpack`, `eth-account`, `eth-utils` |
| CLI | `uv run python -m script.exec` with subcommands `place [--cloid 0x...]`, `cancel`, `cancel-by-cloid`; global `[--dry-run] [--selfcheck]`, per-command `[--timeout <s>]` |

## Standard models (fields, zero code)
- `StandardOrder`: `venue` (Literal["hyperliquid"]), `asset_id` (str), `direction` (Literal["buy","sell"]), `size` (Decimal), `price` (Decimal), `order_type` (Literal["limit"] = "limit"), `tif` (Literal["gtc","ioc","alo"] = "gtc"), `reduce_only` (bool = False), `client_order_id` (str | None = None)
- `OrderResult`: `status` (Literal["resting","filled","error"]), `oid` (int | None), `filled_size` (Decimal | None), `avg_price` (Decimal | None), `error` (str | None), `client_order_id` (str | None)
- `CancelResult`: `status` (Literal["success","error"]), `error` (str | None)
- `ExecutionError`: raised for transport / non-200 / top-level `status == "err"`; carries `client_order_id` (`str | None`) so an ambiguous timed-out place can be reconciled

## Service topology (target state)
| Service | Bases | SUBSCRIBES_TO | PUBLISHES |
|---|---|---|---|
| — | none — | — | — |

No bus service is added or changed. The client is a plain object; a future strategy service will hold it.

## Files touched
| File | Change |
|---|---|
| `src/execution/models.py` | new — StandardOrder, OrderResult, CancelResult, direction/tif/status literals |
| `src/execution/client.py` | new — ExecutionClient protocol, ExecutionError |
| `src/venues/hyperliquid/signing.py` | new — ported action hash, EIP-712 payload, sign_l1_action, recover check |
| `src/venues/hyperliquid/execution.py` | new — HyperliquidExecutionClient: validation, conversion, async POST, cancels |
| `script/exec/config.py` | new — load DOSAI_PK via dotenv, build client config |
| `script/exec/__main__.py` | new — CLI place/cancel/cancel-by-cloid, --dry-run, --selfcheck |
| `pyproject.toml` | add msgpack, eth-account, eth-utils |
| everything else | unchanged |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | `src/execution/models.py` + client-side validation/conversion in `src/venues/hyperliquid/execution.py` + `script/exec` `place --dry-run` (no network) | `uv run python -m script.exec place --asset #12090 --direction buy --size 20 --price 0.5 --dry-run` logs the converted `a/b/p/s/r/t`, and bad inputs (price `0.123456`, size `1.5`, notional `$5`, price `1.2`) exit 1 with a clear validation error | 3d180f4 |
| 2 | `src/venues/hyperliquid/signing.py` (ported) + `--selfcheck` | `uv run python -m script.exec --selfcheck` signs a fixed action and logs `recovered == configured address`; a deliberately wrong key reports mismatch | cc62b5a |
| 3 | Live `place_order` on mainnet dummy account | `uv run python -m script.exec place --asset <coin> --direction buy --size <n> --price <px>` returns an `OrderResult` (resting/filled) with oid logged; the outcome grid (5dp price, integer size, $10 min) is confirmed against the exchange | 21a68c7 |
| 4 | `cancel` by oid and `cancel_by_cloid` | `uv run python -m script.exec cancel --asset <coin> --oid <oid>` and `... cancel-by-cloid --asset <coin> --cloid <cloid>` each log a `CancelResult`; cancelling the task-3 order succeeds | b9360d5 |
| 5 | (ran — assumption **disproved**) Live cloid-reuse test | Placing twice with the same fixed `--cloid` succeeded on the second submit; the cloid re-bound to the newer order and the older order became cancelable only by its `oid`. The exchange does not reject cloid reuse. Remaining: a forced timeout surfaces an `ExecutionError` whose `client_order_id` matches the submitted cloid. Follow-up recorded in Design decisions. | — |
