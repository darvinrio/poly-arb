"""Loguru setup shared by entry points: file sink at DEBUG, console sink at INFO."""

import sys
from pathlib import Path
from typing import Final

from loguru import logger

LOGS_DIR: Final[Path] = Path("logs")

_ROTATION: Final[str] = "10 MB"
_RETENTION: Final[str] = "30 days"


def setup_logging(entry: str) -> None:
    """Configure loguru with a per-run log file and an INFO console sink.

    Removes the default handler, then adds a stderr sink at INFO and a file sink
    at DEBUG under ``logs/<entry>/``, rotating at 10 MB and pruning after 30 days.

    Args:
        entry: Entry point name used as the logs subfolder (e.g. ``"hyperliquid"``).
    """
    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(
        LOGS_DIR / entry / "{time:YYYY-MM-DD_HH-mm-ss}.log",
        level="DEBUG",
        rotation=_ROTATION,
        retention=_RETENTION,
    )
