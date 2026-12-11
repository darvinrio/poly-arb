"""Polymarket CLOB authentication: L1 credential derivation and L2 request signing."""

import json
import ssl
import time
from collections.abc import Mapping
from typing import Any, Final

import httpx
from eth_account.signers.local import LocalAccount
from loguru import logger
from msgspec import Struct

from src.execution.client import ExecutionError, ExecutionRejection
from src.venues.polymarket.signing import (
    CHAIN_ID,
    ApiKeyAuthSignature,
    build_hmac_signature,
    sign_api_key_auth,
)

CLOB_BASE_URL: Final = "https://clob.polymarket.com"
"""Mainnet CLOB base URL; the only environment in v1."""

CREATE_API_KEY_PATH: Final = "/auth/api-key"
"""L1 endpoint that creates a fresh L2 credential triple."""

DERIVE_API_KEY_PATH: Final = "/auth/derive-api-key"
"""L1 endpoint that derives the existing L2 credential triple."""

BALANCE_ALLOWANCE_PATH: Final = "/balance-allowance"
"""Authenticated endpoint returning an asset's balance and per-spender allowances."""

DEFAULT_TIMEOUT_S: Final = 10.0
"""Default HTTP timeout for one CLOB call, in seconds."""

_AUTH_STATUSES: Final = frozenset({401, 403})
"""HTTP statuses that mean the L2 credentials were rejected."""

_MUTATING_METHODS: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})
"""Methods whose 4xx answer is a definitive refusal of a state-changing request."""

_RATE_LIMITED_STATUS: Final = 429
"""HTTP 429; the request may still have been accepted, so it is ambiguous."""

_PRE_TRANSMISSION_ERRORS: Final = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.InvalidURL,
    ssl.SSLError,
)
"""Failures that happen while establishing the request, before any bytes are sent.

A connection refusal, a DNS or TLS handshake failure and a pool acquisition
timeout all prove the CLOB never saw the request, so they are a rejection rather
than an ambiguous outcome. Errors raised after the request is written — read and
write timeouts, write/read errors and remote protocol failures — are not in this
tuple; those may follow a partially transmitted request.
"""


class ApiKeyCreds(Struct):
    """An L2 API credential triple derived from the owner EOA."""

    key: str
    secret: str
    passphrase: str

    def __repr__(self) -> str:
        """Return a redacted representation that never exposes the secret."""
        return "ApiKeyCreds(key=<redacted>, secret=<redacted>, passphrase=<redacted>)"


class BalanceAllowance(Struct):
    """Balance and per-spender allowances for one asset, in base units."""

    balance: int
    allowances: dict[str, int]


class ClobNotFoundError(ExecutionError):
    """The CLOB answered HTTP 404 with its documented ``Order not found`` body."""


class PolymarketAuth:
    """Binds an owner EOA and its derived credentials to per-request headers."""

    def __init__(self, account: LocalAccount, credentials: ApiKeyCreds) -> None:
        """Store the signing account and its L2 credentials."""
        self._account = account
        self._credentials = credentials

    @property
    def address(self) -> str:
        """Return the EOA address sent as ``POLY_ADDRESS``."""
        return self._account.address

    @property
    def credentials(self) -> ApiKeyCreds:
        """Return the bound L2 credentials."""
        return self._credentials

    def headers(
        self, method: str, path: str, body: str | None = None, *, timestamp: int | None = None
    ) -> dict[str, str]:
        """Build the L2 authentication headers for one request."""
        return build_l2_auth_headers(
            self._credentials,
            address=self._account.address,
            method=method,
            path=path,
            body=body,
            timestamp=timestamp,
        )


def build_l1_auth_headers(signature: ApiKeyAuthSignature) -> dict[str, str]:
    """Build the L1 ``ClobAuth`` headers used to create or derive credentials."""
    return {
        "POLY_ADDRESS": signature.address,
        "POLY_NONCE": str(signature.nonce),
        "POLY_SIGNATURE": signature.signature,
        "POLY_TIMESTAMP": str(signature.timestamp),
    }


def build_l2_auth_headers(
    credentials: ApiKeyCreds,
    *,
    address: str,
    method: str,
    path: str,
    body: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build the L2 HMAC headers for one authenticated request."""
    signed_at = int(time.time()) if timestamp is None else timestamp
    signature = build_hmac_signature(
        secret=credentials.secret,
        timestamp=signed_at,
        method=method,
        path=path,
        body=body,
    )
    return {
        "POLY_ADDRESS": address,
        "POLY_API_KEY": credentials.key,
        "POLY_PASSPHRASE": credentials.passphrase,
        "POLY_SIGNATURE": signature,
        "POLY_TIMESTAMP": str(signed_at),
    }


def parse_api_key_creds(response: object) -> ApiKeyCreds:
    """Parse an L1 credential response into an :class:`ApiKeyCreds`."""
    if not isinstance(response, dict):
        raise ExecutionError(f"unexpected credential response shape: {response!r}")
    key = response.get("apiKey")
    secret = response.get("secret")
    passphrase = response.get("passphrase")
    if not (isinstance(key, str) and isinstance(secret, str) and isinstance(passphrase, str)):
        raise ExecutionError("credential response missing key/secret/passphrase")
    return ApiKeyCreds(key=key, secret=secret, passphrase=passphrase)


def parse_balance_allowance(response: object) -> BalanceAllowance:
    """Parse a ``/balance-allowance`` response into a :class:`BalanceAllowance`."""
    if not isinstance(response, dict):
        raise ExecutionError(f"unexpected balance-allowance response shape: {response!r}")
    balance = _parse_base_units(response.get("balance"), "balance")
    raw_allowances = response.get("allowances")
    if not isinstance(raw_allowances, dict):
        raise ExecutionError(f"unexpected allowances shape: {raw_allowances!r}")
    allowances: dict[str, int] = {}
    for spender, raw in raw_allowances.items():
        if not isinstance(spender, str):
            raise ExecutionError(f"allowance spender must be a string: {spender!r}")
        allowances[spender] = _parse_base_units(raw, f"allowances[{spender}]")
    return BalanceAllowance(balance=balance, allowances=allowances)


async def create_api_key(
    http: httpx.AsyncClient, signature: ApiKeyAuthSignature, *, base_url: str = CLOB_BASE_URL
) -> ApiKeyCreds:
    """Create a fresh L2 credential triple via the L1 ``ClobAuth`` message."""
    response = await _request(
        http, "POST", base_url + CREATE_API_KEY_PATH, headers=build_l1_auth_headers(signature)
    )
    _raise_for_status(response, CREATE_API_KEY_PATH, method="POST")
    return parse_api_key_creds(_decode(response, CREATE_API_KEY_PATH))


async def derive_api_key(
    http: httpx.AsyncClient, signature: ApiKeyAuthSignature, *, base_url: str = CLOB_BASE_URL
) -> ApiKeyCreds:
    """Derive the existing L2 credential triple via the L1 ``ClobAuth`` message."""
    response = await _request(
        http, "GET", base_url + DERIVE_API_KEY_PATH, headers=build_l1_auth_headers(signature)
    )
    _raise_for_status(response, DERIVE_API_KEY_PATH, method="GET")
    return parse_api_key_creds(_decode(response, DERIVE_API_KEY_PATH))


async def create_or_derive_api_key(
    http: httpx.AsyncClient,
    account: LocalAccount,
    *,
    base_url: str = CLOB_BASE_URL,
    nonce: int = 0,
) -> ApiKeyCreds:
    """Derive L2 credentials, creating them if none exist yet."""
    signature = sign_api_key_auth(
        account, chain_id=CHAIN_ID, timestamp=int(time.time()), nonce=nonce
    )
    create = await _request(
        http, "POST", base_url + CREATE_API_KEY_PATH, headers=build_l1_auth_headers(signature)
    )
    if create.status_code == 200:
        logger.debug("created new Polymarket L2 credentials for {}", account.address)
        return parse_api_key_creds(_decode(create, CREATE_API_KEY_PATH))
    if create.status_code != 400:
        _raise_for_status(create, CREATE_API_KEY_PATH, method="POST")
    logger.debug("Polymarket L2 credentials already exist; deriving")
    return await derive_api_key(http, signature, base_url=base_url)


async def authenticated_request(
    http: httpx.AsyncClient,
    auth: PolymarketAuth,
    method: str,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    json_body: object | None = None,
    base_url: str = CLOB_BASE_URL,
    timeout_s: float | None = None,
) -> Any:
    """Issue one L2-authenticated request and return its decoded JSON body."""
    body = _encode_body(json_body)
    headers = auth.headers(method, path, body)
    if body is not None:
        headers["Content-Type"] = "application/json"
    response = await _request(
        http,
        method,
        base_url + path,
        headers=headers,
        params=params,
        body=body,
        timeout_s=timeout_s,
    )
    _raise_for_status(response, path, method=method)
    return _decode(response, path)


async def fetch_balance_allowance(
    http: httpx.AsyncClient,
    auth: PolymarketAuth,
    *,
    asset_type: str,
    token_id: str | None = None,
    signature_type: int = 3,
    base_url: str = CLOB_BASE_URL,
    timeout_s: float | None = None,
) -> BalanceAllowance:
    """Read an asset's balance and allowances for the authenticated account."""
    params = {"asset_type": asset_type, "signature_type": str(signature_type)}
    if token_id is not None:
        params["token_id"] = token_id
    body = await authenticated_request(
        http,
        auth,
        "GET",
        BALANCE_ALLOWANCE_PATH,
        params=params,
        base_url=base_url,
        timeout_s=timeout_s,
    )
    return parse_balance_allowance(body)


async def _request(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    body: str | None = None,
    timeout_s: float | None = None,
) -> httpx.Response:
    try:
        return await http.request(
            method,
            url,
            headers=dict(headers) if headers is not None else None,
            params=dict(params) if params is not None else None,
            content=body.encode("utf-8") if body is not None else None,
            timeout=timeout_s if timeout_s is not None else DEFAULT_TIMEOUT_S,
        )
    except _PRE_TRANSMISSION_ERRORS as exc:
        logger.warning("CLOB {} {} never left the process: {}", method, url, exc)
        raise ExecutionRejection(f"CLOB request failed before transmission: {exc}") from exc
    except httpx.HTTPError as exc:
        logger.warning("CLOB {} {} transport failure after transmission: {}", method, url, exc)
        raise ExecutionError(f"CLOB transport failure: {exc}") from exc


def _raise_for_status(response: httpx.Response, path: str, *, method: str) -> None:
    """Raise the phase-appropriate failure for a non-success response."""
    if response.is_success:
        return
    message = _error_message(response)
    status = response.status_code
    mutating = method.upper() in _MUTATING_METHODS
    if status == 404 and not mutating and "order not found" in message.lower():
        logger.warning("CLOB has no order record for {} (HTTP 404): {}", path, message)
        raise ClobNotFoundError(f"CLOB has no order record for {path}: {message}")
    if status in _AUTH_STATUSES:
        logger.warning("CLOB auth rejected for {} (HTTP {})", path, status)
        text = f"CLOB authentication failed for {path}: {message}"
        if mutating:
            raise ExecutionRejection(text)
        raise ExecutionError(text)
    if mutating and 400 <= status < 500 and status != _RATE_LIMITED_STATUS:
        logger.warning("CLOB refused {} {} (HTTP {}): {}", method, path, status, message)
        raise ExecutionRejection(f"CLOB refused {method} {path} with HTTP {status}: {message}")
    logger.warning("CLOB {} returned HTTP {}: {}", path, status, message)
    raise ExecutionError(f"CLOB returned HTTP {status} for {path}: {message}")


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return text if text else "no error body"
    if isinstance(body, dict) and "error" in body:
        return str(body["error"])
    return str(body)


def _decode(response: httpx.Response, path: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise ExecutionError(f"CLOB returned a non-JSON response for {path}") from exc


def _encode_body(json_body: object | None) -> str | None:
    if json_body is None:
        return None
    return json.dumps(json_body, separators=(",", ":"))


def _parse_base_units(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise ExecutionError(f"{field} must be an integer, got bool")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as exc:
            raise ExecutionError(f"{field} must be a base-units integer: {value!r}") from exc
    raise ExecutionError(f"{field} must be an integer or numeric string: {value!r}")
