# AGENTS.md

## Replying to Human

I lose my concentration quickly. So instead of paragraphs, give me bullet points and make them very concise. Avoid Verbosity.

## Tooling

- **uv** — project and environment management. Run all code and tools via `uv run`.
- **ruff** — linting and formatting (config in `pyproject.toml`).
- **ty** — strict type checking (config in `pyproject.toml`).
- **polars** — no pandas, only use `LazyFrame`. Use `collect()` only when output is needed.
- **msgspec** — no `pydantic` or `dataclasses`
- **loguru** — no `print` or `logging`; use `loguru` for structured logging.

### Environment facts

This host is not a standard dev container; these gaps recur every session.

- **No `rg`.** The `grep`/`glob` tools fail with `ripgrep execution failed`. Do not retry them: use `git grep -n <pattern>` for tracked files and `grep -rn <pattern> <dir>` otherwise.
- **BusyBox tools.** `grep` rejects `--include`/`--exclude-dir`; `find` rejects `-printf`/`-newermt`; `ps` rejects `-p`/`-o`. Use `git grep`, `find -mmin -N`, and `/proc/<pid>/status` (`VmRSS`) instead.
- **Missing binaries.** No system `python3`, `jq`, `gh`, `sshpass`, or GNU `timeout`. Use `uv run python -c`, `curl` against the GitHub API, `uv run --with paramiko`, and background + `kill` respectively.
- **Signals.** SIGINT sent to `uv run` never reaches the Python child, and a plain `cmd &` is reaped when the tool call ends. Use `( cmd & )` and signal the `.venv/bin/python` pid or its process group; send exactly one SIGINT or `run_all`'s flush is cancelled.
- **Script mode.** `uv run python /tmp/x.py` does not put the repo on `sys.path`; run `uv run python -m <module>` or prefix `PYTHONPATH=.`.
- **Cold starts.** The first `uv run` after an idle gap can exceed the 120s tool timeout while it syncs; re-run once before treating it as a hang.

### Code gotchas

- **polars** — static dtype classes are not instances: write `pl.String()` in schemas, never `pl.String`. Pass `empty_as_null=True` to `Series.explode()`. Renaming a hive key needs one scan per key name joined with `pl.concat(..., how="diagonal_relaxed")`; a single schema cannot bridge old and new key names.
- **msgspec** — tag fields (`tag_field=`) never exist as instance attributes, only in encode/decode. `forbid_unknown_fields` is a `Struct` definition option, not a decode kwarg. Required fields cannot follow optional ones; use `kw_only=True` on the subclass.
- **httpx** — `AsyncClient` has `aclose()`, not `close()`.
- **Protocols** — a capability protocol must be `@runtime_checkable` before any `isinstance` probe.
- **loguru** — the console sink writes to stderr, so capture `2>&1` when asserting CLI output; pass `format="{message}"` to callable sinks.
- **dotenv** — never call `load_dotenv()` from a heredoc/stdin script; `find_dotenv` inspects the caller frame and raises `AssertionError`.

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
    - Before starting task N+1, back-fill task N's commit hash and mark partially-done rows; a landed task must never still show `—`
    - Every verifiable command must run offline: no secrets, network, Telegram, or live venue. If the live path is the only check, name the offline equivalent
    - Quote shell-hostile arguments (`'#12090'`, not `#12090`) and keep one command per line
  - A `Base branch:` header naming where the first task starts; when the spec builds on unmerged work, branch from the dependency tip, not `main`, and ask if no base is named
  - A touched-files table verified against the working tree: every path either exists or is explicitly new, and the table names every file a criterion exercises, CLI parsers included
  - Zero Code
  - Any key constants or config values (colors, endpoints)
- Do not progress past a task without explicit permission from the human (this includes spec generation and saving too)
- Only the Human can commit code
- Work on the current branch. Do not create a branch, commit, or push unless the human asks; sub-agent prompts inherit this rule.

### Strict typing

- Code must pass `uv run ty check` with zero errors.
- Every function and method has fully annotated parameters and a return type.
- Prefer `typing`-stdlib annotations over string annotations; use `pd`-style
  (PEP 604) unions — e.g. `str | None`, not `Optional[str]`.
- Do not use bare `Any` unless strictly necessary; prefer precise types.
- Do not suppress type errors with `# type: ignore` (or `# ty: ignore`).
  If a suppression is unavoidable, add a brief justification comment.

### Strict docstrings

- One line only: what it does. No `Args:`/`Returns:` — types live in annotations.
- No history, no why. Rationale goes in `spec/` or `adr/`, never in code.
- Ruff `D` rules enforce presence; keep them passing.

### Frames Schema
 
- Every polars `LazyFrame` and `DataFrame` declares a clear schema; define all schemas in `schema.py`
- Use idiomatic polars style - use built in polars expressions and avoid row loops
- Never use pandas style - no indexes and no intermediate collect or item

### Code quality

- Follow ruff lint and format rules; the project is formatted with `ruff format`.
- Use `f`-string
- After completing any task, run the full checklist below.

### Tests

- Do not add new test files. Saving tokens is paramount.
- When a change invalidates an existing test or fixture, update it in the same change.
- The full suite is currently red on known-stale economics fixtures (`tests/test_arb_exec.py`: `pair 3 target must be exactly 1`). Do not treat unrelated red as a regression.
- Verify with the test modules for your touched files (`uv run python -m unittest tests.test_<module>`) and record the command and result in the spec. The full `uv run python -m unittest discover -s tests` run becomes a gate once the fixtures are repaired.

#### Verification checklist

Run before finishing any change:

1. `uv run ruff format .`
2. `uv run ruff check . --fix`
3. `uv run ruff check .`
4. `uv run ty check`
5. `git diff --check`

All five must pass. With more than one agent in the working tree, scope steps 1-3 to your touched files during the task; run the repo-wide checklist once at the end, after the other agents have stopped.

### Retrospective:
- Upon completion confirmation from the user, review and offer feedback on user input, better framing that would have made the task easier.
- When you hit a small friction while working-a tool call that missed and had to be retried, a confusing or undocumented setup step, a flaky command, a stale cache, a misleading error, a non-obvious gotcha-log it to `PAPERCUTS.md`. One or two sentences: what you were doing what got in the way (a guess at the cause/fix is a bonus). Do this proactively, in the moment, even though none of these are blocking-logged together they show where the repo needs sanding down. This is distinct from LOG.md (what you accomplished) and from Linear issues (real bugs / tracked work).
- Land the `PAPERCUTS.md` entry in the same commit as the task that caused it, or in a `docs: papercuts` commit immediately after. Never carry an uncommitted entry into the next task.
