# spec: 027 — Concise docstrings — what we doing

Base branch: spec-025

Overrides per `.opencode/commands/supreme_orchestrator.md`: branch/commit/PR
by agent, one task, no merge to main.

## Overall task

Trim every Python docstring to one line. Drop Google `Args:`/`Returns:`/
`Raises:` sections (annotations already carry types), drop history and
rationale paragraphs. Target style matches AGENTS.md "Replying to Human":
bullets, no verbosity.

Baseline: 67 `.py` files, 10,450 docstring lines, 129 comment lines.
Comments are already terse; only narrative blocks get trimmed.

## Rule

- Module/class/function docstring = first sentence of the existing summary,
  one line, imperative mood preserved.
- Contract clauses that are not history (lock preconditions, ordering,
  "must be called with..." invariants) may survive as a second short
  sentence. History, motivation, and restated types do not.
- No behaviour change. No new docstring content invented.

## Adjacent tasks (out of scope)

- Trimming `spec/`, `adr/`, markdown docs.
- Renaming or restructuring code.
- Ruff `D` rule changes beyond what the one-line style needs.

## TODO

| # | Task | Criterion | Commit |
|---|------|-----------|--------|
| 1 | Mechanical first-sentence pass over all `.py` | `git diff` touches only docstring lines; 0 multi-line docstrings remain | 539cc4e |
| 2 | Audit dropped paragraphs for live contracts | keyword sweep (`must`, `never`, lock, order…) reviewed; any survivor is ≤1 extra sentence | 539cc4e |
| 3 | Update AGENTS.md "Strict docstrings" + ADR 001 | rules state one-line style | 539cc4e |
| 4 | Verify | `ruff format`, `ruff check`, `ty check`, `git diff --check` pass; touched test modules pass | 539cc4e |

## Touched files

Every `.py` file with a multi-line docstring (new: this spec, `adr/001-*.md`).
AGENTS.md: only the "Strict docstrings" section.

## Verification (offline)

- AST compare HEAD vs worktree, docstrings stripped: identical for all 66 files.
- Docstring lines: 10,450 → 1,304. Diff: −10,003/+859.
- `uv run ruff format .`, `ruff check .`, `ty check`, `git diff --check`: pass.
- `tests.test_arb_config tests.test_polymarket_execution tests.test_hyperliquid_execution`:
  115 run, 2 errors (`ParseSpotPositionsTests`, pre-existing on spec-025).
- `tests.test_arb_exec`: 114 run, 8 failures + 79 errors, all pre-existing on
  spec-025 (AST proof above); known-stale fixture per AGENTS.md.
- Task 2 audit (subagent): 15 dropped contracts found, 14 restored as one
  short sentence (`Service.shutdown` already stated its contract in line 1).
