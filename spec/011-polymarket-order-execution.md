# spec: 011 — Polymarket order execution — what we doing

## Overall task
Add a second venue to the standalone, bus-free execution SDK: a `PolymarketExecutionClient` that implements the `ExecutionClient` seam for Polymarket's CLOB, so the neg-risk (match-game) markets we actually trade can be fired from a console and watched in the UI. Like the Hyperliquid client (spec 010) it validates and converts a `StandardOrder` (`asset_id`, `price`, `size`, `direction` + limit controls) onto Polymarket's grid, signs it with a Deposit Wallet (`signatureType = 3`: maker = signer = deposit wallet, EOA signs nested EIP-712 `TypedDataSign`), derives L2 API credentials from the EOA via L1 `ClobAuth`, and POSTs it async — **one attempt, never retried**. Signing is ported from the official MIT `Polymarket/py-sdk` (not hand-rolled), with no runtime dependency on it and no pydantic. It works on both standard and neg-risk markets. The prototype CLIs move under `script/prototypes/` (`hyperliquid_exec` moved, `polymarket_exec` new) so each venue has a human-verifiable console surface. v1 is limit-only (GTC), single-order, mainnet, cancels by venue order id only.

## Adjacent tasks (out of scope)
- Market orders, FAK/FOK, GTD/expiration, order expiry, batch orders, post-only as a first-class control, builder-code attribution, fees.
- Session keys (`signerType = SESSION_KEY`) and the session-signer signature wrapper.
- Gasless/relayer flows, deposit-wallet creation, splitting/merging/redeeming positions, withdrawals.
- WebSocket user stream / order updates, order-state tracking, reconciliation, heartbeat helper.
- Any bus-facing `ExecutorService` / strategy wiring — this spec ships the SDK + prototype CLIs only.
- Automatic retries, rate-limit modeling, per-venue fee modeling.
- Proxy (`POLY_PROXY`) and Gnosis Safe (`GNOSIS_SAFE`) wallet types — Deposit Wallet (3) and EOA (0) only if trivial.

## Known upstream risk
`Polymarket/py-sdk` issue **#305** (open, needs-triage): the CLOB's neg-risk **BUY** allowance gate still demands a pUSD allowance to the retired v1 Neg Risk Adapter `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296`, while `setup_trading_approvals()` (since #178/#179) no longer grants it. A freshly provisioned Deposit Wallet therefore gets `400: not enough balance / allowance ... spender: 0xd91E...`. We inherit this only if we copy the SDK's approval set verbatim. In-house we (a) approve pUSD/CTF to whatever spender the CLOB actually names, including the retired adapter if required, and (b) parse the `spender` out of the 400 body and self-heal, instead of resolving against the already-maxed `neg_risk_exchange`. **Whether approving the retired adapter yields settled fills is unproven** — task 5 is a live neg-risk probe that must pass before this is considered fixed. SELL (CTF `setApprovalForAll`) neg-risk is unverified and probed in the same task.

## Design decisions
- **Venue-agnostic seam, second impl**: `StandardOrder`/`OrderResult`/`CancelResult` + `ExecutionClient` protocol stay in `src/execution/`; the Polymarket impl lives in `src/venues/polymarket/execution.py`, ported signing in `src/venues/polymarket/signing.py`, approvals in `src/venues/polymarket/approvals.py`, auth in `src/venues/polymarket/auth.py`.
- **Seam widening (venue-agnostic, driven by PM)**:
  - `OrderResult.oid` becomes `int | str | None` and `ExecutionClient.cancel` takes `oid: int | str`; Polymarket order ids are `0x`+64-hex hashes, Hyperliquid's are ints. Each client validates its own form and raises `ExecutionError` on a mismatch (e.g. HL given a non-int).
  - `OrderStatus` gains `pending` (Polymarket's `status="delayed"`: accepted but not yet resting). Mapping: `live → resting`, `matched → filled`, `delayed → pending`, per-order error → `error`.
  - `cancel_by_cloid` is **removed from `ExecutionClient`** and moved to a separate `CloidCancellable` protocol implemented only by Hyperliquid. Polymarket has no client-supplied cloid (its order id is a deterministic order hash, not caller-chosen), so it does not implement it. There is no `NotImplementedError` stub.
- **Deposit Wallet signing**: `signatureType = 3`; `maker == signer == deposit wallet` address; the EOA signs the **nested** `TypedDataSign` (primary type `TypedDataSign`, `contents` = the `Order` struct, inner domain name `DepositWallet` v1, `verifyingContract` = the deposit wallet). The 65-byte EOA signature is then suffixed with the ERC-7739 trailer (`appDomainSeparator` + `contentsHash` + contents type string + 4-hex length). `wrap_deposit_wallet_signature` is **not** used — it is a session-key concern, not owner order signing.
- **Signing ported, not hand-rolled**: port `build_order_typed_data`, `build_order_signature`, `build_hmac_signature`, `sign_api_key_auth`, the amount math (`parse_amount`, `round_down/up`, `decimal_places`), the tick-grid/rounding config, and the order-hash timestamp/salt rules from `Polymarket/py-sdk` (MIT, Copyright 2026 Polymarket), converting dataclasses/pydantic to msgspec `Struct`s and plain types at the adapter boundary. Deps already present: `eth-account`, `eth-utils`, `httpx`, `msgspec`; `eth-abi` arrives transitively via `eth-account` and is added explicitly.
- **Order struct (EIP-712 `Order`)**: `salt` (53-bit random from `secrets.randbits(53)`), `maker`, `signer`, `tokenId` (`asset_id` as uint256), `makerAmount`, `takerAmount`, `side` (BUY=0, SELL=1), `signatureType`, `timestamp` (epoch ms), `metadata` (`bytes32(0)` always), `builder` (`bytes32(0)` — no attribution). `expiration` is sent in the wire body but is **not** part of the signed struct.
- **Protocol version**: `protocol_version = "3"` when the `asset_id` is a v2 position id, else `"2"`; `verifyingContract` is `exchange_v3` for v2 position ids, otherwise `standard_exchange` (standard) or `neg_risk_exchange` (neg-risk). Mirrors `is_v2_position_id` / `resolve_order_exchange_address`.
- **Amount math owned by us**: 6-decimal fixed-math (`makerAmount`/`takerAmount`). BUY: `taker = round_down(size, size_dp)`, `maker = parse_amount(round_amount(taker * price, amount_dp))`. SELL: `maker = round_down(size, size_dp)`, `taker = parse_amount(round_amount(maker * price, amount_dp))`. Rounding config is the exact tick table (below). Fail closed on unknown tick or price off the grid.
- **Fail-closed validation**: reject unknown venue, empty/malformed `asset_id`, non-positive size/price, price not on the market tick grid within `[tick, 1 - tick]`, unsupported `tif` for PM, and `reduce_only=True` (PM has no reduce-only field — reject rather than silently ignore).
- **Time-in-force (PM v1)**: `gtc` → `orderType="GTC"`; `alo` → `orderType="GTC"` + `postOnly=True`; `ioc` → rejected (no limit-IOC mapping). Hyperliquid keeps `gtc/ioc/alo`.
- **Auth two-layer**: L1 `ClobAuth` EIP-712 (domain `ClobAuthDomain` v1, chainId 137, message `"This message attests that I control the given wallet"`) signs once to create/derive L2 credentials; every authenticated request carries `POLY_ADDRESS`, `POLY_SIGNATURE` (HMAC-SHA256 over `timestamp + method + path + body`, base64url), `POLY_TIMESTAMP`, `POLY_API_KEY`, `POLY_PASSPHRASE`. Credentials are derived once at client construction and reused; optionally loaded from env to skip derivation.
- **Approvals / #305**: read current allowances first (`GET /balance-allowance`); only grant what is missing. Required: BUY → pUSD `approve(spender, max)`; SELL → CTF `setApprovalForAll(spender)`. Spender for a normal order is the exchange; for neg-risk BUY the CLOB may name the retired adapter `0xd91E...`. The recovery path parses `spender: 0x...` from the 400 body and approves **that** spender, then cancels/retries the read — never the hardcoded already-maxed `neg_risk_exchange`. No automatic mid-order retry in v1: the probe/recovery is an explicit setup step, and a place that fails on allowance surfaces a clear `ExecutionError` naming the spender.
- **Persistent transport**: one long-lived `httpx.AsyncClient` (lazily created), `aclose()`, async context manager — same shape as `HyperliquidExecutionClient`. No `Service` base, no `EventBus`.
- **No automatic retries (v1)**: exactly one POST per call. `ExecutionError` covers transport failures, non-200 responses and top-level error payloads; it does **not** carry a cloid for PM (there is none).
- **Secrets**: `POLYMARKET_PK` (EOA private key) and `POLYMARKET_WALLET` (deposit wallet address) read from env via `load_dotenv` in the prototype config; optional `POLYMARKET_API_KEY` / `POLYMARKET_API_SECRET` / `POLYMARKET_API_PASSPHRASE` to skip L1 derivation. Keys are never logged; the derived EOA and wallet addresses are.
- **Offline signing proof**: `--selfcheck` builds a fixed nested `TypedDataSign`, signs with the configured EOA, appends the ERC-7739 trailer, strips the trailer to recover the EOA, and asserts it equals the configured signer — proving the hardest signing path without touching the network.
- **Prototypes live under `script/prototypes/`**: move `script/exec` → `script/prototypes/hyperliquid_exec` (pure move; command becomes `uv run python -m script.prototypes.hyperliquid_exec`); add `script/prototypes/polymarket_exec` with the same `place` / `cancel` / `--dry-run` / `--selfcheck` / `--timeout` shape. `polymarket_exec` is the human-verifiable surface.
- **Mainnet only**: CLOB base URL fixed to `https://clob.polymarket.com`, chain id 137.

## Key constants / config
| Item | Value |
|---|---|
| CLOB base URL | `https://clob.polymarket.com` |
| Chain id | `137` (Polygon) |
| Collateral token (pUSD, 6 dp) | `0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB` |
| Conditional tokens (CTF) | `0x4D97DCd97eC945f40cF65F87097ACe5EA0476045` |
| Standard exchange | `0xE111180000d2663C0091e4f400237545B87B996B` |
| Neg-risk exchange | `0xe2222d279d744050d28e00520010520000310F59` |
| Exchange v3 (v2 position ids) | `0xe3333700cA9d93003F00f0F71f8515005F6c00Aa` |
| Neg-risk adapter (retired v1; CLOB still checks for BUY) | `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296` |
| Neg-risk collateral adapter (current) | `0xadA2005600Dec949baf300f4C6120000bDB6eAab` |
| Order EIP-712 domain | name `Polymarket CTF Exchange`, version `2` (or `3` for v2 position ids), chainId `137`, verifyingContract = exchange |
| Deposit Wallet EIP-712 inner domain | name `DepositWallet`, version `1`, chainId `137`, verifyingContract = deposit wallet |
| L1 auth EIP-712 domain | name `ClobAuthDomain`, version `1`, chainId `137`; message `This message attests that I control the given wallet` |
| signatureType | `3` (Deposit Wallet); `0` (EOA) |
| Amount decimals | `6` (fixed-math) |
| Salt | 53-bit random (`secrets.randbits(53)`) |
| `metadata` / `builder` | `0x` + 64 zeros |
| Tick rounding config (tick → amount dp, price dp, size dp) | `0.1 → 3,1,2`; `0.01 → 4,2,2`; `0.005 → 5,3,2`; `0.0025 → 6,4,2`; `0.001 → 5,3,2`; `0.0001 → 6,4,2` |
| PM TIF wire map | `gtc → GTC`; `alo → GTC + postOnly=True`; `ioc → rejected` |
| PM status map | `live → resting`; `matched → filled`; `delayed → pending`; per-order error → `error` |
| L2 auth headers | `POLY_ADDRESS`, `POLY_SIGNATURE`, `POLY_TIMESTAMP`, `POLY_API_KEY`, `POLY_PASSPHRASE` |
| Automatic retries (v1) | `0` |
| Default timeout | 10s (`--timeout <s>` overrides per command) |
| Env vars | `POLYMARKET_PK`, `POLYMARKET_WALLET`, optional `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_API_PASSPHRASE` |
| Deps added | `eth-abi` (explicit; already transitive) |
| CLI | `uv run python -m script.prototypes.polymarket_exec` with `balance [--token <id>] [--conditional]`, `place [--tif gtc|alo] [--cloid]`, `cancel --oid <0x...>`; global `[--dry-run] [--selfcheck]`, per-command `[--timeout <s>]` |

## Standard models (fields, zero code)
- `StandardOrder` (unchanged): `venue`, `asset_id`, `direction`, `size`, `price`, `order_type` = "limit", `tif` (`gtc`/`ioc`/`alo` = "gtc"), `reduce_only` = False, `client_order_id` = None.
- `OrderResult` (**changed**): `status` (`resting`/`filled`/**`pending`**/`error`), `oid` (**`int | str | None`**), `filled_size` (`Decimal | None`), `avg_price` (`Decimal | None`), `error` (`str | None`), `client_order_id` (`str | None`).
- `CancelResult` (unchanged): `status` (`success`/`error`), `error` (`str | None`).
- `ExecutionVenue` (**changed**): `Literal["hyperliquid", "polymarket"]`.
- `ExecutionClient` (**changed**): `place_order`; `cancel(venue, asset_id, oid: int | str)`; `aclose`. `cancel_by_cloid` removed.
- `CloidCancellable` (**new protocol**): `cancel_by_cloid(venue, asset_id, cloid)`; implemented by `HyperliquidExecutionClient` only.
- `ExecutionError` (unchanged): carries `client_order_id` (`str | None`); for PM it is `None`.

## Service topology (target state)
| Service | Bases | SUBSCRIBES_TO | PUBLISHES |
|---|---|---|---|
| — | none — | — | — |

No bus service is added or changed. Both clients are plain objects; a future strategy service will hold them.

## Files touched
| File | Change |
|---|---|
| `src/execution/models.py` | widen `oid` to `int \| str \| None`; add `pending`; add `"polymarket"` to `ExecutionVenue` |
| `src/execution/client.py` | widen `cancel` oid; remove `cancel_by_cloid`; add `CloidCancellable` protocol |
| `src/venues/hyperliquid/execution.py` | validate int oid in `cancel`; implement `CloidCancellable` |
| `src/venues/polymarket/signing.py` | new — ported EIP-712 order typed data, ERC-7739 trailer, HMAC, ClobAuth, amount math, tick config, recover check |
| `src/venues/polymarket/auth.py` | new — L1 headers, create/derive L2 credentials, L2 header resolver |
| `src/venues/polymarket/approvals.py` | deferred to task 6 — read allowances, grant pUSD/CTF to the exact spender, 400-spender self-heal (no code in task 5: this wallet is already fully approved) |
| `src/venues/polymarket/execution.py` | new — `PolymarketExecutionClient`: validation, conversion, async POST, cancel-by-oid |
| `script/prototypes/hyperliquid_exec/__main__.py` + `config.py` | moved from `script/exec/` |
| `script/prototypes/polymarket_exec/__main__.py` + `config.py` | new — `balance` (incl. `--conditional`), `place`/`cancel`, `--dry-run`, `--selfcheck`, `--timeout` |
| `script/exec/` | removed (moved) |
| `pyproject.toml` | add `eth-abi` |
| everything else | unchanged |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Move `script/exec` → `script/prototypes/hyperliquid_exec` (pure move + package `__init__`s) | `uv run python -m script.prototypes.hyperliquid_exec --selfcheck` logs `recovered == configured`; `... place --asset #12090 --direction buy --size 20 --price 0.5 --dry-run` logs the same wire fields as before; `uv run python -m script.exec` no longer resolves | c99cbb8 |
| 2 | Seam widening: `oid: int \| str \| None`, `pending`, `CloidCancellable`; HL validates int oid | `uv run ty check` clean; HL `cancel --oid 123` still works and `--oid 0xabc` exits 1 with a clear "expected integer" error; `apply` compiles against the widened `OrderResult` | 7eda168 |
| 3 | `src/venues/polymarket/signing.py` (ported) + `polymarket_exec --selfcheck` | `uv run python -m script.prototypes.polymarket_exec --selfcheck` builds a fixed nested `TypedDataSign`, signs, appends the ERC-7739 trailer, recovers the EOA, and logs `recovered == configured`; a deliberately wrong key reports mismatch; a unit assertion confirms the trailer length/shape | 0a07bba |
| 4 | L1 `ClobAuth` → L2 credential derive + HMAC (`auth.py`) — no orders | `uv run python -m script.prototypes.polymarket_exec` authenticated read (e.g. `GET /balance-allowance`) returns the wallet's allowances; a wrong secret yields a clear auth error, not a crash | 370c520 |
| 5 | Approvals check — **no code** (already funded) | `uv run python -m script.prototypes.polymarket_exec balance` shows the wallet's collateral allowance to every CLOB-tracked spender (including the retired `0xd91E...`) at MAX, so no grant is needed on this wallet; the grant path and the `400 → spender` probe move to task 6 | e82a396 |
| 6 | `PolymarketExecutionClient.place_order` — dry-run then one small live neg-risk order; also `balance --conditional` for the ERC-1155 side | `... balance --conditional --token <id>` reads the conditional-token (CTF) allowance the SELL side depends on; `... place --asset <token> --direction buy --size <n> --price <px> --dry-run` logs the signed-order wire fields; the live run returns an `OrderResult` (`resting`/`filled`/`pending`) with the `0x` order id logged and the order visible in the Polymarket UI; an allowance `400` names/self-heals the exact `spender` | 8c54ec6, 1da47c0 |
| 7 | Cancel by oid + finalize prototype | `... cancel --oid <0x...>` logs an `CancelResult`; cancelling the task-6 order succeeds and the UI order disappears; `--tif alo` places a post-only GTC and `--tif ioc` is rejected | df72db8 |