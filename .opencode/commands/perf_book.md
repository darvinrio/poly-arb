---
description: Optimize build and hot code to max performance per The Rust Performance Book, spec-driven, measured
agent: build
---

Optimize `$1` (optional scope; default: repo root) per https://nnethercote.github.io/perf-book.

**1. Read + baseline (no changes yet)**
- Fetch `print.html`; checklist: Benchmarking, Build Configuration, Linting, Profiling, Inlining, Hashing, Heap Allocations, Type Sizes, Iterators, Bounds Checks, I/O, Logging, Machine Code, Parallelism, Compile Times.
- Record: bench harness results (`scripts/perf.sh` / `perf_bench` if present, else create one first), binary bytes, build wall time, `cargo test` (+ feature variants), `cargo clippy -W clippy::perf` count.

**2. Audit → spec**
- Grep/read hot paths; map each finding → book chapter → file.
- Write `spec/NNN-<slug>.md` per `AGENTS.md` (overall / adjacent / TODOs with reviewer criteria / pseudo-code only / constants). No code change in this step.

**3. Execute (same rules as `@exec_spec_push`)**
- New branch `spec/NNN-<slug>` off `main`; confirm branch before coding.
- Per task: spawn fresh subagent (model `meta/muse-ember-1.1:free`), sole instruction `perform task <task_number> in spec/NNN-<slug>.md`.
- Review subagent diff + rerun its reviewer commands yourself; commit; record hash in spec next to task.
- Bench regression >10% on any section, or anything outside spec → stop, keep/revert decision by measurement, wait for human if needed.

**4. Finish**
- `docs/PERF.md`: baseline-vs-final table (bench ns/op, binary bytes, build wall), decisions (allocator, hasher, LTO), honest skips/deviations.
- Verify: `cargo test`, feature-variant tests, `--release` tests/builds, clippy gates, app smoke run.
- Push branch; PR against `main` (summary + measured deltas quoted); output PR URL.

Only the orchestrator commits. Never edit `AGENTS.md`.
