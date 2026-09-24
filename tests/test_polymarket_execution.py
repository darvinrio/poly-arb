"""Tests for Polymarket execution metadata resolution and caching."""

import base64
import unittest
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

import httpx
from eth_account import Account
from eth_account.signers.local import LocalAccount

from src.execution.client import ExecutionError
from src.execution.models import StandardOrder
from src.venues.polymarket.auth import ApiKeyCreds
from src.venues.polymarket.execution import MarketMetadata, PolymarketExecutionClient
from src.venues.polymarket.signing import NEG_RISK_EXCHANGE, STANDARD_EXCHANGE

_TEST_WALLET: Final = "0x" + "02" * 20
_ASSET_ID: Final = str((1 << 64) + 1)
_ORDER_ID: Final = "0x" + "ab" * 32


def _order(*, asset_id: str = _ASSET_ID, price: str = "0.5") -> StandardOrder:
    """Build a valid standardized Polymarket order for metadata tests.

    Args:
        asset_id: Venue-native position id.
        price: Exact limit price.

    Returns:
        The standardized limit order.
    """
    return StandardOrder(
        venue="polymarket",
        asset_id=asset_id,
        direction="buy",
        size=Decimal("20"),
        price=Decimal(price),
    )


class _StubMetadataClient(PolymarketExecutionClient):
    """Execution client whose cold-start metadata reads are deterministic."""

    def __init__(
        self,
        account: LocalAccount,
        wallet: str,
        responses: Sequence[MarketMetadata | ExecutionError],
        *,
        credentials: ApiKeyCreds | None = None,
    ) -> None:
        """Initialize the client with queued metadata fetch outcomes.

        Args:
            account: Owner EOA used to sign test orders.
            wallet: Deposit Wallet address.
            responses: Metadata values or failures returned by successive fetches.
            credentials: Optional pre-derived L2 credentials.
        """
        super().__init__(account, wallet, credentials)
        self._responses = list(responses)
        self.fetch_count = 0
        self.fetched_asset_ids: list[str] = []

    async def _fetch_market_metadata(self, asset_id: str) -> MarketMetadata:
        """Return the next queued metadata outcome.

        Args:
            asset_id: Normalized asset id passed by the resolver.

        Returns:
            The next queued market metadata value.

        Raises:
            ExecutionError: If the next queued outcome is a failure.
        """
        self.fetch_count += 1
        self.fetched_asset_ids.append(asset_id)
        response = self._responses.pop(0)
        if isinstance(response, ExecutionError):
            raise response
        return response


class PolymarketExecutionMetadataTests(unittest.IsolatedAsyncioTestCase):
    """Exercise caller precedence, caching, fallback and order placement."""

    def setUp(self) -> None:
        """Create a fresh throwaway signing account for each test."""
        self.account: LocalAccount = Account.create()
        self.wallet = _TEST_WALLET

    def _new_client(
        self,
        responses: Sequence[MarketMetadata | ExecutionError] = (),
        *,
        credentials: ApiKeyCreds | None = None,
    ) -> _StubMetadataClient:
        """Build a client with deterministic metadata reads.

        Args:
            responses: Metadata values or failures returned by successive fetches.
            credentials: Optional pre-derived L2 credentials.

        Returns:
            The stubbed execution client.
        """
        return _StubMetadataClient(
            self.account,
            self.wallet,
            responses,
            credentials=credentials,
        )

    async def test_supplied_metadata_skips_fetch_and_is_cached(self) -> None:
        """Use fully supplied metadata without a read and reuse it on the next build."""
        client = self._new_client()

        supplied = await client.build_order(_order(), tick_size=Decimal("0.01"), neg_risk=False)
        cached = await client.build_order(_order())

        self.assertEqual(supplied.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(cached.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(client.fetch_count, 0)

    async def test_cold_start_fetches_once_and_normalizes_cache_key(self) -> None:
        """Fetch once for a padded asset id and reuse the normalized cache entry."""
        metadata = MarketMetadata(tick_size=Decimal("0.01"), neg_risk=True)
        client = self._new_client([metadata])

        first = await client.build_order(_order(asset_id=f"0{_ASSET_ID}"))
        second = await client.build_order(_order())

        self.assertEqual(first.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(second.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(client.fetched_asset_ids, [_ASSET_ID])
        self.assertEqual(client.fetch_count, 1)

    async def test_supplied_tick_fills_missing_neg_risk_and_wins_api_tick(self) -> None:
        """Fetch only for missing neg-risk and keep the caller's current tick."""
        api_metadata = MarketMetadata(tick_size=Decimal("0.01"), neg_risk=True)
        client = self._new_client([api_metadata])
        order = _order(price="0.501")

        supplied = await client.build_order(order, tick_size=Decimal("0.001"))
        cached = await client.build_order(order)

        self.assertEqual(supplied.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(cached.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(client.fetch_count, 1)

    async def test_supplied_neg_risk_overrides_cached_value(self) -> None:
        """Update and reuse an externally supplied neg-risk flag without another fetch."""
        metadata = MarketMetadata(tick_size=Decimal("0.01"), neg_risk=True)
        client = self._new_client([metadata])

        initial = await client.build_order(_order())
        overridden = await client.build_order(_order(), neg_risk=False)
        cached = await client.build_order(_order())

        self.assertEqual(initial.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(overridden.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(cached.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(client.fetch_count, 1)

    async def test_failed_metadata_fetch_is_not_cached(self) -> None:
        """Retry a failed cold start and cache only the later successful response."""
        client = self._new_client(
            [
                ExecutionError("book unavailable"),
                MarketMetadata(tick_size=Decimal("0.01"), neg_risk=False),
            ]
        )

        with self.assertRaisesRegex(ExecutionError, "book unavailable"):
            await client.build_order(_order())
        signed = await client.build_order(_order())

        self.assertEqual(signed.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(client.fetch_count, 2)

    async def test_invalid_supplied_tick_fails_before_metadata_fetch(self) -> None:
        """Reject an unsupported caller tick without touching the network."""
        client = self._new_client()

        with self.assertRaisesRegex(ExecutionError, "unsupported tick size: 0.002"):
            await client.build_order(_order(), tick_size=Decimal("0.002"), neg_risk=False)

        self.assertEqual(client.fetch_count, 0)

    async def test_place_order_forwards_metadata_without_book_request(self) -> None:
        """Forward supplied metadata through placement and POST only the order."""
        credentials = ApiKeyCreds(
            key="test-key",
            secret=base64.urlsafe_b64encode(b"test-secret").decode(),
            passphrase="test-passphrase",
        )
        client = self._new_client(credentials=credentials)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Return an accepted order response and record the request."""
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorMsg": "",
                    "orderID": _ORDER_ID,
                    "status": "live",
                },
            )

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.place_order(_order(), tick_size=Decimal("0.01"), neg_risk=False)
        finally:
            await client.aclose()

        self.assertEqual(result.status, "resting")
        self.assertEqual(result.oid, _ORDER_ID)
        self.assertEqual([request.url.path for request in requests], ["/order"])
        self.assertEqual(client.fetch_count, 0)
