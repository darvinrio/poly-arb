"""Polymarket execution credentials: load ``.env`` then build the signing account.

The EOA private key and Deposit Wallet address are only read when a command
actually needs to sign (``--selfcheck``, live placement); import never touches
the environment, so import-time failures are not a concern. The key is never
logged — callers log the derived EOA and Deposit Wallet addresses instead.
"""

import os

from dotenv import load_dotenv
from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_utils.address import to_checksum_address

PRIVATE_KEY_ENV: str = "POLYMARKET_PK"
"""Env var holding the Deposit Wallet owner EOA private key."""

WALLET_ENV: str = "POLYMARKET_WALLET"
"""Env var holding the Deposit Wallet address (maker and signer)."""


def load_account() -> LocalAccount:
    """Load ``.env`` and build the signing EOA from ``POLYMARKET_PK``.

    Returns:
        The local signing account.

    Raises:
        RuntimeError: If ``POLYMARKET_PK`` is missing or empty after ``.env`` load.
    """
    load_dotenv()
    private_key = os.environ.get(PRIVATE_KEY_ENV, "")
    if not private_key:
        raise RuntimeError(
            f"execution is unconfigured: set {PRIVATE_KEY_ENV} in .env or the environment"
        )
    return Account.from_key(private_key)


def load_wallet() -> str:
    """Load ``.env`` and return the checksummed Deposit Wallet address.

    Returns:
        The Deposit Wallet address in EIP-55 checksum form.

    Raises:
        RuntimeError: If ``POLYMARKET_WALLET`` is missing, empty or not an EVM
            address.
    """
    load_dotenv()
    wallet = os.environ.get(WALLET_ENV, "")
    if not wallet:
        raise RuntimeError(
            f"execution is unconfigured: set {WALLET_ENV} in .env or the environment"
        )
    try:
        return to_checksum_address(wallet)
    except ValueError as exc:
        raise RuntimeError(f"{WALLET_ENV} is not an EVM address: {wallet!r}") from exc
