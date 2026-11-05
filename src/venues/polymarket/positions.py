"""Polymarket profile Data API position reads for one wallet's open book.

The public profile Data API serves a wallet's holdings through one
keyset-paginated ``GET /v2/positions``. Unlike the CLOB's signed per-token
``/balance-allowance`` read, one unauthenticated call answers every open
conditional token, each row carrying its ``token_id`` and ``current_size`` in
shares. This module owns that read: the base URL, the response envelope, the
cursor walk and its fail-closed parsing. No request is ever retried.

The endpoint applies its own defaults: a 0.1-share ``TOKENS`` dust floor and
exclusion of archived markets. A smaller or archived holding is simply absent
from the answer, so callers that promise every requested asset must fill those
with zero. The answer is a server-side index, not the authoritative on-chain
balance, so a very fresh fill may not appear yet.
"""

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

OPEN_STATUS: Final = "OPEN"
"""The open-book status; a superset that still includes redeemable winners."""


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
    """Parse one decoded positions page, failing closed on any shape mismatch.

    Only the two fields this read needs are required from each row;
    ``token_id`` and ``current_size`` must decode to a string and a ``Decimal``.
    A negative size is rejected rather than treated as flat, because an
    inventory answer this module cannot interpret must never read as "no
    holding".

    Args:
        body: Decoded ``GET /v2/positions`` response body.

    Returns:
        The page's rows and its pagination envelope.

    Raises:
        ExecutionError: If the body is not the expected ``{data, pagination}``
            shape or any row carries a negative size.
    """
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
    """Read every open position for one wallet, walking the cursor to the end.

    The first page is anchored on ``user`` with ``status=OPEN`` and the largest
    page size; each following page sends the same ``user`` anchor with the
    previous page's ``next_cursor``. The walk stops only on a null cursor, so a
    truncated answer is impossible: a page claiming more data without a cursor,
    a cursor without more data, or a repeated cursor is rejected. A token that
    appears on more than one page keeps the larger size, which is the
    conservative reading for an inventory check.

    Args:
        http: The shared HTTP transport.
        user: Proxy/Deposit Wallet address whose open book is read.
        base_url: Data API base URL.
        timeout_s: Per-call timeout in seconds.

    Returns:
        Held shares per ``token_id``, omitting tokens the endpoint did not list.

    Raises:
        ExecutionError: On transport failure, a non-200 response, a non-JSON
            body, a malformed envelope or contradictory pagination.
    """
    url = base_url + POSITIONS_PATH
    params: dict[str, str] = {
        "user": user,
        "status": OPEN_STATUS,
        "limit": str(POSITIONS_PAGE_LIMIT),
    }
    held: dict[str, Decimal] = {}
    seen_cursors: set[str] = set()
    while True:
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
