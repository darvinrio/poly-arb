# spec: 005 — Service hierarchy & package restructure — what we doing

## Overall task
Restructure `src/` around a nominal service hierarchy: `Service` becomes an ABC holding the bus, with `Publisher` (exposes `publish`) and `Subscriber` (exposes `subscribe`) as capability mixins — so a service declares what it is, not what it happens to construct. Every service also declares its bus wiring as class-level `SUBSCRIBES_TO` / `PUBLISHES` tuples for a one-grep topology map, and `run_all` logs that topology at startup so the declared wiring is verifiable on every run. Alongside, the package layout is reorganized by role: `core/` (bus + service), `venues/` (exchange feeds + book services), `sinks/` (parquet recording), `common/` (shared models), `strategies/` (future arb detection). Zero behavior change: both mains must behave identically before and after.

## Adjacent tasks (out of scope, informed by repo)
- `ArbDetectService` consuming `Book`, publishing `ArbSignal` — first occupant of `src/strategies/` (this spec builds the base classes it will extend)
- Gap detection / replay tooling over recorded conn/seq streams — later (spec/002)
- Cross-venue arb detection over recorded books — later
- Kalshi / HIP-3 venues — same service hierarchy, new venue packages
- Bus durability / replay-queue support — bus itself untouched here

## Design decisions
- **ABC hierarchy over Protocol** — `Service(ABC)` with `bus: EventBus` set in `__init__`, abstract `async run()`, and a default no-op `async shutdown()` (the runner contract needs it; only the sink overrides). `Publisher(Service)` adds `publish(event)` → `self.bus.publish(event)`; `Subscriber(Service)` adds `subscribe[T](event_types)` → `self.bus.subscribe(event_types)`. Both-capability services use `class OutcomeBookService(Publisher, Subscriber)` — MRO-safe because only `Service` defines `__init__`. `run_all`'s `Sequence[Service]` becomes nominal instead of structural; `ensure_sigint` unchanged
- **Feeds become Publisher services, bus-only** — `L2Feed`/`ClobMarketFeed` drop the `on_event` callback; constructors become `(coins, bus)` / `(asset_ids, bus)` and `_handle` calls `self.publish(stamped)`. Standalone no-bus use is lost — accepted for uniformity: every service is wired only via the bus
- **Declarations as annotated class attributes** — `SUBSCRIBES_TO: tuple[type[object], ...] = ()` and `PUBLISHES: ... = ()` on `Service`, overridden per service. Plain annotated attrs (not `ClassVar`) so `ParquetSink` can assign its tuple per-instance in `__init__` without tripping `ty` — its subscription set is derived at runtime from the `models` argument and can't be static. Grep `SUBSCRIBES_TO`/`PUBLISHES` gives the full wiring map; empty `()` means "declared nowhere / derived"
- **Topology log at startup** — `run_all` logs one line per service: `name topology: subscribes=[...] publishes=[...]`, reading instance attrs (so the sink's dynamic tuple shows). Makes the declarations live and human-verifiable rather than grep-only
- **Full re-layout** (namespace packages, no `__init__.py`, matching current style):
  - `src/core/` — `bus.py` (moved from `event_stream/bus.py`, unchanged), `service.py` (moved from `event_stream/service.py`, rewritten per above)
  - `src/common/models.py` — unmoved, unchanged
  - `src/venues/hyperliquid/` — `models.py`, `feed.py`, `book.py`, `__main__.py` (moved from `src/hyperliquid/`)
  - `src/venues/polymarket/` — same set (moved from `src/polymarket/`)
  - `src/sinks/` — `schema.py` (moved from `event_stream/schema.py`, unchanged), `parquet.py` (moved from `event_stream/parquet_sink.py`; sink becomes `Subscriber`)
  - `src/strategies/` — created only when the first strategy lands (git doesn't track empty dirs)
  - stale `src/hip4/` (only `__pycache__`) deleted
- **Entry points move** — `uv run python -m src.venues.polymarket <asset_id> [...]` and `uv run python -m src.venues.hyperliquid <encoding> [...]`
- **Task ordering** — moves first (pure rename, imports only), hierarchy second (behavior-neutral wiring change), declarations + topology log third (pure metadata). Each step keeps mains runnable and verifiable

## Service topology (target state)
| Service | Bases | SUBSCRIBES_TO | PUBLISHES |
|---|---|---|---|
| `L2Feed` | `Publisher` | `()` | `(StampedL2Snapshot, StampedL2Update, StampedL2BookSnapshot)` |
| `ClobMarketFeed` | `Publisher` | `()` | `(StampedBookEvent, StampedPriceChangeEvent)` |
| `OutcomeBookService` | `Publisher, Subscriber` | `(StampedL2Snapshot, StampedL2Update, StampedL2BookSnapshot)` | `(Book,)` |
| `ClobBookService` | `Publisher, Subscriber` | `(StampedBookEvent, StampedPriceChangeEvent)` | `(Book,)` |
| `ParquetSink` | `Subscriber` | dynamic — set in `__init__` from `models` | `()` |

## Key constants / config
| Item | Value |
|---|---|
| Entry points | `python -m src.venues.polymarket`, `python -m src.venues.hyperliquid` |
| Packages | `src/core/`, `src/common/`, `src/venues/{hyperliquid,polymarket}/`, `src/sinks/` |
| Declarations | `SUBSCRIBES_TO`, `PUBLISHES` — tuples of event types, default `()` |
| Runner contract | unchanged: fail-fast `run_all`, reverse-order `shutdown`, sink flushes last |

## Files touched
| File | Change |
|---|---|
| `src/core/bus.py` | moved from `src/event_stream/bus.py`, unchanged |
| `src/core/service.py` | moved from `event_stream/service.py`; `Service` Protocol → ABC + `Publisher`/`Subscriber`; topology log in `run_all` |
| `src/common/models.py` | unmoved, unchanged |
| `src/venues/hyperliquid/*` | moved; feed → `Publisher` (bus ctor), book → `Publisher, Subscriber`, main rewired |
| `src/venues/polymarket/*` | moved; same conversions |
| `src/sinks/schema.py` | moved from `event_stream/schema.py`, unchanged |
| `src/sinks/parquet.py` | moved from `event_stream/parquet_sink.py`; `ParquetSink(Subscriber)`, dynamic `SUBSCRIBES_TO` |
| `src/hip4/` | deleted (stale `__pycache__` only) |

## TODO
| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 1 | Directory moves: `core/`, `venues/{hyperliquid,polymarket}/`, `sinks/` (rename `parquet_sink.py`→`parquet.py`), delete stale `src/hip4/`; rewrite all imports; no class changes | `uv run python -m src.venues.polymarket <asset>` and `-m src.venues.hyperliquid <enc>` log exactly as before; `uv run ruff check .` and `uv run ty check` clean | f11373f |
| 2 | Service hierarchy: `Service(ABC)`/`Publisher`/`Subscriber` in `core/service.py`; 5 services converted (feeds take bus, drop `on_event`; books/sink use `self.publish`/`self.subscribe`); mains compose `list[Service]` as today | Both mains behave identically (same log lines, same parquet output via `--flush-rows 1000`); every service class subclasses the hierarchy; `ty`/`ruff` clean | 511170a |
| 3 | Declarations + topology log: `SUBSCRIBES_TO`/`PUBLISHES` filled on all 5 (sink dynamic in `__init__`); `run_all` logs per-service topology at startup | Startup shows `L2Feed topology: subscribes=[] publishes=[StampedL2Snapshot, ...]` etc. with real types; `grep -rn "SUBSCRIBES_TO\|PUBLISHES" src/` reads as the wiring map; mains unchanged otherwise; `ty`/`ruff` clean | accd524 |
