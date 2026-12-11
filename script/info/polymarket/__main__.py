"""Print Polymarket market metadata as pasteable ``[[polymarket.markets]]`` blocks."""

import sys
from typing import Final

import httpx
from loguru import logger

from src.common.logs import setup_logging
from src.venues.polymarket.auth import CLOB_BASE_URL
from src.venues.polymarket.execution import (
    BOOK_PATH,
    ExecutionError,
    parse_market_metadata,
    validate_asset_id,
)

USAGE: Final[str] = "usage: uv run python -m script.info.polymarket <asset_id> [<asset_id> ...]"

TIMEOUT_S: Final[float] = 10.0
"""Bounded per-request timeout, so one hung asset cannot stall the run."""

MARKETS_HEADER: Final[str] = "# polymarket market metadata, for the [polymarket.markets] blocks"
"""First stdout line, so a redirected block still says what it is."""


def fetch(asset_id: str, client: httpx.Client) -> str:
    """Read one asset's metadata and render it as a TOML block."""
    token_id = validate_asset_id(asset_id)
    response = client.get(BOOK_PATH, params={"token_id": token_id}, timeout=TIMEOUT_S)
    if response.status_code != 200:
        raise ExecutionError(f"CLOB returned HTTP {response.status_code} for {BOOK_PATH}")
    try:
        body: object = response.json()
    except ValueError as exc:
        raise ExecutionError(f"CLOB returned a non-JSON response for {BOOK_PATH}") from exc
    metadata = parse_market_metadata(body)
    logger.info("{}: tick_size={} neg_risk={}", token_id, metadata.tick_size, metadata.neg_risk)
    return (
        "[[polymarket.markets]]\n"
        f'asset = "{token_id}"\n'
        f'tick_size = "{metadata.tick_size}"\n'
        f"neg_risk = {str(metadata.neg_risk).lower()}\n"
    )


def main(argv: list[str]) -> None:
    """Print one metadata block per asset id, or exit 1 on any failure."""
    setup_logging("info_polymarket")
    asset_ids = argv[1:]
    if not asset_ids:
        logger.error(USAGE)
        raise SystemExit(2) from None
    sys.stdout.write(f"{MARKETS_HEADER}\n\n")
    failed = 0
    with httpx.Client(base_url=CLOB_BASE_URL) as client:
        for asset_id in asset_ids:
            try:
                sys.stdout.write(fetch(asset_id, client))
            except (ExecutionError, httpx.HTTPError) as exc:
                logger.error("{}: {}", asset_id, exc)
                failed += 1
    if failed:
        raise SystemExit(1) from None


if __name__ == "__main__":
    main(sys.argv)
