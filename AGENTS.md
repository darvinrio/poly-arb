# AGENTS.md

## Tooling

- **uv** — project and environment management. Run all code and tools via `uv run`.
- **ruff** — linting and formatting (config in `pyproject.toml`).
- **ty** — strict type checking (config in `pyproject.toml`).
- **polars** — no pandas, only use `LazyFrame`. Use `collect()` only when output is needed.
- **msgspec** — no `pydantic` or `dataclasses`
- **loguru** — no `print` or `logging`; use `loguru` for structured logging.

## Requirements

### Transaction guardrail

- A transaction is any signed, state-changing venue call: placing or cancelling an order, transfer, withdrawal, approval, or relayer submission. Read-only calls, `--dry-run` and local signing are not transactions.
- Never place a transaction as a side effect of verifying docs, specs or snippets. Run only the command you intend, one command at a time, and prefer `--dry-run` where it exists.
- State the intent first: venue, asset/coin, direction, size, price and cloid, in the message before the call.
- After submitting, report tx hash (or "unconfirmed"), oid/cloid and fill status.
- The last line of any message that made a transaction must be exactly `tx made`, on its own line, with nothing after it.
- If an execution attempt may have reached the venue but the result is unknown (timeout, transport failure), say so explicitly and end with `tx status unknown` instead of `tx made`.

### Long Horizon Task

- Decide whether the task can be one off or a long horizon task, unless explicitly stated otherwise
- Store the plan within a detailed spec that goes into `spec/`
- Name spec as `xxx-what-we-doing.md` eg: `001-polymarket-clob-stream.md`
- Execute the spec plan section by section, why asking the human to review and commit
- The spec must have:
  - The overall task
  - The adjacent tasks
  - TODO list - commit reference post human commits (todo auto updates commit hash when asked to continue with next task)
    - Every task ends in a human verifiable state: a page, a route. no blind dependancy for later
    - Function before theme - wire data, route, behaviour first, add theme next - plain page better than broken page
    - Each new integration is a new step - debug one new dependency at a time - especially when too many new parts are involved
    - Each todo has a human reviewer criterion
  - Zero Code
  - Any key constants or config values (colors, endpoints)
- Do not progress past a task without explicit permission from the human (this includes spec generation and saving too)
- Only the Human can commit code

### Strict typing

- Code must pass `uv run ty check` with zero errors.
- Every function and method has fully annotated parameters and a return type.
- Prefer `typing`-stdlib annotations over string annotations; use `pd`-style
  (PEP 604) unions — e.g. `str | None`, not `Optional[str]`.
- Do not use bare `Any` unless strictly necessary; prefer precise types.
- Do not suppress type errors with `# type: ignore` (or `# ty: ignore`).
  If a suppression is unavoidable, add a brief justification comment.

### Strict docstrings

- Every public module, class, and function/method requires a docstring
  (enforced by ruff's `D` rules).
- Docstrings follow the Google convention as configured in `pyproject.toml`.
- Keep docstrings accurate when changing behavior; update them in the same edit.

### Frames Schema
 
- Every polars `LazyFrame` and `DataFrame` declares a clear schema; define all schemas in `schema.py`
- Use idiomatic polars style - use built in polars expressions and avoid row loops
- Never use pandas style - no indexes and no intermediate collect or item

### Code quality

- Follow ruff lint and format rules; the project is formatted with `ruff format`.
- Use `f`-string
- After completing any task, run the full checklist below.

### No tests

- Do not implement any testing. Saving tokens is paramount

#### Verification checklist

Run before finishing any change:

1. `uv run ruff format .`
2. `uv run ruff check . --fix`
3. `uv run ruff check .`
4. `uv run ty check`

All four must pass.

### Retrospective:
- Upon completion confirmation from the user, review and offer feedback on user input, better framing that would have made the task easier.
- When you hit a small friction while working-a tool call that missed and had to be retried, a confusing or undocumented setup step, a flaky command, a stale cache, a misleading error, a non-obvious gotcha-log it to `PAPERCUTS.md`. One or two sentences: what you were doing what got in the way (a guess at the cause/fix is a bonus). Do this proactively, in the moment, even though none of these are blocking-logged together they show where the repo needs sanding down. This is distinct from LOG.md (what you accomplished) and from Linear issues (real bugs / tracked work).
