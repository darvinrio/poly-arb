"""Polymarket CLOB authentication: L1 credential derivation and L2 request signing.

The CLOB has two auth layers. **L1** signs a fixed ``ClobAuth`` EIP-712 message
with the owner EOA once, over ``/auth/api-key`` (create) or
``/auth/derive-api-key``; the response is a key/secret/passphrase triple. **L2**
signs every subsequent request with HMAC-SHA256 over
``timestamp + method + path + body`` using that secret, carried in the
``POLY_*`` headers. Credentials are derived once and reused.

The signing primitives live in :mod:`src.venues.polymarket.signing`; this module
owns the transport-facing side: building the L1/L2 header sets, parsing the
credential response, deriving credentials, and issuing authenticated requests
with a phase-classified failure. A failure that proves the request never reached
the CLOB — a connection/setup error, or a 4xx refusal of a state-changing request
— is a :class:`~src.execution.client.ExecutionRejection`; everything that may
have reached it and left an unknown outcome — a read/write timeout, a protocol
failure, a 5xx or a 429 — is an :class:`~src.execution.client.ExecutionError`.
No request is ever retried and secrets are never logged.
"""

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
    """An L2 API credential triple derived from the owner EOA.

    The secret is an HMAC key and the passphrase accompanies the key; both must
    never appear in logs, so the generated repr is replaced with a redacted one.
    """

    key: str
    secret: str
    passphrase: str

    def __repr__(self) -> str:
        """Return a redacted representation that never exposes the secret.

        Returns:
            A fixed string with every secret field masked.
        """
        return "ApiKeyCreds(key=<redacted>, secret=<redacted>, passphrase=<redacted>)"


class BalanceAllowance(Struct):
    """Balance and per-spender allowances for one asset, in base units."""

    balance: int
    allowances: dict[str, int]


class ClobNotFoundError(ExecutionError):
    """The CLOB answered HTTP 404 with its documented ``Order not found`` body.

    Only that documented miss maps to this type: it is evidence that the CLOB
    holds no record of the order, which an order-status read may report as
    *absent*. Every other non-2xx — including a 404 with an unrecognized body, a
    5xx and transport failures — stays a plain
    :class:`~src.execution.client.ExecutionError`, because those say nothing
    about whether the order exists.
    """


class PolymarketAuth:
    """Binds an owner EOA and its derived credentials to per-request headers.

    ``address`` is the EOA that signs L1 messages and is sent as ``POLY_ADDRESS``
    on every L2 request; the credentials are the derived L2 triple. Copy/pass
    ``ApiKeyCreds`` is redacted on repr so this object is safe to log.
    """

    def __init__(self, account: LocalAccount, credentials: ApiKeyCreds) -> None:
        """Store the signing account and its L2 credentials.

        Args:
            account: EOA that owns the credentials.
            credentials: Derived key/secret/passphrase triple.
        """
        self._account = account
        self._credentials = credentials

    @property
    def address(self) -> str:
        """Return the EOA address sent as ``POLY_ADDRESS``.

        Returns:
            The checksummed owner EOA address.
        """
        return self._account.address

    @property
    def credentials(self) -> ApiKeyCreds:
        """Return the bound L2 credentials.

        Returns:
            The key/secret/passphrase triple.
        """
        return self._credentials

    def headers(
        self, method: str, path: str, body: str | None = None, *, timestamp: int | None = None
    ) -> dict[str, str]:
        """Build the L2 authentication headers for one request.

        Args:
            method: HTTP method, uppercase (e.g. ``GET``).
            path: Request path without the query string (e.g. ``/balance-allowance``).
            body: Exact JSON request body string, or ``None`` for bodyless requests.
            timestamp: Request timestamp in seconds; defaults to now.

        Returns:
            The five ``POLY_*`` headers.
        """
        return build_l2_auth_headers(
            self._credentials,
            address=self._account.address,
            method=method,
            path=path,
            body=body,
            timestamp=timestamp,
        )


def build_l1_auth_headers(signature: ApiKeyAuthSignature) -> dict[str, str]:
    """Build the L1 ``ClobAuth`` headers used to create or derive credentials.

    Args:
        signature: A signed ``ClobAuth`` message.

    Returns:
        The ``POLY_ADDRESS``/``POLY_NONCE``/``POLY_SIGNATURE``/``POLY_TIMESTAMP``
        headers.
    """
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
    """Build the L2 HMAC headers for one authenticated request.

    Args:
        credentials: Derived key/secret/passphrase triple.
        address: Owner EOA sent as ``POLY_ADDRESS``.
        method: HTTP method, uppercase.
        path: Request path without the query string.
        body: Exact JSON request body string, or ``None`` for bodyless requests.
        timestamp: Request timestamp in seconds; defaults to now.

    Returns:
        The five ``POLY_*`` headers, with a base64url HMAC signature.
    """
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
    """Parse an L1 credential response into an :class:`ApiKeyCreds`.

    Args:
        response: Decoded ``/auth/api-key`` or ``/auth/derive-api-key`` body.

    Returns:
        The parsed credential triple.

    Raises:
        ExecutionError: If the body is not the expected
            ``apiKey``/``secret``/``passphrase`` object.
    """
    if not isinstance(response, dict):
        raise ExecutionError(f"unexpected credential response shape: {response!r}")
    key = response.get("apiKey")
    secret = response.get("secret")
    passphrase = response.get("passphrase")
    if not (isinstance(key, str) and isinstance(secret, str) and isinstance(passphrase, str)):
        raise ExecutionError("credential response missing key/secret/passphrase")
    return ApiKeyCreds(key=key, secret=secret, passphrase=passphrase)


def parse_balance_allowance(response: object) -> BalanceAllowance:
    """Parse a ``/balance-allowance`` response into a :class:`BalanceAllowance`.

    Args:
        response: Decoded ``/balance-allowance`` body.

    Returns:
        The balance and per-spender allowances in base units.

    Raises:
        ExecutionError: If the body is not the expected balance/allowances object.
    """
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
    """Create a fresh L2 credential triple via the L1 ``ClobAuth`` message.

    Args:
        http: The shared HTTP transport.
        signature: A signed ``ClobAuth`` message.
        base_url: CLOB base URL.

    Returns:
        The newly created credential triple.

    Raises:
        ExecutionRejection: If the create request never reached the CLOB or the
            CLOB refused it with a 4xx.
        ExecutionError: On an ambiguous transport failure or a 5xx/429 response.
    """
    response = await _request(
        http, "POST", base_url + CREATE_API_KEY_PATH, headers=build_l1_auth_headers(signature)
    )
    _raise_for_status(response, CREATE_API_KEY_PATH, method="POST")
    return parse_api_key_creds(_decode(response, CREATE_API_KEY_PATH))


async def derive_api_key(
    http: httpx.AsyncClient, signature: ApiKeyAuthSignature, *, base_url: str = CLOB_BASE_URL
) -> ApiKeyCreds:
    """Derive the existing L2 credential triple via the L1 ``ClobAuth`` message.

    Args:
        http: The shared HTTP transport.
        signature: A signed ``ClobAuth`` message.
        base_url: CLOB base URL.

    Returns:
        The existing credential triple.

    Raises:
        ExecutionRejection: If the derive request never reached the CLOB.
        ExecutionError: On an ambiguous transport failure, a rejected read or a
            malformed response.
    """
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
    """Derive L2 credentials, creating them if none exist yet.

    The CLOB rejects a create with HTTP 400 once the account already has a key,
    so a 400 is treated as "already derived" and retried against the derive
    endpoint. Any other failure is surfaced unchanged.

    Args:
        http: The shared HTTP transport.
        account: EOA that owns the credentials.
        base_url: CLOB base URL.
        nonce: Credential nonce; ``0`` for a fresh derivation.

    Returns:
        The created or existing credential triple.

    Raises:
        ExecutionRejection: If neither credential request reached the CLOB, or a
            mutating create was refused with a 4xx.
        ExecutionError: On an ambiguous transport failure or a non-200 derive
            response.
    """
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
    """Issue one L2-authenticated request and return its decoded JSON body.

    The body is serialized exactly as HMAC signs it (compact separators) so the
    signature always matches what is sent; the JSON content type is added after
    signing because the HMAC covers the timestamp, method, path and body, never
    the headers. A request that provably never reached the CLOB is reported as
    :class:`~src.execution.client.ExecutionRejection`: a connection/setup
    failure, or a 4xx refusal (except 429) of a state-changing request, because
    the server refused the request and cannot have executed it. Every ambiguous
    outcome — a read/write timeout, a protocol failure, a 5xx or a 429 — stays an
    :class:`~src.execution.client.ExecutionError`. A read-side 401/403 and every
    other read-side 4xx are an execution error too: a failed read is not an order
    and says nothing about a fill. The request is attempted exactly once.

    Args:
        http: The shared HTTP transport.
        auth: The owner EOA and its L2 credentials.
        method: HTTP method, uppercase.
        path: Request path without the query string.
        params: Optional query parameters.
        json_body: Optional JSON request body; ``None`` for bodyless requests.
        base_url: CLOB base URL.
        timeout_s: Per-call timeout override, in seconds.

    Returns:
        The decoded JSON response body.

    Raises:
        ExecutionRejection: If the request never reached the CLOB — a
            connection/setup failure, or a 4xx refusal of a POST/PUT/PATCH/DELETE.
        ExecutionError: On an ambiguous transport failure, a read-side 4xx, a
            5xx, a 429 or a malformed JSON body.
    """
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
    """Read an asset's balance and allowances for the authenticated account.

    Args:
        http: The shared HTTP transport.
        auth: The owner EOA and its L2 credentials.
        asset_type: CLOB asset type, e.g. ``COLLATERAL``.
        token_id: Optional position id for a conditional-token asset.
        signature_type: Wallet type the CLOB should resolve against.
        base_url: CLOB base URL.
        timeout_s: Per-call timeout override, in seconds.

    Returns:
        The balance and per-spender allowances in base units.

    Raises:
        ExecutionRejection: If the request never reached the CLOB, i.e. a
            connection or setup failure.
        ExecutionError: On an auth rejection, an ambiguous transport failure or
            a malformed body.
    """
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
    """Raise the phase-appropriate failure for a non-success response.

    The HTTP status is evidence about where the request stopped. For a mutating
    method a 4xx (except 429) is the server refusing the request: it is a
    definitive rejection and cannot have executed the order. For a read the same
    status only means the read failed, so it stays an execution error. A 5xx and
    a 429 are always ambiguous because the request may already have been applied.
    A GET 404 carrying the documented ``Order not found`` body is the one
    documented recordless answer, reported as :class:`ClobNotFoundError`.

    Args:
        response: The CLOB response.
        path: Request path, for the error text.
        method: HTTP method the request used, uppercase.

    Raises:
        ClobNotFoundError: On a GET 404 whose body is the documented order miss.
        ExecutionRejection: On a 4xx refusal of a mutating request.
        ExecutionError: On a read-side 4xx, a 5xx, a 429, or any other failure.
    """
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
