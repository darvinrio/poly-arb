"""Print the USDC trading balance of each configured execution venue.

Builds each venue's execution client from the same ``.env`` credentials
``script.arb_exec`` uses and calls its :meth:`available_balance`, the balance
duty :class:`~src.execution.client.ExecutionClient` puts on every client, once
per venue: an unsigned info read on Hyperliquid and a signed L2 read on
Polymarket. The
balances go to stdout so they can be piped or redirected; progress and failures
go to the loguru console sink on stderr. A venue whose credentials are unset is
skipped with a warning naming its env var, so one unconfigured venue never hides
the other's balance; any venue that was queried but failed exits 1.

Usage:
    uv run python -m script.info.balances [hyperliquid] [polymarket]
"""

import asyncio
import sys
from collections.abc import Callable
from decimal import Decimal
from typing import Final, Protocol, runtime_checkable

from loguru import logger

from script.prototypes.hyperliquid_exec.config import load_client as load_hl_client
from script.prototypes.polymarket_exec.config import load_client as load_pm_client
from src.common.logs import setup_logging
from src.execution.client import ExecutionError

USAGE: Final[str] = "usage: uv run python -m script.info.balances [hyperliquid] [polymarket]"

VENUES: Final[frozenset[str]] = frozenset({"hyperliquid", "polymarket"})
"""Venue names the script accepts on the command line."""


@runtime_checkable
class BalanceClient(Protocol):
    """A live client that is an async context manager and a balance source.

    The structural shape both venue execution clients already have: an async
    context manager that answers :meth:`available_balance`. Probing it keeps
    the script honest about what it calls before calling it.
    """

    async def __aenter__(self) -> "BalanceClient":
        """Enter the async context, creating the transport on first use."""
        ...

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the transport on context exit."""
        ...

    async def available_balance(self) -> Decimal:
        """Return the account-level USDC balance unencumbered for trading."""
        ...


async def _print_balance(
    name: str,
    load_client: Callable[[], BalanceClient],
) -> Decimal:
    """Read one venue's USDC balance and print it to stdout.

    Args:
        name: Venue name, printed as the line's label.
        load_client: The venue's credential loader, which builds a live client
            from the environment.

    Returns:
        The account-level USDC balance the venue reports.

    Raises:
        RuntimeError: If the venue's env vars are unset or unusable.
        ExecutionError: If the balance request fails.
    """
    client = load_client()
    if not isinstance(client, BalanceClient):
        raise ExecutionError(f"{name} client does not expose a USDC balance")
    async with client as live:
        balance = await live.available_balance()
    logger.info("{}: {} USDC", name, balance)
    sys.stdout.write(f"{name}: {balance} USDC\n")
    return balance


async def _print_all(names: list[str]) -> bool:
    """Print every requested venue's balance, reporting failures per venue.

    Args:
        names: Venue names to query, in command-line order.

    Returns:
        True when every requested venue printed a balance, else False.
    """
    loaders: dict[str, Callable[[], BalanceClient]] = {
        "hyperliquid": load_hl_client,
        "polymarket": load_pm_client,
    }
    results = await asyncio.gather(
        *(_print_balance(name, loaders[name]) for name in names),
        return_exceptions=True,
    )
    ok = True
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            ok = False
            logger.error("{}: {}", name, result)
    return ok


def main(argv: list[str]) -> None:
    """Print each requested venue's USDC balance, or exit non-zero on failure.

    Args:
        argv: Command-line arguments; zero entries query both venues, any
            others are venue names, every one of which must be recognized.
    """
    setup_logging("info_balances")
    names = argv[1:]
    unknown = [name for name in names if name not in VENUES]
    if unknown:
        logger.error("{}: unknown venue(s) {}", USAGE, ", ".join(unknown))
        raise SystemExit(2) from None
    ok = asyncio.run(_print_all(names or sorted(VENUES)))
    if not ok:
        raise SystemExit(1) from None


if __name__ == "__main__":
    main(sys.argv)
