"""Polymarket profile Data API position reads for one wallet's open book."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Final

import httpx
import msgspec
from loguru import logger
from msgspec import Struct

from src.execution.client import ExecutionError
from src.venues.polymarket.auth import DEFAULT_TIMEOUT_S

DATA_API_BASE_URL: Final = "https://data-api.polymarket.com"
"""Mainnet profile Data API base URL; public and unauthenticated."""

POSITIONS_PATH: Final = "/v2/positions"
"""Wallet-anchored, keyset-paginated positions endpoint."""

POSITIONS_PAGE_LIMIT: Final = 1000
"""Largest page the endpoint serves; the cursor carries it across the walk."""

POSITIONS_MAX_PAGES: Final = 20
"""Upper bound on the cursor walk; a longer answer is refused, not truncated."""

OPEN_STATUS: Final = "OPEN"
"""The open-book status; a superset that still includes redeemable winners."""

ZERO_DUST_FLOOR: Final = "0"
"""``filter_amount`` value that disables the endpoint's 0.1-share dust floor."""

INCLUDE_ARCHIVED: Final = "true"
"""``include_archived`` value that keeps holdings on archived markets visible."""


class Position(Struct):
    """One held outcome token, as the positions endpoint reports it."""

    token_id: str
    current_size: Decimal


class Pagination(Struct):
    """The keyset page envelope: follow ``next_cursor`` until it is null."""

    has_more: bool
    next_cursor: str | None


class PositionsPage(Struct):
    """One page of a wallet's positions."""

    data: list[Position]
    pagination: Pagination


def parse_positions_page(body: object) -> PositionsPage:
    """Parse one decoded positions page, failing closed on any shape mismatch."""
    if isinstance(body, dict) and body.get("data") is None:
        if "pagination" not in body:
            raise ExecutionError(f"unexpected positions response shape: {body!r}")
        body = {**body, "data": []}
    try:
        page = msgspec.convert(body, type=PositionsPage)
    except msgspec.ValidationError as exc:
        raise ExecutionError(f"unexpected positions response shape: {body!r}") from exc
    for position in page.data:
        if position.current_size < 0:
            raise ExecutionError(
                f"negative position size for token {position.token_id}: {position.current_size}"
            )
    return page


async def fetch_positions(
    http: httpx.AsyncClient,
    user: str,
    *,
    base_url: str = DATA_API_BASE_URL,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Decimal]:
    """Read every open position for one wallet, walking the cursor to the end."""
    url = base_url + POSITIONS_PATH
    params: dict[str, str] = {
        "user": user,
        "status": OPEN_STATUS,
        "limit": str(POSITIONS_PAGE_LIMIT),
        "filter_amount": ZERO_DUST_FLOOR,
        "include_archived": INCLUDE_ARCHIVED,
    }
    held: dict[str, Decimal] = {}
    seen_cursors: set[str] = set()
    pages = 0
    while True:
        if pages >= POSITIONS_MAX_PAGES:
            raise ExecutionError(
                f"positions walk exceeded {POSITIONS_MAX_PAGES} pages; refusing a truncated read"
            )
        pages += 1
        page = parse_positions_page(await _request_page(http, url, params, timeout_s))
        for position in page.data:
            previous = held.get(position.token_id)
            if previous is None or position.current_size > previous:
                held[position.token_id] = position.current_size
        cursor = page.pagination.next_cursor
        if cursor is None:
            if page.pagination.has_more:
                raise ExecutionError("positions pagination has_more without a next_cursor")
            return held
        if not page.pagination.has_more:
            raise ExecutionError("positions pagination next_cursor without has_more")
        if cursor in seen_cursors:
            raise ExecutionError("positions pagination repeated a cursor")
        seen_cursors.add(cursor)
        params = {"user": user, "cursor": cursor}


async def _request_page(
    http: httpx.AsyncClient, url: str, params: Mapping[str, str], timeout_s: float
) -> object:
    try:
        response = await http.get(url, params=dict(params), timeout=timeout_s)
    except httpx.HTTPError as exc:
        logger.warning("Data API positions request failed: {}", exc)
        raise ExecutionError(f"Data API transport failure: {exc}") from exc
    if response.status_code != 200:
        raise ExecutionError(
            f"Data API returned HTTP {response.status_code} for {POSITIONS_PATH}: "
            f"{_error_message(response)}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise ExecutionError(f"Data API returned a non-JSON response for {POSITIONS_PATH}") from exc


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return text if text else "no error body"
    if isinstance(body, dict) and "error" in body:
        return str(body["error"])
    return str(body)
