# spec: 007 — Telegram notify service — what we doing

## Overall task
Add a Telegram sink in `src/sinks/telegram/` that subscribes to the `EventBus` via the `Subscriber` mixin. Callers register `(event_type, handler)` pairs; on each matching event the sync handler is called and its returned string is broadcast to the configured chat via the Bot API `sendMessage`. Failures are logged and dropped — a Telegram outage never kills the pipeline. A standalone `__main__` provides the human verification: a sample publisher emits random `IntMessage`/`StringMessage` every 1–5s (modeled on `archive/stream_testing.py`) and the handlers format them into messages. A chore task first restructures the existing flat `src/sinks/` modules into a `src/sinks/parquet/` package so telegram and parquet sinks sit side by side.

## Adjacent tasks (out of scope, informed by repo)
- Wiring the Telegram service into venue mains with real events (book snapshots, price alerts) — later
- Async handlers, retry/persistence of dropped messages, outbox pattern — later
- Interactive replies (bot `getUpdates`), per-chat routing — later
- Kalshi / HIP-3 venues — same sinks, new models

## Design decisions
- **Chore first**: flat `src/sinks/parquet.py` + `src/sinks/schema.py` become the namespace package `src/sinks/parquet/` with `service.py` (the `ParquetSink`, matches `core/service.py` naming) and `schema.py` (msgspec→polars derivation, only used by the parquet sink). No behavior change; only import paths move
- **Handler registry**: `TelegramService(Subscriber)` constructor takes `handlers: Mapping[type[object], Callable[[object], str]]`; the service subscribes to exactly those event types (bus does exact-type filtering — same registry pattern as spec 004). Unknown events never reach the service. `SUBSCRIBES_TO` = handler keys, `PUBLISHES` = ()
- **Run loop**: queue pump processes events sequentially — get event, call sync handler, POST `https://api.telegram.org/bot{token}/sendMessage` with json `{"chat_id": ..., "text": ...}` via `httpx.AsyncClient`, log sent at info. Sequential sends are the natural rate limiter
- **Failure policy (log & continue)**: handler exceptions and send errors (non-2xx, network, timeout) are logged at warning and the message is dropped — never raised into `run_all`, so a Telegram outage cannot cancel feed/sink services. No retry in task 1; 429 `retry_after` backoff lands in the hardening task
- **Shutdown**: `shutdown()` closes the httpx client; idempotent, safe after cancellation
- **Config**: `config.py` helper calls `load_dotenv()` then reads `TELEGRAM_API_TOKEN`/`TELEGRAM_CHAT_ID`; missing/empty values are a hard error with a clear message (the service cannot run unconfigured)
- **Sync-only handlers**: `Callable[[object], str]`, formatting only, no bus access (per decision)
- **Sample wiring**: standalone `__main__` composes `run_all([telegram_service, sample_publisher])` — a local `SamplePublisher(Publisher)` service emits a random `IntMessage` or `StringMessage` every 1–5s forever; handlers format `"int: {value}"` / `"string: {value!r}"` style messages. Ctrl-C is the only exit
- **Namespace packages**: repo has no `__init__.py` anywhere; both new dirs follow that convention

## Key constants / config
| Constant | Value |
|---|---|
| Endpoint | `https://api.telegram.org/bot{token}/sendMessage` |
| Env (`.env`) | `TELEGRAM_API_TOKEN`, `TELEGRAM_CHAT_ID` |
| Sample cadence | random 1–5s (`random.randint(1, 5)`) |
| Sample events | `IntMessage`, `StringMessage` from `src/common/models.py` |
| HTTP timeout | 10s |
| Telegram message limit | 4096 chars — truncate (hardening task) |
| New deps | `httpx`, `python-dotenv` (via `uv add`) |
| Parquet package layout | `src/sinks/parquet/service.py`, `src/sinks/parquet/schema.py` |

## Files touched
| File | Change |
|---|---|
| `src/sinks/parquet.py` → `src/sinks/parquet/service.py` | chore — moved, internal schema import updated |
| `src/sinks/schema.py` → `src/sinks/parquet/schema.py` | chore — moved |
| `src/venues/polymarket/__main__.py`, `src/venues/hyperliquid/__main__.py`, `script/ingest/__main__.py` | chore — import path `src.sinks.parquet` → `src.sinks.parquet.service` |
| `src/sinks/telegram/config.py` | new — `.env` loading + `TELEGRAM_*` env read |
| `src/sinks/telegram/service.py` | new — `TelegramService` (registry, pump, send, log-&-drop) |
| `src/sinks/telegram/__main__.py` | new — `SamplePublisher` + handler wiring + `run_all` |
| `pyproject.toml` | new deps `httpx`, `python-dotenv` |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Chore: restructure `src/sinks/` into `src/sinks/parquet/` package, update the 4 import sites | Short PM main run (~1 min → Ctrl-C) still records `data/polymarket_book/...` exactly as before; `script/ingest` imports resolve; `ruff`/`ty` clean | 41e37ab |
| 2 | Deps + config + `TelegramService` + standalone `__main__` (sample publisher, Int/String handlers) | `uv run python -m src.sinks.telegram` → a Telegram message lands in the chat every 1–5s; Ctrl-C exits clean; `ruff`/`ty` clean | 05c6bd5 |
| 3 | Hardening: 429 `retry_after` backoff, 4096-char truncation, drop-warning rate limiting | Same run still delivers; with a deliberately wrong chat id the service logs drop warnings and keeps running instead of crashing | f4ffbc2 |
