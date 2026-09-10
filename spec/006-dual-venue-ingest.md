# spec: 006 — Dual-venue ingest script (TOML config → parquet) — what we doing

## Overall task

Add `script/ingest/`: one process that ingests **both** venues into one parquet tree, driven by a TOML config listing Polymarket token ids and Hyperliquid outcome encodings as **independent lists**. Reuses the existing services unchanged (feeds, book services, `ParquetSink`, `run_all`) — the script is pure composition: one bus, one sink with the merged model list, four services. Config validation **fails fast** on malformed ids / unknown keys; limit breaches **warn** and continue. A `--dry-run` makes config state human-verifiable without connecting.

Both existing mains stay working (single-venue entry points).

## Adjacent tasks

- Sharding across multiple HL connections when > 500 coins — later
- Dynamic subscribe/unsubscribe mid-run — later (spec/002 follow-up)
- Strategy layer consuming cross-venue `Book`s — this script's data feeds it
- Replay / gap detection over conn/seq — spec/002
- More venues (Kalshi, HIP-3) — add a config section + services here

## Design

- **Run**: `uv run python -m script.ingest <config.toml> [--flush-rows N] [--dry-run]` from repo root (`-m` puts cwd on sys.path; repo uses namespace packages — no `__init__.py`).
- **Config** (`msgspec.toml.decode`, `forbid_unknown_fields=True` → typos are hard errors):

```toml
[polymarket]
assets = ["105424657244...", "349453583996..."]   # ERC-1155 token ids

[hyperliquid]
coins = ["14801", "14800"]                        # outcome encodings, '#' optional
```

  Both sections required, non-empty (single-venue ingest → use the venue main).
- **Validation** (before any wiring): PM ids must be non-empty digit strings; HL encodings must normalize to `#<int>` (reuse `_normalize_coin` semantics — **promote it** from `src/venues/hyperliquid/__main__.py` to public `normalize_coin` in `src/venues/hyperliquid/feed.py`, `__main__` re-imports; no behavior change). Any malformed id → log error, exit 1. Duplicates within a venue's list → **warn + dedupe** (keep first).
- **Warnings** (hard-coded constants, log before connecting):
  - PM: `len(assets) > 100` → warn: single-subscription sanity cap; the documented 100-token market-channel cap was removed 2025-05-28, no limit today — heads-up only.
  - HL: `2 * len(coins) > 1000` → warn: per-IP limit of 1000 ws subscriptions at 2 subs/coin (l2 + l2Book); also 10 conns/IP, 30 new conns/min, 2000 outbound msgs/min.
- **Dry-run**: load config → validate → log warnings + resolved id lists (counts + truncated ids) → exit 0. No bus, no services, no sockets.
- **Live wiring**: `EventBus` → `ParquetSink` with 6 model specs (PM `polymarket_book`/`polymarket_price_change`, HL `hyperliquid_l2_snapshot`/`hyperliquid_l2_update`/`hyperliquid_l2_book_snapshot`, shared `Book` — already partitions by `venue=`) → `services = [sink, pm_book, pm_feed, hl_book, hl_feed]` → `ensure_sigint` + `run_all`. Sink `shutdown` flush order already guarantees last-write cleanup.

## Key constants

| Constant | Value | Source |
|---|---|---|
| `POLYMARKET_WARN_ASSETS` | 100 | historical CLOB market-channel cap, removed 2025-05-28 (changelog); sanity only |
| HL subscription limit | 1000 / IP; 2 subs/coin → warn > 500 coins | hyperliquid docs, rate-limits page |
| HL other limits | 10 conns/IP, 30 new conns/min, 2000 outbound msgs/min | same |
| `DEFAULT_FLUSH_ROWS` | 100_000 (imported from sink; `--flush-rows` override) | `src/sinks/parquet.py` |
| `DATA_DIR` | `data/` (imported) | `src/sinks/parquet.py` |

## Files touched

| File | Change |
|---|---|
| `script/ingest/__main__.py` | new — CLI, dry-run, compose + run |
| `script/ingest/config.py` | new — `IngestConfig` structs, TOML load, validation, warnings |
| `script/ingest/example.toml` | new — sample config with SCRATCH.md ids |
| `src/venues/hyperliquid/feed.py` | receive `normalize_coin` (moved from `__main__.py`) |
| `src/venues/hyperliquid/__main__.py` | import moved helper; zero behavior change |

## TODO

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 1 | Config model + loader + validation/warnings + example TOML + `--dry-run` in `__main__` | `uv run python -m script.ingest script/ingest/example.toml --dry-run` → counts + ids logged, exit 0, no warnings; a 101-PM-asset config → PM cap warning; `coins = ["abc"]` → clear error, exit 1; unknown TOML key → clear error, exit 1 | 2ab552d2fe9703b9febb878a5f2a8f27ec27078b |
| 2 | Dual-venue wiring: merged sink model list, 4 services, `run_all` | Real run with sample ids ~1 min → Ctrl-C → `data/book/venue=polymarket/…` **and** `venue=hyperliquid/…` plus both venues' event folders populated; startup logs show 5 services' topology | cda71be7ed121d0e0c3f2185f45c654e73da9420 |
| 3 | Verification pass | `uv run ruff format .` / `ruff check .` / `ty check` all clean; `--help` prints usage | — (verified: 49 files unchanged, all checks passed, `--help` prints usage; no code change) |
