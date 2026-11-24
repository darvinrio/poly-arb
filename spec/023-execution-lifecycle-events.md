# spec: 023 — venue-agnostic execution lifecycle events (audit only) — what we doing

## Overall task

Make the execution lifecycle observable as a stream of facts instead of a set of
private status fields. Today `ArbExecutionService` publishes three coarse
projections — `ArbSignal`, one `ExecutionReport` per attempt and an
`ExposureReport` only at `detected` / `halted` / flat / terminal — while every
transition between them lives in mutable service state (`service.py:816-820`)
and, at best, a log line. A `delayed` order's resolution polls, an absence that
was *refused*, a stuck-FAK cancel, and each repair rung are not facts on the bus
at all. `OrderResult.absent` (`src/execution/models.py:81`) is honest at the
venue layer and is then collapsed into `status="error"` plus an English sentence
inside a report leg, so "the venue has no record of this order" cannot be
queried, counted or replayed.

This spec introduces **two venue-agnostic lifecycle event types** and emits them
at every transition the service already performs. Emission is **audit only**:
the in-memory ledger stays authoritative, no fold is computed, no state is
restored on restart, no gating read is added, no order is built or cancelled
differently, and the existing `ExecutionReport` / `ExposureReport` datasets,
their schemas, their telegram formatters and their log lines are unchanged.

The spec also *records* the venue-agnosticism work that is deliberately **not**
done here (the closed `Venue` literals, the venue branches in the service and the
venue-shaped config), so the event model ships ready for those changes instead of
blocking on them.

## Why now

Specs 017 and 019 both chose "no new event type, no dataset change" to keep an
incident fix small (`spec/017...md:414-415`, `spec/019...md:183-185`). That call
was correct at the time and is now the reason the pending/unresolved branch is
the least auditable part of the system:

- **Not replayable.** The latch, unproven hold, repair rung, exit fence and
  cancel set exist only in RAM; a restart forgets them (a spec-019 known risk).
- **Not auditable.** "Why did it buy the Hyperliquid side?" is answered by
  reading logs, not the dataset.
- **Not attributable.** `absent` reads the same as a cancel or a malformed body
  once it reaches a column.
- **Not sequenced.** `detected` is re-published on every blocked repair pass
  (`service.py:2071`, `:2141`), so the one "event" that exists is a repeating
  status tick rather than a transition.

## Design decisions

### D1 — Two structs, venue-agnostic by construction

`src/strategies/arb_exec/lifecycle.py` defines `LegLifecycleEvent` and
`PairLifecycleEvent`. The only venue-typed field in either is `venue`, carried as
data; `venue_phase` carries the venue's own status text as an opaque string, never
as a branch. No phase name, column name or enum value may contain a venue name,
and adding a venue must not require editing the event schema — only that venue's
adapter and, later, the venue registry.

### D2 — Reuse the existing status vocabulary; add a phase vocabulary

`ExecutionLegStatus` (`src/strategies/arb_exec/models.py:25`) is already
venue-agnostic, so a leg event carries the resulting `status` rather than
duplicating it. New is only the `phase`, which names *what happened*, not *where*:

`LegPhase`:
`submitted`, `resolve.read`, `resolve.unavailable`, `absent.observed`,
`absent.refused`, `absent.cleared`, `cancel.requested`, `cancel.settled`,
`exit.submitted`.

`submitted`/`exit.submitted` mark a submission the service attempted; the paired
`evidence` says whether the venue accepted it, refused it before transmission, or
left the outcome unknown, so the phase alone never claims an order reached a
venue.

`PairPhase`:
`detected`, `skipped`, `planned`, `placed`, `latched`, `halted`, `repair.pass`,
`repair.completed`, `repair.unwound`, `repair.exhausted`, `watching`, `flat`.

### D3 — Evidence is typed data with a raw passthrough

The reason an outcome happened is the part that is most venue-specific, so it is
modelled as a closed, venue-neutral code plus two escape hatches:

`LegEvidence`:
`none`, `age_under_grace`, `no_submission_stamp`, `position_read_failed`,
`position_unreported`, `position_nonzero`, `record_absent`, `cancel_accepted`,
`cancel_refused`, `venue_rejected`, `transport_unknown`.

A leg event also carries `venue_phase: str | None` — the venue's own status text,
unmapped, for forensics — and both events carry `detail: str | None` for free
prose. The foldable vocabulary is `phase` + `evidence`; `venue_phase` is never
branched on. This is the venue-agnostic answer to `absent`, and it does **not**
change `OrderResult.absent` in this spec.

`venue_phase` is sourced from a new optional `OrderResult.venue_phase: str | None`
field, set by each venue client to its own raw status text on place and on
resolve (Polymarket's `live`/`matched`/`delayed`/`LIVE`/…, Hyperliquid's
`resting`/`waitingForFill`/`filled`/`canceled`/…). It is an additive field on an
existing result struct: no decision reads it, and a client that leaves it `None`
writes nulls. Without it the column would always be null, so this spec carries the
small client change rather than shipping a dead field.

### D4 — Explicit `attempt_id`, allocated per episode

Correlation is not `pair_id` alone: a pair can carry many incidents, and
`ExposureReport.trigger_detected_ts_ms` is only an implicit link. The emitter
allocates `attempt_id = f"{pair_id}-{n}"` from one monotonic per-process counter
`n` that is shared by every pair and never reset, so ids are unique for the run
(the `<pair_id>-` prefix is for readability, not sequence). `begin(pair_id)`
returns the pair's existing id while it still owns a live episode — a latched or
repairing pair keeps one id across its repair passes, its watch sweep and any
skipped signals it receives — and allocates a new id only when the pair has no
live episode. It keeps `pair_id -> attempt_id` and stamps every leg and pair
event in the episode with it. A pair that goes flat drops the mapping, so the next
incident gets a new id. No existing model gains a field.

### D5 — Audit only: emit, never fold

The emitter is a thin writer. It holds no ledger, reads no venue, gates nothing
and is never consulted by a decision. `LifecycleLog` takes the service's
`publish` callable (or `None` when disabled) and exposes `begin`, `emit_leg`,
`emit_pair`. Every emission is wrapped so an emitter failure logs at warning and
never propagates into an attempt or a repair pass. `_held`, `_unproven`,
`_pair_exposure`, `_latched_trigger`, `_repair_attempts`, `_watching`,
`_exit_fence`, `_cancelled` and the breaker remain the only authority.

Consequence, accepted: this spec does **not** make a run restart-recoverable and
does **not** make `execution_report` derivable from `leg_lifecycle_event`. Both
are deferred (see *Future segments*).

### D6 — Emission points mirror existing transitions exactly

No transition is invented and none is re-ordered. Each emission is placed
immediately after the state change it describes:

| Existing site | Event emitted |
|---|---|
| `_dispatch` in-flight refusal (`:1030`) | `pair.skipped`, reusing the live episode id |
| `_execute_guarded` entry (`:1090`) | `pair.detected` |
| preflight / gate refusal (`:1093`, `:1098`, `:1108`, `:1113`) | `pair.skipped` with the reason |
| observation planned (`:1101`) | `pair.planned` |
| `_attempt` returns (`:1126`) | `pair.placed` |
| `_place` returns (all four branches, `:3421`–`:3454`) | one `leg.submitted` (`buy`) or `leg.exit.submitted` (`sell`), for attempt, completion and unwind legs alike |
| `_publish_exposure(detected)` (`:1131`) | `pair.latched` |
| `_trip_breaker` (`:1133`) | `pair.halted` |
| `_read_order` per call (`:1648`) | `leg.resolve.read` |
| no `OrderResolvable` client (`:1372`) | `leg.resolve.unavailable`, once per leg per episode |
| `result.absent` (`:1377`) | `leg.absent.observed` with `evidence=record_absent` |
| `_absent_leg` refusal branches (`:1553`–`:1601`) | `leg.absent.refused` with the branch's `evidence` (`no_submission_stamp`, `age_under_grace`, `position_read_failed`, `position_unreported`, `position_nonzero`) |
| `_absent_leg` clear (`:1614`) | `leg.absent.cleared` with `evidence=none` |
| `_cancel_stuck_fak` transmit (`:1448`) | `leg.cancel.requested` |
| `_cancel_stuck_fak` outcome (`:1460`, `:1470`, `:1494`) | `leg.cancel.settled` |
| `_repair` pass entry (`:2047`) | `pair.repair.pass` with `rung`, `rung_count`, `ceiling` |
| `_repair` flat (`:2136`) | `pair.repair.completed` or `pair.repair.unwound` |
| `_repair` unproven exhaustion (`:2085`) | `pair.repair.exhausted` |
| `_repair` terminal rung (`:2139`) | `pair.repair.exhausted` |
| `_repair` enters watch set (`:2087`, `:2185`) | `pair.watching` |
| `_watch` leaves watch set flat (`:2258`) | `pair.flat` |

`_read_order` polls up to `risk.pending_resolve_attempts` internally; one
`resolve.read` is emitted per call, carrying the answer the caller uses, not one
per internal retry. The `_execute` fail-closed wrapper (`:1056`) emits nothing:
it is a crash path, not a pair transition, and the stream simply ends after its
last real event.

### D7 — Events are flat, small and deterministically orderable

No event carries a `list[Struct]`: legs already have their own rows. Every event
carries `seq: int`, a monotonic per-process emission counter, so a dataset can be
re-ordered across flush partitions by `(seq)` without relying on parquet row
order (the sink buffers per `(model, venue, bucket, asset)` and writes asynchronously).

### D8 — New datasets only; existing dataset rows unchanged

Two new folders: `leg_lifecycle_event` and `pair_lifecycle_event`, both registered
in `PARQUET_MODELS` (`script/arb_exec/__main__.py:180-190`). Every existing
dataset's schema and row content, its log lines, its telegram message and its CLI
behaviour are unchanged. Registering the two models does change the sink's startup
model-list log and, once rows exist, the sink-wide flush budget can move part
boundaries; "unchanged" is about schemas and rows, not file layout. The sink
already derives a schema from `msgspec.inspect` (`src/sinks/parquet/schema.py`)
and partitions on `venue` / `asset_id` (`service.py:174-200`), so
`LegLifecycleEvent` lands under `venue=/bucket=/asset_id=`. `PairLifecycleEvent`
has neither `venue` nor `asset_id`, so every pair in a bucket shares one
`pair_lifecycle_event/bucket=.../asset_id=` partition; the empty segment and the
single-buffer consequence are accepted here and noted for a partition-scheme
change later. The sink's stamp list gains `ts_ms`
(`src/sinks/parquet/service.py:57-64`) ahead of `detected_ts_ms`, so both events
bucket at emission time; no existing model carries `ts_ms`, so the addition is
inert for today's datasets.

### D9 — A config switch, default on

`[execution] lifecycle_events = true`. When false the emitter is constructed with
`None` and no event is built. This exists because the new datasets add rows to
the sink-wide `--flush-rows` budget and can increase flush frequency; an operator
who needs the old row volume can turn the audit off without a code change.

## Event models

### `LegLifecycleEvent`

| Field | Type | Note |
|---|---|---|
| `attempt_id` | `str` | episode correlation, D4 |
| `pair_id` | `int` | |
| `venue` | `Venue` | the only venue-typed field |
| `asset_id` | `str` | venue-native, opaque |
| `direction` | `Direction` | `buy` / `sell`; exit legs are sells |
| `phase` | `LegPhase` | D2 |
| `ts_ms` | `int` | local epoch ms at emission |
| `seq` | `int` | monotonic emission order, D7 |
| `status` | `ExecutionLegStatus \| None` | resulting leg status, when one exists |
| `oid_text` | `str \| None` | normalized venue order id |
| `client_order_id` | `str \| None` | cloid, when the venue uses one |
| `requested_size` | `Decimal \| None` | |
| `price` | `Decimal \| None` | request price |
| `filled_size` | `Decimal \| None` | venue's own fill size |
| `avg_price` | `Decimal \| None` | venue's own average |
| `rung` | `int \| None` | repair rung that submitted the leg |
| `age_ms` | `int \| None` | submission age at a resolve/absence event |
| `evidence` | `LegEvidence` | D3, default `none` |
| `venue_phase` | `str \| None` | raw venue status text |
| `detail` | `str \| None` | free prose; never branched on |
| `error` | `str \| None` | venue rejection / transport text |

### `PairLifecycleEvent`

| Field | Type | Note |
|---|---|---|
| `attempt_id` | `str` | |
| `pair_id` | `int` | |
| `phase` | `PairPhase` | D2 |
| `ts_ms` | `int` | |
| `seq` | `int` | |
| `detected_ts_ms` | `int` | the triggering signal's stamp |
| `report_status` | `ExecutionReportStatus \| None` | when the phase follows an attempt |
| `exposure_before` | `Decimal \| None` | |
| `exposure_after` | `Decimal \| None` | |
| `rung` | `int \| None` | |
| `rung_count` | `int \| None` | from `len(risk.repair_costs)` |
| `ceiling` | `Decimal \| None` | this rung's repair cost |
| `evidence` | `LegEvidence` | reuse the neutral code set |
| `detail` | `str \| None` | refusal reasons / skip reason |
| `error` | `str \| None` | terminal error text |

### Invariants (review criteria)

1. No `LegPhase` / `PairPhase` / `LegEvidence` literal contains a venue name.
2. `venue` is the only field whose type is venue-dependent; every other field is
   shared across venues.
3. No event field is venue market metadata (`tick_size`, `neg_risk`,
   `signature_type`, `min_order_size`). Those are config, not order facts.
4. A venue without `OrderResolvable` produces `leg.resolve.unavailable` once and
   then no `leg.resolve.read`.
5. `grep -n 'phase="' src/strategies/arb_exec` never shows a venue name.

## Key constants and config

| Item | Value |
|---|---|
| Module | `src/strategies/arb_exec/lifecycle.py` |
| Folders | `leg_lifecycle_event`, `pair_lifecycle_event` under the data root |
| `LegPhase` | `submitted`, `resolve.read`, `resolve.unavailable`, `absent.observed`, `absent.refused`, `absent.cleared`, `cancel.requested`, `cancel.settled`, `exit.submitted` |
| `PairPhase` | `detected`, `skipped`, `planned`, `placed`, `latched`, `halted`, `repair.pass`, `repair.completed`, `repair.unwound`, `repair.exhausted`, `watching`, `flat` |
| `LegEvidence` | `none`, `age_under_grace`, `no_submission_stamp`, `position_read_failed`, `position_unreported`, `position_nonzero`, `record_absent`, `cancel_accepted`, `cancel_refused`, `venue_rejected`, `transport_unknown` |
| Switch | `[execution] lifecycle_events = true` (new optional key, default on) |
| Attempt id | `f"{pair_id}-{n}"` with one process-wide monotonic `n`, reused for a live episode |
| Ordering | `seq` monotonic per process; query orders by `seq` |
| Decimal scale | existing `Decimal(18,6)` sink contract; no new precision |
| Existing datasets | unchanged schemas and rows; part boundaries may shift with the shared flush budget |

## Service topology

| Service | Change | Authority |
|---|---|---|
| `ArbExecutionService` | owns one `LifecycleLog`; calls `begin` / `emit_leg` / `emit_pair` at the D6 sites | none — events are write-only |
| `PolymarketExecutionClient` | set `OrderResult.venue_phase` to its raw status text on place and resolve | — |
| `HyperliquidExecutionClient` | set `OrderResult.venue_phase` to its raw status text on place and resolve | — |
| `ParquetSink` / Telegram | `PARQUET_MODELS` gains two models; `_STAMP_FIELDS` gains `ts_ms`; no telegram handler | — |

## Files expected to change

| File | Change |
|---|---|
| `spec/023-execution-lifecycle-events.md` | this file |
| `src/strategies/arb_exec/lifecycle.py` | new: the two structs, three Literals, `LifecycleLog` (`begin`/`emit_leg`/`emit_pair`, `seq`, failure isolation, disabled mode) |
| `src/strategies/arb_exec/service.py` | construct the emitter; the D6 emission calls; docstring updates |
| `src/execution/models.py` | `OrderResult.venue_phase: str | None = None` (raw venue status text) |
| `src/venues/polymarket/execution.py` | populate `venue_phase` on place and resolve |
| `src/venues/hyperliquid/execution.py` | populate `venue_phase` on place and resolve |
| `src/sinks/parquet/service.py` | add `ts_ms` to `_STAMP_FIELDS` ahead of `detected_ts_ms` |
| `script/arb_exec/config.py` | `ExecutionConfig.lifecycle_events` + `ResolvedExecution.lifecycle_events` + resolution to `bool` |
| `script/arb_config/render.py` | emit the new key in generated configs |
| `script/arb_exec/__main__.py` | register both models in `PARQUET_MODELS`; log the switch at `--validate` and at arm |
| `script/arb_exec/*.toml` | optional — files load without the key via the default |
| everything else | unchanged |

## Zero code

This spec contains no implementation. Field tables, phase literals and emission
sites only. No file outside the list above is modified by task 1.

## TODO

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 0 | Review and approve this spec: the venue-agnostic vocabulary, `attempt_id`, audit-only authority, the two new datasets and the `lifecycle_events` switch | Human confirms the event model is venue-agnostic (`venue` is the only venue-typed field and `venue_phase` is opaque text), that emission changes no decision or output, and that restoring state from events is explicitly out of scope | `9d7af8f`, `81c1486` |
| 1 | **Vocabulary, models and sink wiring.** Add `lifecycle.py` with both structs, `LegPhase`/`PairPhase`/`LegEvidence`, `LifecycleLog` (disabled by default-in-code only via `None`), the `execution.lifecycle_events` key, both models in `PARQUET_MODELS`, and `ts_ms` in `_STAMP_FIELDS`. No emission calls yet. | `uv run python -c "...polars_schema(LegLifecycleEvent)... polars_schema(PairLifecycleEvent)..."` prints both schemas with `Decimal(18,6)` money columns; `--validate` passes and logs the switch; `leg_lifecycle_event` / `pair_lifecycle_event` do not appear in a `--dry-run` output, proving zero rows without emission; repo checklist clean | `9f5851a` |
| 2 | **Pair event emission at the attempt path.** `begin` on dispatch (reusing a live episode id) and `detected` / `skipped` / `planned` / `placed` / `latched` / `halted` at the D6 sites, including the `_dispatch` in-flight skip. Observation and armed. | `--test-alert` on a configured pair writes exactly one ordered `detected` → `planned` pair sequence with the synthetic pair's `pair_id`, `attempt_id == "<pair_id>-1"`, increasing `seq`; `execution_report` rows, telegram text and logs are unchanged | `c028e0c` |
| 3 | **Pair event emission on the repair path.** `repair.pass` per rung with `rung` / `rung_count` / `ceiling`, `repair.completed` / `repair.unwound` / `repair.exhausted` (both the terminal-rung and unproven-exhaustion branches), `watching`, `flat`. | On an armed run where one leg cannot fill (a price outside the book), the `pair_lifecycle_event` dataset shows one `latched`, then `repair.pass` rows with `rung` = 1, 2, 3 and the configured ceilings, then one `repair.exhausted` with `error` beginning `repair attempts exhausted (3/3)`; a pair that completes shows `repair.completed` instead; a pair that exhausts with an unproven hold shows `repair.exhausted` before `watching`; the row order by `seq` matches the log lines | `40c7f2f` |
| 4 | **Leg submission and venue-answer events.** `OrderResult.venue_phase` in both clients; `leg.submitted` / `leg.exit.submitted` from `_place`, carrying `status`, `oid_text`, `client_order_id`, fills and `venue_phase`. | For one live attempt, the `leg_lifecycle_event` rows match `execution_report.legs` one-to-one on venue, asset, oid and fill numbers; a Polymarket `delayed` answer produces `leg.submitted` with `status=pending` and `venue_phase=delayed`; an `ExecutionRejection` produces `evidence=venue_rejected`; an ambiguous transport failure produces `evidence=transport_unknown`. `leg.submitted` carries the submission-time answer, so a leg the later `_resolve_report` upgrades (pending → filled) appears resolved in `execution_report` and pending in the event: that difference is expected, not a mismatch | `655e296` |
| 5 | **Resolution, absence and cancel events.** `resolve.read` per `_read_order` call, `resolve.unavailable` once per leg, `absent.observed` / `absent.refused` (with each refusal's `evidence`, including `position_unreported`) / `absent.cleared`, `cancel.requested` / `cancel.settled`. | Recreating the 2026-11-14 shape, the absent leg produces `absent.observed` with `evidence=record_absent`, then one `absent.refused` per pass whose `evidence` names the refusal (`age_under_grace` until the grace elapses, then `position_read_failed`/`position_unreported`/`position_nonzero` as applicable), then `absent.cleared`; a leg under a venue without `OrderResolvable` produces exactly one `resolve.unavailable` and no `resolve.read`; a stuck FAK produces `cancel.requested` then `cancel.settled` with the cancel result in `detail`; no existing report or telegram message changes | `cd7e708` |
| 6 | **Final verification and deferred-work note.** Run the checklist; confirm the two new datasets are readable by the analytics scan; record row-volume observations. | `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; `--validate`, `--dry-run` and `--test-alert` behave as before; `leg_lifecycle_event` and `pair_lifecycle_event` are queryable with `pl.read_parquet` and every row has a non-null `attempt_id`, `phase` and `seq`; the operator has read the deferred list | — |

Each row is a separate permission gate. The human reviews and commits each task
before the next begins; commit hashes are back-filled only after the human
commits. Tasks 1–2 are additive and inert; task 5 is the one that answers the
original "absence is lost" complaint.

## Future segments (not this spec)

These are the parts of a real venue-agnostic execution layer that this spec does
**not** change. The event vocabulary above is designed so each can land later
without touching it.

1. **Open the venue unions.** `Venue = Literal["polymarket", "hyperliquid"]`
   (`src/common/models.py:8`) and `ExecutionVenue` (`src/execution/models.py:13`)
   are closed. A registry (venue name → execution adapter + grid + capabilities)
   replaces them; events keep `venue` as data and are unaffected.
2. **Remove venue branches from the service.** `_instrument_key`
   (`service.py:351`), `_pair_size_step` (`:2364`), unwind min-notional and
   `reduce_only` (`:2709`, `:2727`), and the enumerated venue tuples
   (`__main__.py:702`, `:754`; `service.py:799-800`) hard-code two venues. Each
   belongs behind the adapter/capability seam.
3. **Generic venue config.** `PolymarketConfig` / `HyperliquidConfig`,
   `polymarket_assets` / `hyperliquid_coins` and `FixedMetadata(asset_id,
   tick_size, neg_risk)` are venue-shaped. A generic `[[venues]]` block with
   per-venue market metadata replaces them.
4. **`OrderResult.absent` → `OrderEvidence`.** Generalize the venue-layer bool
   into the same neutral evidence code set the events use, so `absent` is typed
   at the source, not only in the audit stream.
5. **Restore state from the log.** Make `_latched_trigger`, `_repair_attempts`,
   `_watching`, `_exit_fence` and `_cancelled` projections over the event stream
   so a restart can recover a live episode. This is the change that turns
   *audit* into *event sourcing*; it needs durable ordering/idempotency and a
   startup recovery rule, neither of which is in scope here.
6. **Derive the reports.** Fold `ExecutionReport` / `ExposureReport` from the
   lifecycle events so there is one source of truth. Deferred until 5 exists.
7. **Telegram handlers** for the lifecycle stream (opt-in), and a
   `pair_lifecycle_event` partition scheme that does not use an empty
   `asset_id=` segment.
8. **Row-volume tuning.** `resolve.read` is one row per poll per leg per pass;
   under a latched pair at a 2 s repair interval this is the dominant new volume.
   Sampling or a separate flush budget is the follow-up if the sink-wide
   `--flush-rows` budget starts causing extra part files.

## Risks

- **Sink volume.** Two new datasets share the sink-wide `--flush-rows` budget
  (`DEFAULT_FLUSH_ROWS = 100_000`, spec 022) and can increase flush frequency and
  part-file count. Mitigation: `execution.lifecycle_events = false`, and task 6
  records observed row volume before the feature is relied on.
- **Emission cost on the attempt path.** Building and publishing two small
  structs per transition must stay off the critical path; a failure is logged and
  swallowed, never retried and never awaited.
- **`venue_phase` is write-only.** `OrderResult.venue_phase` is a new field on a
  shared result struct; no decision may branch on it, or a venue's status text
  becomes load-bearing again. It exists to fill a forensic column, nothing else.
- **`resolve.read` amplification.** A `pending` leg polls up to
  `risk.pending_resolve_attempts` (3) per pass over every latched pair. The
  audit stream makes that previously invisible cost explicit; it is not a new
  cost, only a newly recorded one.
- **Correlation drift.** `pair_id -> attempt_id` is emitter state; a pair that
  goes flat must drop it (`pair.flat`, `repair.completed`, `repair.unwound`) or the
  next incident inherits the old id. Task 3's criterion covers the drop.
- **Two vocabularies.** `ExecutionLegStatus` (resulting status) and `LegPhase`
  (transition) are deliberately separate; a reviewer must not collapse them, or
  `submitted`/`resolve.read` would have to masquerade as statuses.
- **Not a recovery mechanism.** Nothing in this spec may be read as making a
  restart safe. The in-memory ledger is still lost on restart; the event log is
  an audit trail over a run, not a durable journal.

## Amendment log

- 2026-11-24 — First draft, requested as "venue-agnostic events now, audit only,
  note the rest for later". Two structs, three neutral vocabularies, explicit
  `attempt_id`, emission at existing transitions only, two new datasets behind an
  `execution.lifecycle_events` switch, and the eight deferred segments recorded.
- 2026-11-24 — Review amendments before task 1: `venue_phase` is now sourced from
  a new `OrderResult.venue_phase` populated by both clients (it was otherwise
  unobtainable and would always be null), the sink's `_STAMP_FIELDS` gains
  `ts_ms` (the events otherwise bucket in 1970), leg submission events move to
  the shared `_place` choke point so completion and unwind sells are covered,
  `LegEvidence` gains `position_unreported` for the `held is None` refusal
  branch, and the unproven-exhaustion branch emits `repair.exhausted`. `begin`
  now reuses a live episode id, `attempt_id` uses one process-wide counter,
  `resolve.read` is one row per `_read_order` call, pair events carry no
  `venue_phase`, and "byte-identical existing output" became "existing dataset
  schemas and rows unchanged".
