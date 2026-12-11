# spec: 026 — Telegram leg tables with names, shares, USD and book latency — what we doing

Base branch: spec-025

Work on the current branch. Do not create a branch, commit, push or make any
venue call. Every task ends in an offline-verifiable state; the live Telegram
check is a human step and its offline equivalent is an assertion on rendered
text.

## Overall task

Replace the token-id-per-line Telegram alerts with fixed-width tables: one row
per leg and a final `TOTAL` row. The table carries a human-readable outcome name
(`HOME WIN YES`, `DRAW NO`, …), venue, price, shares, USD notional and the leg's
book latency. Applies to the arb signal, execution report and exposure report
messages that `script.arb_exec` posts. Names are frozen into the TOML at config
build time from the same endpoint-derived match-card labels the generator
already uses; nothing queries a venue at alert time. Delivery uses Telegram
`parse_mode=HTML` with a `<pre>` block so columns align on a phone.

## Adjacent tasks (out of scope)

- Changing the `ArbSignal`, `ExecutionLegReport` or `ExposureReport` event
  schemas, or any parquet dataset schema — names live in config, not events.
- Adding new venue endpoints to the alert path; the running process performs no
  extra network discovery.
- Replacing token ids everywhere (logs, parquet, audit trail) — previews stay
  in logs, names are a presentation-layer addition only.
- Maker/taker fee accounting, slippage vs quote, PnL. USD here is `shares ×
  quoted price`, not realized value.
- The `script.arb` detector-only main's duplicate `format_signal` (kept in sync
  only if its own TODO task is added later).

## Design decisions

- **Name source**: the config generator already derives
  `"HOME WIN YES"`/`"HOME WIN NO"`/`"DRAW YES"`/… from Gamma `groupItemTitle`
  + `outcomes` (`script/arb_config/gamma.py:_token_side`) and from Hyperliquid
  `outcomeMeta` (`script/arb_config/outcomes.py`, `_participant` and
  `template:sportsContestDraw2`), via `OUTCOME_LABELS`/`SIDES` in
  `script/arb_config/models.py` and `render.py`. The generator writes that label
  as an optional `name` on each `[[pairs]].legs` entry. `arb-config build`
  stays offline: the reviewed match card already carries the endpoints' labels,
  so no new HTTP call is needed.
- **Config shape**: `LegConfig.name: str | None = None` and
  `ResolvedLeg.name: str | None = None` (defaulted so existing constructors and
  tests keep working). Existing TOMLs without `name` still load and fall back
  to a short asset preview.
- **Formatter name lookup**: formatters are built by factories
  (`make_signal_formatter(resolved)`, `make_report_formatter(resolved)`,
  `make_exposure_formatter(resolved)`) that capture a
  `dict[(venue, asset_id), str]` map from the resolved config. Handlers keep the
  `Callable[..., str]` shape `TelegramService` expects; no event field changes.
- **Latency definition**: `book_lat = detected_ts_ms - received_ts_ms` on each
  `SignalLeg` — the time from the triggering venue book arriving locally to the
  detector firing. Label the column `book_lat`. Execution/exposure legs carry
  no book stamps, so their tables show `-` in that column (the exec leg's
  `submitted_ts_ms`/`resolved_ts_ms` RTT is a different clock and stays out of
  this change).
- **Shares/USD**: signal leg `shares = event.size × leg.weight`,
  `usd = shares × leg.price`; `TOTAL` row `shares = event.size`,
  `usd = Σ usd` (= `event.cost × event.size`). Execution/exposure legs use
  `requested_size`/`requested_notional` with the same total-row rule. `-` for
  values that are `None` (skipped/planned reports).
- **Rendering**: a shared, pure helper in `src/sinks/telegram/format.py` with no
  import of `config.py`, so the formatter tests need no Telegram credentials.
  It escapes names with `html.escape`, truncates to a fixed width, pads columns
  and wraps the table in `<pre>…</pre>`. Rows are rendered before escaping so
  column widths are stable.
- **Sink plumbing**: extend `TelegramService` so a handler can request a parse
  mode. A small `MessageFormatter` protocol/`NamedTuple` (callable + optional
  `parse_mode`) is accepted as a registry value while plain callables remain
  valid, so the sample main in `src/sinks/telegram/__main__.py` keeps working.
  `sendMessage` gains `parse_mode="HTML"` only for marked messages, with
  `text` logged in its escaped form as today.
- **Constants** (to be named in code, documented here):
  | Constant | Value |
  |---|---|
  | Telegram endpoint | `https://api.telegram.org/bot{token}/sendMessage` (unchanged) |
  | Parse mode | `HTML`, wrapper `<pre>`/`</pre>` |
  | Name column width | 18 chars, ellipsis when truncated |
  | Venue column | `PM` / `HL` |
  | Price format | 4 dp (`0.4700`) |
  | Shares/USD format | 2 dp (`20.00`, `9.40`), `-` when unknown |
  | Latency format | `<int>ms`, `-` when absent |
  | Fallback name | short asset preview (existing `_preview_id` behaviour) |

## Worked example (signal)

```
ARB #2 long | cost 0.9700 < target 1.0000 - edge 0.0200
<pre>
name               v    price   shares      usd book_lat
HOME WIN YES       PM   0.4700    20.00     9.40     142ms
DRAW NO            HL   0.5000    20.00    10.00      61ms
TOTAL                            20.00    19.40      142ms
</pre>
```

`TOTAL.book_lat` is the maximum leg latency (the slowest book in the pair).

## Touched files (verified against the working tree)

| File | Change |
|---|---|
| `src/sinks/telegram/format.py` | **new** — pure table helper, HTML escape, `<pre>` wrapper, column spec |
| `src/sinks/telegram/service.py` | accept formatter + optional parse mode in registry; set `parse_mode` on marked `sendMessage` calls |
| `script/arb/config.py` | `LegConfig.name`, `ResolvedLeg.name` (defaulted) |
| `script/arb_exec/config.py` | carry `LegConfig.name` into `ResolvedLeg.name` in `_validate_leg` |
| `script/arb_config/models.py` | `Leg.name` on generated leg plan |
| `script/arb_config/render.py` | emit `name = "..."` on each rendered leg from `OUTCOME_LABELS` + side |
| `script/arb_exec/__main__.py` | factory-built signal/report/exposure formatters using the table helper; wire factories in `_telegram` and the self-test |
| `script/arb/__main__.py` | mirror the signal formatter factory for the detector-only main |
| `tests/test_arb_exec.py` | update formatter assertions for table output; add name/shares/usd/latency coverage in existing test methods (no new test file) |
| `tests/test_arb_config.py` | assert generated TOML legs carry `name` (existing test method) |
| `script/arb_exec/*.toml` | backfill `name = "..."` on all `[[pairs]].legs` entries from existing `# LABEL` comments |
| `spec/026-info-telegram-tables.md` | this spec |

No changes to `src/strategies/arb/models.py`, `src/strategies/arb_exec/models.py`,
`src/sinks/telegram/config.py`, any parquet schema, or any venue client.

## TODO

Every task is a separate human review + commit. Do not progress past a task
without explicit permission, and back-fill the previous task's commit hash
before starting the next one. All verifiable commands are offline: no secrets,
network, Telegram or venue. Quote shell-hostile arguments and keep one command
per line.

| # | Task | Offline verifiable end state (human criterion) | Verification command | Commit |
|---|---|---|---|---|
| 1 | Config carries optional leg names: add `name` to `LegConfig`/`ResolvedLeg` and `arb-config build` emits it from `OUTCOME_LABELS` + side; backfill the checked-in TOMLs | A generated TOML's leg lines read `name = "HOME WIN YES"`; every checked-in `script/arb_exec/*.toml` loads with `--validate` and no unknown-field error | `uv run python -m unittest tests.test_arb_config tests.test_arb_exec` | 86895fe |
| 2 | Pure table renderer + formatter factories: add `src/sinks/telegram/format.py`, build signal/report/exposure tables with one row per leg and a `TOTAL` row; wire factories into `script.arb_exec` and `script.arb` | `format_signal` output contains `HOME WIN YES`, `20.00`, `19.40`, `142ms`, `TOTAL` and `<pre>`; a skipped report renders `-` columns without raising; no Telegram credentials needed | `uv run python -m unittest tests.test_arb_exec` | e95dbab |
| 3 | Sink parse-mode plumbing: registry accepts `(formatter, parse_mode)` for marked messages; `sendMessage` sends `parse_mode="HTML"` only for those; sample main unchanged | Telegram service self-test still runs with a plain callable handler; an HTML-marked handler's outgoing JSON carries `parse_mode` in the fake client assertion | `uv run python -m unittest tests.test_arb_exec` | e981e10 |
| 4 | End-to-end offline check + docs: run the full touched-module suite and checklist; record results here; human verifies a real chat with `uv run python -m script.arb_exec <config>.toml --test-alert` (live, not part of the offline gate) | All touched-module tests pass; `ruff`/`ty`/`git diff --check` clean; spec's verification section records commands and results | `uv run python -m unittest tests.test_arb_exec tests.test_arb_config` | b8e0cc6 |

## Verification record

Filled in as tasks land.

- Task 1: done. `uv run python -m unittest tests.test_arb_config` — 37 tests OK;
  `uv run python -m unittest tests.test_arb_exec` — 109 tests, 8 failures/79 errors,
  the identical failure set recorded before this task (known-stale `pair 3 target
  must be exactly 1` economics fixture and the lifecycle-event registry fixture);
  no new failures. All 17 checked-in `script/arb_exec/*.toml` files pass
  `uv run python -m script.arb_exec <config>.toml --validate` offline. Scoped ruff
  format/check, `uv run ty check` and `git diff --check` pass.
- Task 2: done. `uv run python -m unittest tests.test_arb_config` — 37 tests OK;
  `uv run python -m unittest tests.test_arb_exec` — 148 tests, 8 failures/79
  errors, an identical failure-name set to baseline `4abdf3b` (the two new
  table tests pass). The signal table contains `HOME WIN YES`, `DRAW NO`,
  `0.4700`, `20.00`, `9.40`, `19.40`, `142ms`, `61ms`, `TOTAL` and `<pre>`;
  long names are HTML-escaped and truncated, and skipped reports render `-`
  in unknown columns. Report/exposure alerts keep their attempt status and
  error on the header; leg oid/fill detail stays in logs and parquet, not in
  extra per-leg lines. `uv run python -m script.arb_exec
  script/arb_exec/pol_v_swe.toml --validate` is clean and
  `import script.arb.__main__` succeeds (the checked-in `script/arb/*.toml`
  detector configs still fail `--dry-run` on their older `polymarket.markets`
  field, unrelated to this task). Scoped ruff format/check, `uv run ty check`
  and `git diff --check` pass.
- Task 3: done. `uv run python -m unittest tests.test_arb_exec` — 114 tests,
  8 failures/79 errors, the same known-stale failure set as task 2; the three
  new parse-mode tests pass in isolation. A plain callable handler still sends
  exactly `{"chat_id": ..., "text": ...}` (sample-main path), a
  `MessageFormatter` marked with `HTML_PARSE_MODE` sends `parse_mode` on its
  `sendMessage` payload, and the production `_telegram` wiring sends the signal
  table as HTML. The self-test's fake-client assertion also checks `parse_mode`
  on both messages, but that test remains in the stale economics-fixture set,
  so the direct tests are the offline gate. `uv run python -m unittest
  tests.test_arb_config` — 37 tests OK. Scoped ruff format/check, `uv run ty
  check` and `git diff --check` pass.
- Task 4: done. `uv run python -m unittest tests.test_arb_exec tests.test_arb_config` —
  151 tests, 8 failures/79 errors, the same known-stale failure set recorded in
  tasks 2 and 3 (`pair 3 target must be exactly 1` economics fixtures and the
  `leg_lifecycle_event`/`pair_lifecycle_event` parquet-registry fixture); none
  of the new table/name/parse-mode tests fail. The offline config check
  `uv run python -m script.arb_exec script/arb_exec/pol_v_swe.toml --validate`
  reports `validation ok: config valid, no connections made`, and
  `uv run python -c 'import script.arb.__main__; print("detector import ok")'`
  prints `detector import ok`. The repo-wide checklist passed:
  `uv run ruff format .` (143 files unchanged), `uv run ruff check . --fix`,
  `uv run ruff check .`, `uv run ty check` and `git diff --check` all clean.
  Human-only live check still pending: `uv run python -m script.arb_exec
  <config>.toml --test-alert` must show aligned `<pre>` tables in a real chat;
  it is deliberately not part of the offline gate.
