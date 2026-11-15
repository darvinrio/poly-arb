"""Print the latest execution run snapshot written by ``ArbExecutionService``.

The execution service writes ``data/runtime/status.json`` atomically after every
attempt and repair pass. This command reads that file only: it opens no venue
connection, sends no order and is safe to run while an armed process is trading.

Usage:
    uv run python -m script.info.status
"""

import sys
from pathlib import Path
from typing import Final

import msgspec
from msgspec import Struct

STATUS_PATH: Final[Path] = Path("data/runtime/status.json")
"""Snapshot file written by the execution service, relative to the repo root."""


class PairStatus(Struct):
    """One pair's exposure state in the snapshot."""

    pair_id: int
    exposure: str
    unproven: bool
    exit_fence: str | None
    watching: bool
    repair_attempt: int | None


class BookStatus(Struct):
    """One cached book's identity and age."""

    venue: str
    asset_id: str
    age_ms: int


class StatusSnapshot(Struct):
    """The whole advisory run-state document."""

    ts_ms: int
    breaker_tripped: bool
    breaker_total: str | None
    aggregate_exposure: str
    inflight_pairs: list[int]
    pairs: list[PairStatus]
    books: list[BookStatus]


def _load(path: Path) -> StatusSnapshot:
    """Read and decode one status snapshot.

    Args:
        path: Snapshot path to read.

    Returns:
        The decoded snapshot.

    Raises:
        OSError: If the file cannot be read.
        msgspec.DecodeError: If the file is not a valid snapshot.
    """
    return msgspec.json.decode(path.read_bytes(), type=StatusSnapshot)


def main() -> int:
    """Print the latest run snapshot in a compact operator view.

    Returns:
        0 when the file was read and printed, 1 when no snapshot exists or the
        file is malformed.
    """
    try:
        snapshot = _load(STATUS_PATH)
    except FileNotFoundError:
        sys.stderr.write(
            f"no status snapshot at {STATUS_PATH}: start an armed or observation run first\n"
        )
        return 1
    except (OSError, msgspec.DecodeError) as exc:
        sys.stderr.write(f"cannot read status snapshot {STATUS_PATH}: {exc}\n")
        return 1
    breaker = "tripped" if snapshot.breaker_tripped else "armed"
    lines = [
        f"status ts={snapshot.ts_ms} breaker={breaker}",
        f"aggregate_exposure={snapshot.aggregate_exposure} USDC"
        f" breaker_total={snapshot.breaker_total or '-'}",
        f"inflight_pairs={snapshot.inflight_pairs}",
    ]
    for pair in snapshot.pairs:
        fence = pair.exit_fence or "-"
        lines.append(
            f"pair {pair.pair_id}: exposure={pair.exposure} unproven={pair.unproven}"
            f" fence={fence} watching={pair.watching} rung={pair.repair_attempt or '-'}"
        )
    for book in snapshot.books:
        lines.append(f"book {book.venue} {book.asset_id[:16]}: age_ms={book.age_ms}")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
