"""Loguru setup shared by entry points: an enqueued file sink at DEBUG and a stderr sink at INFO."""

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
    """Return the configured run id or generate one for this process."""
    configured = os.environ.get(_RUN_ID_ENV, "").strip()
    if configured:
        return configured
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{os.getpid()}"


_RUN_ID: Final[str] = _new_run_id()


def run_id() -> str:
    """Return the process-wide run id assigned at import."""
    return _RUN_ID


def setup_logging(entry: str) -> None:
    """Configure loguru with a per-run log file and an INFO console sink."""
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
