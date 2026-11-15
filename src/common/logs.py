"""Loguru setup shared by entry points: an enqueued file sink at DEBUG and a stderr sink at INFO.

Every process gets one run id at import, either from ``POLYARB_RUN_ID`` or
generated as ``YYYYmmdd-HHMMSS-<pid>``. The file format carries that run id,
the process id and the level so lines from concurrent runs can be separated
after the fact without relying on the file name alone. The file sink is
enqueued so disk I/O never blocks the event loop, and traceback diagnosis is
disabled so a logged exception cannot dump local variables (which may include
credentials) into the audit file.
"""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from loguru import logger

LOGS_DIR: Final[Path] = Path("logs")

_RUN_ID_ENV: Final[str] = "POLYARB_RUN_ID"
_ROTATION: Final[str] = "10 MB"
_RETENTION: Final[str] = "30 days"
_FILE_FORMAT: Final[str] = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | run_id={extra[run_id]} | "
    "pid={process} | {name}:{function}:{line} | {message}"
)


def _new_run_id() -> str:
    """Return the configured run id or generate one for this process.

    Returns:
        ``POLYARB_RUN_ID`` when set and non-empty, otherwise a UTC timestamp in
        ``YYYYmmdd-HHMMSS`` form suffixed with the process id.
    """
    configured = os.environ.get(_RUN_ID_ENV, "").strip()
    if configured:
        return configured
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{os.getpid()}"


_RUN_ID: Final[str] = _new_run_id()


def run_id() -> str:
    """Return the process-wide run id assigned at import."""
    return _RUN_ID


def setup_logging(entry: str) -> None:
    """Configure loguru with a per-run log file and an INFO console sink.

    Removes the default handler, binds the process run id to every record, then
    adds a stderr sink at INFO and a file sink at DEBUG under ``logs/<entry>/``,
    rotating at 10 MB and pruning after 30 days. The file sink is enqueued and
    disables backtrace/diagnose so logging never blocks the event loop and an
    exception record cannot leak local variables into the audit file.

    Args:
        entry: Entry point name used as the logs subfolder (e.g. ``"hyperliquid"``).
    """
    logger.remove()
    logger.configure(extra={"run_id": _RUN_ID})
    logger.add(sys.stderr, level="INFO")
    logger.add(
        LOGS_DIR / entry / "{time:YYYY-MM-DD_HH-mm-ss}.log",
        level="DEBUG",
        rotation=_ROTATION,
        retention=_RETENTION,
        enqueue=True,
        diagnose=False,
        backtrace=False,
        format=_FILE_FORMAT,
    )
