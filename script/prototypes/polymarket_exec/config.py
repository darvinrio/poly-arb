"""Polymarket execution credentials: load ``.env`` then build the signing account."""

import os

from dotenv import load_dotenv
from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_utils.address import to_checksum_address

from src.venues.polymarket.auth import ApiKeyCreds
from src.venues.polymarket.execution import PmExecutionConfig, PolymarketExecutionClient

PRIVATE_KEY_ENV: str = "POLYMARKET_PK"
"""Env var holding the Deposit Wallet owner EOA private key."""

WALLET_ENV: str = "POLYMARKET_WALLET"
"""Env var holding the Deposit Wallet address (maker and signer)."""

API_KEY_ENV: str = "POLYMARKET_API_KEY"
"""Env var holding a pre-derived L2 API key, to skip L1 derivation."""

API_SECRET_ENV: str = "POLYMARKET_API_SECRET"
"""Env var holding the L2 API secret paired with ``POLYMARKET_API_KEY``."""

API_PASSPHRASE_ENV: str = "POLYMARKET_API_PASSPHRASE"
"""Env var holding the L2 API passphrase paired with ``POLYMARKET_API_KEY``."""


def load_account() -> LocalAccount:
    """Load ``.env`` and build the signing EOA from ``POLYMARKET_PK``."""
    load_dotenv()
    private_key = os.environ.get(PRIVATE_KEY_ENV, "")
    if not private_key:
        raise RuntimeError(
            f"execution is unconfigured: set {PRIVATE_KEY_ENV} in .env or the environment"
        )
    return Account.from_key(private_key)


def load_wallet() -> str:
    """Load ``.env`` and return the checksummed Deposit Wallet address."""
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


def load_credentials() -> ApiKeyCreds | None:
    """Load ``.env`` and return pre-derived L2 credentials when fully configured."""
    load_dotenv()
    key = os.environ.get(API_KEY_ENV, "")
    secret = os.environ.get(API_SECRET_ENV, "")
    passphrase = os.environ.get(API_PASSPHRASE_ENV, "")
    if not (key or secret or passphrase):
        return None
    if not (key and secret and passphrase):
        raise RuntimeError(
            f"partial L2 credentials: set all of {API_KEY_ENV}, {API_SECRET_ENV}, "
            f"{API_PASSPHRASE_ENV} or none"
        )
    return ApiKeyCreds(key=key, secret=secret, passphrase=passphrase)


def load_client(timeout_s: float | None = None) -> PolymarketExecutionClient:
    """Build a mainnet Polymarket execution client from the environment."""
    if timeout_s is not None and timeout_s <= 0:
        raise RuntimeError(f"timeout must be > 0 seconds: {timeout_s}")
    account = load_account()
    wallet = load_wallet()
    credentials = load_credentials()
    if timeout_s is None:
        return PolymarketExecutionClient(account, wallet, credentials)
    return PolymarketExecutionClient(
        account, wallet, credentials, PmExecutionConfig(timeout_s=timeout_s)
    )
