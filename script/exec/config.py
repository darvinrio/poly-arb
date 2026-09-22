"""Execution credentials: load ``.env`` then build a configured execution client.

The private key is only read when a command actually needs to sign (live
placement, ``--selfcheck``); import never touches the environment, so offline
``place --dry-run`` works unconfigured. The key is never logged — callers log
the derived address instead.
"""

import os

from dotenv import load_dotenv
from eth_account import Account
from eth_account.signers.local import LocalAccount

from src.venues.hyperliquid.execution import HyperliquidExecutionClient

PRIVATE_KEY_ENV: str = "DOSAI_PK"
"""Env var holding the mainnet master EOA private key."""


def load_account() -> LocalAccount:
    """Load ``.env`` and build the signing account from ``DOSAI_PK``.

    Returns:
        The local signing account.

    Raises:
        RuntimeError: If ``DOSAI_PK`` is missing or empty after ``.env`` load.
    """
    load_dotenv()
    private_key = os.environ.get(PRIVATE_KEY_ENV, "")
    if not private_key:
        raise RuntimeError(
            f"execution is unconfigured: set {PRIVATE_KEY_ENV} in .env or the environment"
        )
    return Account.from_key(private_key)


def load_client() -> HyperliquidExecutionClient:
    """Build a mainnet execution client from ``DOSAI_PK``.

    Returns:
        A client configured for the fixed mainnet exchange endpoint.

    Raises:
        RuntimeError: If ``DOSAI_PK`` is missing or empty after ``.env`` load.
    """
    return HyperliquidExecutionClient(load_account())
