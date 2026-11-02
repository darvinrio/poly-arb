# spec: 012 — Production-demo arbitrage execution — what we doing

## Overall task

Build a standalone `script/arb_exec` entry point for the first mainnet production-demo run. It reuses the existing dual-venue feeds, standardized book services, `ArbDetectService`, parquet sink, Telegram sink, and venue execution clients, while leaving `script.arb` detector-only. The new command pulls and persists every decoded stamped venue book event plus every standardized `Book`, `ArbSignal`, and execution report; detects every pair in the supplied configuration; and, only when explicitly armed, submits buy-only IOC/FAK orders for all configured pair legs. Orders use the same contract quantity on every leg, with the cheapest leg sized to a configurable notional target (default `2` USDC, hard minimum `1` USDC), require the full quantity at the detected top ask, and never silently retry, sell, or compensate a partial arb. Polymarket execution uses a fixed per-asset `tick_size`/`neg_risk` map preloaded before live trading. The default run is observation-only; `--arm` is the explicit mainnet gate, and `--test-alert` is a no-connection self-test for Telegram.

The two operator inputs supplied for this work are subscription seeds, not yet executable configs: `script/arb/arm_v_lat.toml` contains six Polymarket assets for the Armenia/draw/Latvia markets, and `script/arb/swe_v_rom.toml` contains six Polymarket assets plus six Hyperliquid outcome coins for the Sweden/draw/Romania markets. They remain operator-owned files; execution pairs, sizing settings, and Polymarket metadata will be added or supplied before an armed run.

## Adjacent tasks (out of scope)

- Byte-for-byte WebSocket frame capture, control-frame persistence, and replay from an external journal; v1 stores decoded stamped events only.
- Short-side arbitrage, exits, sells, redemption, resolution handling, or automatic hedging of a one-leg fill.
- Automatic order retries, rate-limit backoff for orders, ambiguous-submission reconciliation, or automatic cancellation. IOC/FAK venue behavior may cancel its own unfilled quantity; the application only reports what happened.
- A one-second GTD/`expiresAfter` resting-order TTL. IOC/FAK is intentional and immediate-or-cancel; it is not a one-second expiry.
- Dynamic Polymarket `tick_size_change` handling, REST metadata discovery, metadata refresh, or neg-risk inference. The configured per-asset values are authoritative for this demo.
- Weighted execution sizing. The detector may retain its existing weight model, but `arb_exec` rejects non-unit leg weights rather than silently treating weighted orders as equal quantities.
- Testnet, multi-process coordination, durable Telegram outbox, user order streams, balance/allowance auto-repair, and a continuous unattended trading loop.
- Explicit total pair-notional caps, fee modelling, multi-leg non-unit weights, and orderbook traversal/depth-walk execution beyond the detected top ask. Orderbook traversal is a future task, not part of this demo.

## Known execution risks

- The operator has confirmed the `$1` minimum for this demo; v1 does not include a live minimum-probe task. The planner still reports a venue rejection rather than silently resizing or retrying.
- **Ceiling the derived quantity is a one-way bet, and it can cost more than it saves.** The coarsest step picks *which* grid the size must land on; rounding up picks the side, and the reason is notional, not the grid — flooring a fractional remainder plans a sub-`$1` order the Hyperliquid client rejects locally before sending, and a raw quantity below one step floors to `0` and passes every gate. The cost is that the plan can overspend by a whole step and can push the quantity above `max_size`, which is a skip. Measured against the `$1` and `$2` targets on a step-`1` grid: `PM 0.70 / HL 0.20, target 2` gives raw `10.000`, so nothing rounds either way; `PM 0.70 / HL 0.21, target 2` gives raw `9.524`, rounded up to `10` (`$2.10`) where `9` (`$1.89`) would have fitted a `max_size` of `9` and been sent; an HL-only pair at `0.99` with target `1` gives raw `1.010`, rounded up to `2` — a `$1.98` outlay on a `$1` target, and a skip under a `max_size` of `1`. The unadopted alternative is to floor and then add one step only when the floored size would fall below the confirmed `$1` minimum (or is `0`), which never overspends when a valid order exists at the floored size and never ships a sub-minimum order; it was not adopted because it makes `cheapest_leg_notional` land below `leg_notional_target` and turns the structural minimum into an explicit gate. Revisit before any target is set near `$1` or any shallow-ask HL-only pair is armed.
- IOC/FAK is not atomic across venues or legs. A first leg can fill while a second leg rejects or has an ambiguous transport outcome. The report records the exposure; v1 does not sell or hedge it.
- Polymarket `FAK` and Hyperliquid `IOC` are separate venue wire controls. The common order remains a buy with `tif="ioc"`; the Polymarket adapter must emit `orderType="FAK"`.

## Design decisions

- **Standalone CLI, shared core**: create `script/arb_exec/` as the command surface and keep the existing `script.arb` command unchanged. Reuse `src/strategies/arb`, venue feed/book services, `src/execution`, `src/sinks/parquet`, and `src/sinks/telegram` rather than copying their implementations.
- **All configured pairs**: execute every pair accepted by the strict arb-exec config, including same-venue and multi-leg pairs. There is no cross-venue-only filter. Every leg in a pair is included in the report and order plan.
- **Equal quantity per leg**: execution pairs must have unit leg weights in v1. The planner chooses the smallest venue-valid quantity for which the cheapest leg reaches `leg_notional_target`; it uses that same quantity for every leg. Existing detector `max_size` is an upper bound; a target-derived quantity above it is reported as a configuration/sizing error rather than reduced below the target.
- **IOC/FAK only**: the common order uses `direction="buy"` and `tif="ioc"`. Hyperliquid maps this to `Ioc`; Polymarket maps this to `FAK`. The Polymarket wire `expiration` remains `0`; no one-second deadline is added.
- **Top-of-book gate**: the signal's top-ask price and top-level size are the execution quote. The full derived quantity must be available at that level on every leg. The executor does not requote, walk deeper levels, or accept partial top-level liquidity.
- **Signal freshness**: `execution.max_signal_age_ms` defaults to `1000`; a signal older than this is reported as skipped before any order is built. This is a stale-signal gate, not an order TTL.
- **Report-only failures**: each leg's result is captured independently. No automatic retry, cancel, sell, or compensating order is issued. An order transport error is treated as ambiguous and carries the client order id when the venue provides one; the report preserves the error and identity.
- **Polymarket metadata**: each configured Polymarket asset must have one fixed `tick_size` and `neg_risk` value. Missing, duplicate, malformed, or conflicting metadata is a config error. The client cache is preloaded before the execution service can arm; live execution does not depend on a cold-start `GET /book` fallback.
- **Default observation mode**: `--validate` checks config only. The normal command and `--dry-run` run feeds, books, detection, parquet, and Telegram, but construct no authenticated execution clients and emit planned reports. `--arm` is required for any mainnet order and may be restricted to one pair with `--pair ID` for the first live demo. `--test-alert` is a dry-run-only self-test: after config validation, it publishes one synthetic `ArbSignal` and one synthetic `ExecutionReport`, sends both through the real Telegram sink, flushes the sinks, and exits without opening venue or execution connections.
- **Telegram self-test**: the synthetic messages must identify themselves as test messages and include one pair summary plus one planned-execution report. A successful test requires both messages to be confirmed before shutdown; missing Telegram credentials produce a clear warning and a non-zero self-test result, while ordinary observation remains best-effort.
- **Secrets**: `DOSAI_PK`, `POLYMARKET_PK`, `POLYMARKET_WALLET`, and optional Polymarket L2 credentials come from the existing environment-variable pattern. Private keys, credentials, and signed payloads are never logged. Telegram credentials are required for an armed run and for `--test-alert`, but remain an optional warning in ordinary observation mode.
- **No exits**: the script buys the detected arb only. Profit realization and position exit remain a later strategy.

## Key constants / config

| Item | Value |
|---|---|
| New entry point | `uv run python -m script.arb_exec <config.toml>` |
| Config-only mode | `--validate`; no WebSocket, HTTP, Telegram, or order connection |
| Observation mode | default or `--dry-run`; feeds/detection/sinks run, execution clients do not |
| Telegram self-test | `--test-alert`; validates config, publishes synthetic signal/report, sends both Telegram messages, flushes, and exits without venue/execution connections |
| Live mode | `--arm`; mainnet only, requires credentials and explicit operator action; no minimum-probe task |
| First-live filter | optional `--pair ID`; no flag means all configured pairs are eligible |
| Buy quantity | same quantity on every unit-weight leg, rounded up to the smallest venue-valid size |
| Cheapest-leg target | `[execution].leg_notional_target`, default `"2"`, finite and `>= "1"` |
| Confirmed minimum | `$1` USDC per venue; operator-confirmed, with no live probe in this spec |
| Stale-signal gate | `[execution].max_signal_age_ms`, default `"1000"` |
| Detector cap | existing `pairs[].max_size`; target-derived quantity above it is an error, not silently capped |
| Top liquidity | full derived quantity must fit the signal's top ask size on every leg |
| Hyperliquid TIF | `Ioc` |
| Polymarket TIF | `FAK` |
| Automatic order retries | `0` |
| Automatic order cancels | `0` from the application; venue IOC/FAK semantics may cancel unfilled quantity |
| Automatic sells/hedges | `0` |
| Parquet datasets | `polymarket_book`, `polymarket_price_change`, `hyperliquid_l2_snapshot`, `hyperliquid_l2_update`, `hyperliquid_l2_book_snapshot`, `book`, `arb_signal`, `execution_report` |
| Telegram events | `ArbSignal` and `ExecutionReport` only |
| Mainnet endpoints | existing fixed Polymarket CLOB and Hyperliquid exchange endpoints |

### TOML shape

The existing subscription files can be extended into an executable configuration. The execution-specific fields are deliberately separate from detector fields:

```toml
[execution]
leg_notional_target = "2"
max_signal_age_ms = "1000"

[arb]
edge = "0.01"
cooldown_ms = "2000"

[polymarket]
assets = ["..."]

[[polymarket.markets]]
asset = "..."
tick_size = "0.01"
neg_risk = true

[hyperliquid]
coins = ["..."]

[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    { venue = "polymarket", asset = "...", weight = "1" },
    { venue = "hyperliquid", asset = "...", weight = "1" },
]
```

For `arm_v_lat.toml`, the operator can define same-venue Polymarket pairs only. For `swe_v_rom.toml`, the operator can define cross-venue and/or same-venue pairs. The current files contain assets/coins only and must not be armed until pairs, execution settings, and every Polymarket metadata entry are present.

## Standard models (fields, zero code)

- `ExecutionLegReport`: `venue`, `asset_id`, `requested_size`, `price`, `requested_notional`, `status`, `oid_text`, `client_order_id`, `filled_size`, `avg_price`, `error`, `submitted_ts_ms`, `resolved_ts_ms`.
  - `oid_text` is a normalized string representation of a venue oid; it avoids persisting an `int | str` union directly in Parquet.
  - `status` distinguishes planned, filled, partial, resting, pending, error, and unknown outcomes.
- `ExecutionReport`: `pair_id`, `status`, `detected_ts_ms`, `started_ts_ms`, `completed_ts_ms`, `requested_size`, `cheapest_leg_notional`, `total_notional`, `error`, and `legs`.
  - `status` is `planned`, `filled`, `partial`, `error`, `skipped`, or `unknown`.
  - A report is emitted for a preflight skip as well as for an attempted order set, so every armed signal is observable.
- `ExecutionConfig`: strict TOML fields for `leg_notional_target`, `max_signal_age_ms`, and the fixed Polymarket metadata map.
- Existing `StandardOrder` remains venue-agnostic: venue-native asset id, buy direction, decimal size/price, `order_type="limit"`, `tif="ioc"`, and optional client order id.
- Existing `ArbSignal` remains the detector contract. The executor uses its `detected_ts_ms`, per-leg `received_ts_ms`, top ask `price`, and top-level `size`; no detector-side execution state is added.

## Service topology (target state)

| Service | Bases | SUBSCRIBES_TO | PUBLISHES |
|---|---|---|---|
| `ClobMarketFeed` | Publisher | — | `StampedBookEvent`, `StampedPriceChangeEvent` |
| `ClobBookService` | Publisher | stamped Polymarket events | `Book` |
| `L2Feed` | Publisher | — | `StampedL2Snapshot`, `StampedL2Update`, `StampedL2BookSnapshot` |
| `OutcomeBookService` | Publisher | stamped Hyperliquid events | `Book` |
| `ArbDetectService` | Publisher, Subscriber | `(Book,)` | `(ArbSignal,)` |
| `ArbExecutionService` | Publisher, Subscriber | `(ArbSignal,)` | `(ExecutionReport,)` |
| `ParquetSink` | Subscriber | all six stamped event types, `Book`, `ArbSignal`, `ExecutionReport` | — |
| `TelegramService` | Subscriber | `(ArbSignal, ExecutionReport)` | — |

The execution service owns the long-lived Polymarket and Hyperliquid clients. It preloads Polymarket metadata before accepting live signals, uses one in-flight execution per pair, and closes both clients during shutdown. Venue clients are not bus services and are never called from the detector.

## Files touched

| File | Change |
|---|---|
| `spec/012-arb-execution-demo.md` | new — this design and staged TODO |
| `script/arb_exec/__init__.py` | new — standalone command package |
| `script/arb_exec/config.py` | new — strict execution superset config, metadata map, pair/sizing validation |
| `script/arb_exec/__main__.py` | new — validate/dry-run/test-alert/arm CLI, service composition, Telegram formatters |
| `src/strategies/arb_exec/__init__.py` | new — execution strategy package |
| `src/strategies/arb_exec/models.py` | new — execution leg/report models and status literals |
| `src/strategies/arb_exec/plan.py` | new — equal-quantity planner, venue size grid and the preflight gates |
| `src/strategies/arb_exec/service.py` | new — signal consumer, sizing planner, per-pair execution state, report publisher |
| `src/venues/polymarket/execution.py` | change — map common IOC to Polymarket FAK and expose fixed metadata preload |
| `src/venues/polymarket/signing.py` | verified unchanged — the signed EIP-712 order carries no time-in-force, so FAK is a POST-body control only |
| `src/venues/hyperliquid/execution.py` | verified — existing `ioc -> Ioc` path and local `$1` minimum validation, docstrings corrected offline |
| `src/sinks/parquet/service.py` | verify generic registry handles the report schema; no new storage subsystem |
| `src/sinks/telegram/service.py` | unchanged — reuse handler registry and best-effort delivery |
| `script/prototypes/polymarket_exec/__main__.py` | change — `--tif ioc` help text now names the FAK mapping it actually produces |
| `tests/test_arb_exec.py` | new — config, sizing, freshness, top-size, report, and dry-run tests |
| `tests/test_polymarket_execution.py` | extend — FAK mapping and metadata preload tests |
| `tests/test_hyperliquid_execution.py` | new — offline `ioc -> Ioc` wire, signing and `$1` minimum tests |
| `script/arb/arm_v_lat.toml` | operator input; no edit in this spec task, later extended with pairs and metadata |
| `script/arb/swe_v_rom.toml` | operator input; no edit in this spec task, later extended with pairs and metadata |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not modify the two operator TOMLs, execution adapters, strategy services, sinks, or tests. The next task cannot begin until the human reviews this spec and explicitly authorizes the first implementation task. The TOMLs are data inputs and remain incomplete subscription seeds until the operator adds the execution fields and pair definitions.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec, including IOC/FAK replacing the original one-second TTL, the operator-confirmed `$1` minimum, and the `$2` cheapest-leg target | Human confirms the topology, config shape, report-only failure policy, no minimum-probe task, and that the current asset-only TOMLs will not be armed | — |
| 1 | Add strict `arb_exec` config/validation without network access; support the two asset lists, execution target, per-asset PM metadata, and all pair shapes | `uv run python -m script.arb_exec script/arb/arm_v_lat.toml --validate` reports a clear asset-only/incomplete-config error; after the operator adds pairs and metadata, the same command logs every resolved pair and metadata entry with no connections | `5ca620a` |
| 2 | Add standalone observation composition: all stamped event models, standardized `Book`, `ArbSignal`, and planned reports in Parquet; wire Telegram to signals/reports | `uv run python -m script.arb_exec <complete-config> --dry-run` starts both configured venues without creating execution clients, and the run log plus `data/` show the expected datasets and a Telegram signal when a pair fires | `3222305` |
| 3 | Add the no-connection `--test-alert` self-test to the dry-run path; publish one synthetic `ArbSignal` and one synthetic `ExecutionReport` through Parquet and the real Telegram sink | `uv run python -m script.arb_exec <complete-config> --dry-run --test-alert` validates first, confirms two distinct test messages in the Telegram sink log, writes one signal/report row, flushes, and exits without WebSocket, execution HTTP, or private-key loading | `34464f1` |
| 4 | Extend Polymarket execution with `ioc -> FAK` and a public fixed metadata preload; prove the existing Hyperliquid `ioc -> Ioc` path offline | Unit tests prove FAK wire typing, signed payload compatibility, metadata cache population, and rejection of missing/duplicate metadata; no authenticated request is made | `34464f1` |
| 5 | Implement the equal-quantity planner and preflight gates: target notional, venue size grid, `max_size`, signal age, and full top size | A dry-run synthetic signal with prices `0.10` and `0.80` and target `2` logs/plans quantity `20` per leg and total notional `18`; a top size below `20`, a stale signal, a non-unit weight, or a target below `1` produces a clear skipped/error report and no order | `34464f1`, `94555bc` |
| 6 | Add execution reports to the bus, Parquet, and Telegram; publish a report for planned, filled, partial, resting/pending, error, skipped, and ambiguous outcomes | Synthetic dry-run produces one `execution_report` row and one Telegram message with pair id, quantity, per-leg status, and normalized oid text; a rejected or partial fake result is visible without a compensating order | `34464f1` |
| 7 | Add live client wiring behind `--arm`, with optional `--pair ID`; validate secrets, fixed PM metadata, account/wallet types, and Telegram before starting the armed loop | With no `--arm`, a complete config never constructs authenticated clients; with a deliberately invalid secret/config, `--arm` fails before any order; the reviewer approves one pair and its expected quantity before proceeding | `34464f1` |
| 8 | Run one explicitly selected live production-demo pair, then inspect the exchange and all local reports; this is not a minimum-discovery probe | The operator runs the copied `--arm --pair ID` command, confirms the IOC/FAK order ids/fills in the venue UI plus `execution_report` and Telegram output, and records any partial or ambiguous exposure; no minimum discovery or test-probe order is added | — |
| 9 | Run the full configured production-demo set only after task 8 review | The operator runs the complete `--arm` command, confirms every selected pair produced an observable report, and explicitly accepts any partial/ambiguous exposure; no automatic sell or retry occurs | — |
| 10 | Final verification and retrospective | `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, and `uv run ty check` all pass; the human reviews the retrospective and any papercuts | — |

Each row is a separate permission gate. The human reviews and commits each completed task before the next row begins; commit hashes are back-filled only after the human commits.

## Deferred follow-up

Orderbook traversal/depth-walk execution is a future task after this demo. It should walk ask levels, calculate jointly available quantity at the configured prices, apply venue size grids across the traversed depth, and report or skip when the requested pair cannot be filled within the observed book. It is not part of the current top-of-book-only execution contract.

CLI validation consolidation is a future task after this demo. Move all command-line configuration validation into one shared folder, reuse it across the `arb_exec`, detector, ingest, and venue CLIs, and remove the duplicated validation without changing accepted configuration shapes or error behaviour.

Sizing-direction revisit is a future task, not scheduled. The planner rounds the target-derived quantity up onto the coarsest venue size grid, which protects the `$1` venue minimum at the cost of a possible whole-step overspend and a possible `max_size` skip. The analysis and the measured cases are in *Known execution risks*; any change to that direction must keep the equal quantity on every leg and must be re-checked against the confirmed per-venue minimum.
