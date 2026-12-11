# ADR 001 — One-line docstrings

## Context

10,450 docstring lines for 31k lines of code. Most lines restate annotated
types (`Args:`/`Returns:`) or record history/rationale that rots.

## Decision

- Every docstring is one line: the summary sentence only.
- `Args:`/`Returns:`/`Raises:` sections deleted. Types live in annotations;
  names live in signatures.
- History and why-history deleted. A live contract (lock held, call order)
  may remain as one extra short sentence.
- Rationale belongs in `spec/`/`adr/`, not in code. Code says what.
- Ruff `D` rules stay on; one-line docstrings satisfy them naturally.

## Consequences

- Docstrings stop being a second, drifting copy of the signature.
- Reviewers read prose in specs/ADRs; code stays scannable.
- Cost: occasional "why" must be looked up in git/spec history instead.
