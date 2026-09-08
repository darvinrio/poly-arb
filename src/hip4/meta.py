"""HIP-4 outcome market discovery: wire models, /info fetch and venue filtering.

Market identity is the numeric ``outcomeId``; descriptions are best-effort
labels parsed from pipe-delimited ``key:value`` pairs and never gate a market.
"""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final

import httpx
import msgspec
from loguru import logger
from msgspec import Struct

ENV_MAINNET: Final = "mainnet"
ENV_TESTNET: Final = "testnet"
INFO_URLS: Final[dict[str, str]] = {
    ENV_MAINNET: "https://api.hyperliquid.xyz/info",
    ENV_TESTNET: "https://api-ui.hyperliquid-testnet.xyz/info",
}
PROTOCOL_VENUE: Final = "protocol"
ALL_VENUES: Final = "all"
DEFAULT_VENUES: Final = "out"
REQUEST_TIMEOUT_S: Final = 15.0
RETRY_ATTEMPTS: Final = 2
RETRY_DELAY_S: Final = 1.0
JSON_HEADERS: Final = {"Content-Type": "application/json"}
EXPIRY_KEYS: Final = ("time", "expiry")
EXPIRY_FORMAT: Final = "%Y%m%d-%H%M"


class SideSpec(Struct, frozen=True, rename="camel"):
    """One tradeable side of an outcome; list index is the sideIndex."""

    name: str


class OutcomeWire(Struct, frozen=True, rename="camel"):
    """One binary outcome from the outcomeMeta response."""

    outcome: int
    name: str
    description: str = ""
    side_specs: list[SideSpec] = []
    quote_token: str | None = None
    venue: str | None = None
    deployer_fee_scale: str | None = None


class QuestionWire(Struct, frozen=True, rename="camel"):
    """A question grouping named outcomes under a fallback outcome."""

    question: int
    name: str
    description: str = ""
    fallback_outcome: int | None = None
    named_outcomes: list[int] = []
    settled_named_outcomes: list[int] = []


class DeployerWire(Struct, frozen=True, rename="camel"):
    """A venue deployer registered on the protocol.

    Unknown wire fields (e.g. ``subDeployers``) are ignored by the decoder.
    """

    deployer: str
    venue: str | None = None


class OutcomeMeta(Struct, frozen=True, rename="camel"):
    """Full response of ``POST /info {type: "outcomeMeta"}``."""

    outcomes: list[OutcomeWire] = []
    questions: list[QuestionWire] = []
    deployers: list[DeployerWire] = []
    fee_scale: str | None = None


class SideMeta(Struct, frozen=True):
    """A tradeable side of a filtered market, resolved to its book coin."""

    side_index: int
    name: str
    coin: str


class MarketMeta(Struct, frozen=True):
    """A discovered market resolved for our use: venue applied, description parsed."""

    outcome_id: int
    name: str
    venue: str
    quote_token: str | None
    deployer_fee_scale: str | None
    description_fields: dict[str, str]
    expiry_ms: int | None
    sides: list[SideMeta]


def side_coin(outcome_id: int, side_index: int) -> str:
    """Return the per-side book coin, e.g. ``#12090`` for outcome 1209 side 0.

    Args:
        outcome_id: Numeric outcome id.
        side_index: Side within the outcome (0=Yes, 1=No typically).

    Returns:
        The ``#<outcomeId*10 + sideIndex>`` coin string.
    """
    return f"#{outcome_id * 10 + side_index}"


def parse_description(text: str) -> dict[str, str]:
    """Best-effort parse of a pipe-delimited ``key:value`` description.

    Args:
        text: Raw description, either protocol (``class:priceBinary|...``) or
            venue template (``perp:...|time:YYYYMMDD-HHMM``) style.

    Returns:
        Parsed key/value pairs; malformed segments are skipped, never raising.
    """
    fields: dict[str, str] = {}
    for segment in text.split("|"):
        key, sep, value = segment.partition(":")
        key = key.strip()
        if sep and key:
            fields[key] = value.strip()
    return fields


def parse_expiry_ms(fields: Mapping[str, str]) -> int | None:
    """Extract the expiry epoch ms from parsed description fields.

    Args:
        fields: Parsed description key/value pairs.

    Returns:
        Epoch milliseconds for the ``time``/``expiry`` key in
        ``YYYYMMDD-HHMM`` UTC, or None when absent or unparseable.
    """
    for key in EXPIRY_KEYS:
        raw = fields.get(key)
        if raw is None:
            continue
        try:
            expiry = datetime.strptime(raw, EXPIRY_FORMAT).replace(tzinfo=UTC)
        except ValueError:
            continue
        return round(expiry.timestamp() * 1000)
    return None


def venue_of(outcome: OutcomeWire) -> str:
    """Return the outcome's venue, defaulting to ``protocol`` when absent.

    Args:
        outcome: Wire outcome as decoded from outcomeMeta.

    Returns:
        The venue name; absent wire venue maps to ``protocol``.
    """
    return outcome.venue or PROTOCOL_VENUE


def build_market(outcome: OutcomeWire) -> MarketMeta:
    """Resolve one wire outcome into a MarketMeta with its description parsed.

    Args:
        outcome: Wire outcome as decoded from outcomeMeta.

    Returns:
        The resolved market with side coins and parsed description fields.
    """
    sides = [
        SideMeta(side_index=index, name=spec.name, coin=side_coin(outcome.outcome, index))
        for index, spec in enumerate(outcome.side_specs)
    ]
    fields = parse_description(outcome.description)
    return MarketMeta(
        outcome_id=outcome.outcome,
        name=outcome.name,
        venue=venue_of(outcome),
        quote_token=outcome.quote_token,
        deployer_fee_scale=outcome.deployer_fee_scale,
        description_fields=fields,
        expiry_ms=parse_expiry_ms(fields),
        sides=sides,
    )


def select_markets(meta: OutcomeMeta, venues: frozenset[str] | None = None) -> list[MarketMeta]:
    """Filter discovered outcomes by venue and resolve them to MarketMeta.

    Args:
        meta: The full outcomeMeta discovery response.
        venues: Venue names to keep (``out``, ``skew``, ``txyz``, ``protocol``),
            or None to keep every venue.

    Returns:
        One MarketMeta per matching outcome, in discovery order.
    """
    return [
        build_market(outcome)
        for outcome in meta.outcomes
        if venues is None or venue_of(outcome) in venues
    ]


def venue_counts(meta: OutcomeMeta) -> dict[str, int]:
    """Count outcomes per venue, with absent venue counted as ``protocol``.

    Args:
        meta: The full outcomeMeta discovery response.

    Returns:
        Venue name to outcome count, in first-seen venue order.
    """
    counts: dict[str, int] = {}
    for outcome in meta.outcomes:
        venue = venue_of(outcome)
        counts[venue] = counts.get(venue, 0) + 1
    return counts


async def fetch_outcome_meta(env: str = ENV_MAINNET) -> OutcomeMeta:
    """Fetch the outcomeMeta discovery document from ``POST /info``.

    Args:
        env: ``mainnet`` or ``testnet``.

    Returns:
        The decoded outcomeMeta response.

    Raises:
        ValueError: If env is unknown.
        httpx.HTTPError: On request failure after the single retry.
        msgspec.DecodeError: If the response does not match the wire models.
    """
    url = INFO_URLS.get(env)
    if url is None:
        raise ValueError(f"unknown env {env!r}; expected one of {sorted(INFO_URLS)}")
    payload = msgspec.json.encode({"type": "outcomeMeta"})
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
        return await _post_outcome_meta(client, url, payload)


async def _post_outcome_meta(client: httpx.AsyncClient, url: str, payload: bytes) -> OutcomeMeta:
    """POST the discovery payload, retrying once on network or 5xx errors.

    4xx responses (including 429) fail immediately instead of retrying into a
    rate limit; the single retry waits RETRY_DELAY_S before resending.

    Args:
        client: The httpx async client to post with.
        url: The info endpoint URL.
        payload: Encoded ``{"type": "outcomeMeta"}`` request body.

    Returns:
        The decoded outcomeMeta response.
    """
    for attempt in range(RETRY_ATTEMPTS):
        if attempt:
            await asyncio.sleep(RETRY_DELAY_S)
        try:
            resp = await client.post(url, content=payload, headers=JSON_HEADERS)
            resp.raise_for_status()
        except httpx.TransportError as exc:
            if attempt:
                raise
            logger.warning("info request failed (attempt {}): {}", attempt + 1, exc)
        except httpx.HTTPStatusError as exc:
            if attempt or exc.response.status_code < 500:
                raise
            logger.warning("info request {} (attempt {})", exc.response.status_code, attempt + 1)
        else:
            return msgspec.json.decode(resp.content, type=OutcomeMeta)
    raise RuntimeError("unreachable: retry loop exhausted")
