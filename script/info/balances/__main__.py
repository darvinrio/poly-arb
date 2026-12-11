"""Print the USDC trading balance of each configured execution venue."""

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
    """A live client that is an async context manager and a balance source."""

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
    """Read one venue's USDC balance and print it to stdout."""
    client = load_client()
    if not isinstance(client, BalanceClient):
        raise ExecutionError(f"{name} client does not expose a USDC balance")
    async with client as live:
        balance = await live.available_balance()
    logger.info("{}: {} USDC", name, balance)
    sys.stdout.write(f"{name}: {balance} USDC\n")
    return balance


async def _print_all(names: list[str]) -> bool:
    """Print every requested venue's balance, reporting failures per venue."""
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
    """Print each requested venue's USDC balance, or exit non-zero on failure."""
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
