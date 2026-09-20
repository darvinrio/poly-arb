# spec: 009 — Arb detection service — what we doing

## Overall task
First occupant of `src/strategies/` (reserved by spec 005): `ArbDetectService` keeps the latest `Book` per asset in memory, evaluates user-defined arb pairs from a TOML config (`script/arb/<name>.toml`), and publishes `ArbSignal` on the bus when a pair's long condition fires: `Σ(weight_i × ask_i) < target − edge` at top of book. The signal carries per-leg price/size/weight/stamps plus its own detection stamp. Consumers: parquet (`book` + `arb_signal` datasets) and telegram (real-time alert). New entry point `uv run python -m script.arb <toml>` composes the full run from a superset TOML. Detector is detector-only: no staleness logic, no execution — downstream decides.

## Adjacent tasks (out of scope)
- Short side: `Σ w·bid > target + edge` — schema-ready via `condition` field
- Execution stage: consumes `ArbSignal`, uses `max_size` + per-leg stamps for its own staleness/execution decisions
- Per-venue taker-fee modeling (baked into `edge` today); depth-walk sizing; downstream staleness filtering

## Design decisions
- **Pair = legs + target + sizes**: ≥2 legs `(venue, asset_id, weight)` + `target` + `min_size` + `max_size`. Token id is the only instrument key (no market field, no mapping code). Covers same-venue YES+NO, cross-venue YES/NO, negrisk multi-NO (target = N−1).
- **Long-only v1**; `condition` field exists now, accepts only `"long"`.
- **Detector-only**: no staleness evaluation, no timers; freshness is downstream's call via per-leg stamps.
- **Fire model**: edge-triggered (false→true), re-arm requires condition false again AND `cooldown_ms` elapsed — one alert per arb episode, flicker-proof.
- **Sizing**: fire iff `min_i(size_i/weight_i) ≥ min_size`; reported `size` = `min_i(size_i/weight_i)` uncapped. `max_size` inert in v1 (documented for execution stage).
- **Fees baked into edge**; no fee modeling.
- **Superset TOML**: `[polymarket]`/`[hyperliquid]` sections (reuse `script.ingest.config` patterns) drive subscriptions + book recording; `[[pairs]]` legs MUST reference subscribed instruments (ConfigError otherwise). Venue sections each optional; at least one required (unlike ingest — supports PM-only games). `script/ingest` stays the pure recorder.
- **Deterministic ids**: `id` = user-assigned integer index, duplicate = ConfigError; future stages fetch pair config by id.
- **Stamps**: legs carry their book's `timestamp_ms` (exchange) + `received_ts_ms` (arrival); signal carries `detected_ts_ms` (local epoch ms at detection).
- **Prices verified standardized**: both venues store 0..1 USDC decimals in `Book`; `Σ w·ask` mixes venues exactly, no conversion.
- **`--test-alert`**: publishes one synthetic `ArbSignal` after wiring — verifies log+parquet+telegram end-to-end without waiting for a real arb.

## Key constants / config
| Item | Value |
|---|---|
| `[arb]` defaults | `edge = "0.01"`, `cooldown_ms = "2000"` (each overridable per pair) |
| Required per pair | `id`, `condition`, `target`, `min_size`, `max_size`, `legs` |
| Validation | strict: forbid_unknown_fields, PM digit-strings, HL `normalize_coin`, weight/target/min_size > 0, ≥2 legs, unique ids, legs ⊆ subscribed instruments |
| CLI | `uv run python -m script.arb <config.toml> [--flush-rows N] [--dry-run] [--test-alert]` |
| Parquet datasets | `book`, `arb_signal` |
| Packages | `src/strategies/arb/` (models.py, service.py), `script/arb/` (config.py, `__main__.py`, `manu_v_manc.toml`) |

## TOML shape (config, not code)
```toml
[arb]                # defaults
edge = "0.01"
cooldown_ms = "2000"

[polymarket]         # optional section; at least one venue required
assets = [ "19101488..." ]

[hyperliquid]
coins = [ "25281" ]

[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "10"
max_size = "500"     # inert v1
edge = "0.02"        # optional overrides
cooldown_ms = "5000"
legs = [
    { venue = "polymarket",  asset = "19101488...", weight = "1" },
    { venue = "hyperliquid", asset = "25281",       weight = "1" },
]
```

## Event schema (fields, zero code)
- `SignalLeg`: venue, asset_id, weight, price, size, timestamp_ms, received_ts_ms (all per the approving discussion; Decimals)
- `ArbSignal`: pair_id (int), condition (Literal["long"]), target, cost, edge, size, legs (list[SignalLeg]), detected_ts_ms

## Service topology (target state)
| Service | Bases | SUBSCRIBES_TO | PUBLISHES |
|---|---|---|---|
| `ArbDetectService` | Publisher, Subscriber | `(Book,)` | `(ArbSignal,)` |

Existing venue services unchanged. Telegram gets `ArbSignal` formatter via the handler registry in the arb main (no sink change); ParquetSink unchanged (generic registry).

## Files touched
| File | Change |
|---|---|
| `src/strategies/arb/models.py` | new — SignalLeg, ArbSignal |
| `src/strategies/arb/service.py` | new — ArbDetectService |
| `script/arb/config.py` | new — structs, load/validate/resolve (reuses ingest venue-list logic) |
| `script/arb/__main__.py` | new — CLI, wiring, --dry-run/--test-alert |
| `script/arb/manu_v_manc.toml` | new — sample config |
| everything else | unchanged |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | `script/arb` config + `__main__` with `--dry-run` only: superset structs, strict validation incl. leg⊆instruments cross-check, sample TOML | `uv run python -m script.arb script/arb/manu_v_manc.toml --dry-run` logs resolved assets/coins/pairs/legs; malformed config exits 1 with a clear error | — |
| 2 | models + `ArbDetectService`: book store, asset→pairs index, long condition, edge+cooldown firing, min_size gate; wire into main | Live run: DEBUG per-pair evaluation lines track cost/edge/state; a satisfied pair fires an INFO `arb_signal` line with pair_id, cost, edge, size | 0d0092a |
| 3 | Parquet wiring: `(Book,"book")` + `(ArbSignal,"arb_signal")`; `--flush-rows` | `data/book/` and `data/arb_signal/` populate on a live run; `--test-alert` lands one synthetic `arb_signal` row | 06ad2b1 |
| 4 | Telegram: `format_signal` handler + wiring; `--test-alert` full path | `--test-alert` → message lands in chat (pair_id/edge/size/legs); a real fire also messages | b9375f3 |
