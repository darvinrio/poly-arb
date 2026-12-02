"""Tests for Polymarket execution metadata resolution, caching and the FAK wire type."""

import base64
import json
import unittest
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Final, cast
from unittest.mock import patch

import httpx
from eth_account import Account
from eth_account.signers.local import LocalAccount

from src.execution.client import ExecutionError, ExecutionRejection
from src.execution.models import StandardOrder, TimeInForce
from src.venues.polymarket.auth import ApiKeyCreds
from src.venues.polymarket.execution import (
    COLLATERAL_ASSET_TYPE,
    FixedMetadata,
    MarketMetadata,
    PolymarketExecutionClient,
    SignedOrder,
    build_order_payload,
    build_signed_order,
    parse_collateral_balance,
    resolve_tif,
)
from src.venues.polymarket.positions import (
    DATA_API_BASE_URL,
    POSITIONS_PAGE_LIMIT,
    parse_positions_page,
)
from src.venues.polymarket.signing import (
    NEG_RISK_EXCHANGE,
    STANDARD_EXCHANGE,
    recover_order_signer,
)

_TEST_WALLET: Final = "0x" + "02" * 20
_ASSET_ID: Final = str((1 << 64) + 1)
_SECOND_ASSET_ID: Final = str((1 << 64) + 2)
_ORDER_ID: Final = "0x" + "ab" * 32

_BALANCE_BODY: Final[dict[str, object]] = {
    "balance": "20000000",
    "allowances": {STANDARD_EXCHANGE: "37821069030"},
}
"""Crafted ``/balance-allowance`` COLLATERAL response, base-unit strings."""


def _positions_page(
    rows: Sequence[tuple[str, object]], *, next_cursor: str | None = None
) -> dict[str, object]:
    """Build a crafted ``/v2/positions`` page for the offline transport tests.

    Args:
        rows: ``(token_id, current_size)`` pairs for the page's ``data`` array.
        next_cursor: Cursor for the next page; ``None`` marks the last page.

    Returns:
        A decoded-shape positions page.
    """
    return {
        "data": [
            {"token_id": token_id, "current_size": current_size, "title": "ignored"}
            for token_id, current_size in rows
        ],
        "pagination": {
            "limit": POSITIONS_PAGE_LIMIT,
            "offset": 0,
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        },
    }


_PINNED_SALT: Final = 12_345
_PINNED_TS_MS: Final = 1_757_000_000_000


def _order(
    *,
    asset_id: str = _ASSET_ID,
    price: str = "0.5",
    size: str = "20",
    tif: TimeInForce = "gtc",
) -> StandardOrder:
    """Build a valid standardized Polymarket order for metadata tests.

    Args:
        asset_id: Venue-native position id.
        price: Exact limit price.
        size: Requested share size.
        tif: Standard time-in-force; ``gtc`` unless a test needs another wire type.

    Returns:
        The standardized limit order.
    """
    return StandardOrder(
        venue="polymarket",
        asset_id=asset_id,
        direction="buy",
        size=Decimal(size),
        price=Decimal(price),
        tif=tif,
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


class PolymarketFakOrderTests(unittest.IsolatedAsyncioTestCase):
    """Prove the common ``ioc`` order becomes a CLOB FAK, offline."""

    def setUp(self) -> None:
        """Create a fresh throwaway signing account for each test."""
        self.account: LocalAccount = Account.create()
        self.wallet = _TEST_WALLET

    def _signed(self, order: StandardOrder) -> SignedOrder:
        """Build one signed order against fixed market metadata.

        Args:
            order: The standardized order to sign.

        Returns:
            The signed order with its wire order type and post-only flag.
        """
        return build_signed_order(
            order,
            account=self.account,
            wallet=self.wallet,
            tick_size=Decimal("0.01"),
            neg_risk=False,
        )

    def test_ioc_maps_to_fak_without_post_only(self) -> None:
        """Map the common ``ioc`` to FAK, leaving the order not post-only."""
        self.assertEqual(resolve_tif("ioc"), ("FAK", False))

        signed = self._signed(_order(tif="ioc"))
        payload = build_order_payload(signed, owner_api_key="owner-key")

        self.assertEqual(signed.order_type, "FAK")
        self.assertFalse(signed.post_only)
        self.assertEqual(payload["orderType"], "FAK")
        self.assertNotIn("postOnly", payload)

    def test_fak_keeps_the_wire_expiration_at_zero(self) -> None:
        """Add no deadline to an immediate-or-cancel order."""
        signed = self._signed(_order(tif="ioc"))
        payload = build_order_payload(signed, owner_api_key="owner-key")
        order_body = cast(dict[str, object], payload["order"])

        self.assertEqual(signed.order.expiration, 0)
        self.assertEqual(order_body["expiration"], "0")

    def test_fak_signs_a_two_decimal_usdc_budget(self) -> None:
        """Sign a market buy as a budget at 2 dp, not a 4-dp collateral.

        Pair 23 on 2026-11-26 planned 5.41 shares at 0.57 on a 0.01-tick
        market; the shared limit contract signed ``makerAmount = 3083700``
        (3.0837 USDC) and the CLOB refused it as ``invalid amounts``. A FAK now
        signs the floored 3.08 USDC budget and the 4-decimal 5.41 shares, while
        the same order resting keeps the 4-decimal limit collateral.
        """
        fak = self._signed(_order(price="0.57", size="5.41", tif="ioc"))
        gtc = self._signed(_order(price="0.57", size="5.41", tif="gtc"))

        self.assertEqual(fak.order_type, "FAK")
        self.assertEqual(fak.order.maker_amount, 3_080_000)
        self.assertEqual(fak.order.taker_amount, 5_410_000)
        self.assertEqual(gtc.order_type, "GTC")
        self.assertEqual(gtc.order.maker_amount, 3_083_700)
        self.assertEqual(gtc.order.taker_amount, 5_410_000)

    def test_fak_wire_type_stays_outside_the_signed_order(self) -> None:
        """Prove the wire order type is outside the signed EIP-712 order.

        At this 0.5 price and 20-share size both amount contracts agree, so the
        FAK and GTC orders sign identically once salt and timestamp are pinned.
        """
        with (
            patch("src.venues.polymarket.execution.generate_salt", return_value=_PINNED_SALT),
            patch(
                "src.venues.polymarket.execution.current_timestamp_ms",
                return_value=_PINNED_TS_MS,
            ),
        ):
            fak = self._signed(_order(tif="ioc"))
            gtc = self._signed(_order(tif="gtc"))

        self.assertEqual(fak.order, gtc.order)
        self.assertEqual(fak.signature, gtc.signature)
        self.assertNotEqual(fak.order_type, gtc.order_type)
        self.assertEqual(fak.order.salt, _PINNED_SALT)
        self.assertEqual(fak.order.timestamp, _PINNED_TS_MS)
        self.assertEqual(
            recover_order_signer(fak.order, fak.signature), self.account.address.lower()
        )

    def test_gtc_and_alo_keep_their_gtc_mapping(self) -> None:
        """Leave the resting mappings untouched while FAK is added."""
        self.assertEqual(resolve_tif("gtc"), ("GTC", False))
        self.assertEqual(resolve_tif("alo"), ("GTC", True))

        payload = build_order_payload(self._signed(_order(tif="alo")), owner_api_key="owner-key")

        self.assertEqual(payload["orderType"], "GTC")
        self.assertIs(payload["postOnly"], True)

    def test_unmapped_time_in_force_is_rejected(self) -> None:
        """Reject a time-in-force the CLOB has no control for."""
        with self.assertRaisesRegex(ExecutionError, "unsupported time-in-force"):
            resolve_tif(cast(TimeInForce, "fok"))

    async def test_place_order_posts_fak_and_no_book_read(self) -> None:
        """Send exactly one ``orderType: FAK`` POST and no metadata read."""
        credentials = ApiKeyCreds(
            key="test-key",
            secret=base64.urlsafe_b64encode(b"test-secret").decode(),
            passphrase="test-passphrase",
        )
        client = _StubMetadataClient(self.account, self.wallet, (), credentials=credentials)
        bodies: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Accept the single order POST and record its body."""
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/order")
            bodies.append(cast(dict[str, object], json.loads(request.read())))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorMsg": "",
                    "orderID": _ORDER_ID,
                    "status": "matched",
                },
            )

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.place_order(
                _order(tif="ioc"), tick_size=Decimal("0.01"), neg_risk=False
            )
        finally:
            await client.aclose()

        self.assertEqual(result.status, "filled")
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]["orderType"], "FAK")
        self.assertNotIn("postOnly", bodies[0])
        self.assertEqual(client.fetch_count, 0)


class PolymarketMetadataPreloadTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the public fixed-metadata preload, offline."""

    def setUp(self) -> None:
        """Create a fresh throwaway signing account for each test."""
        self.account: LocalAccount = Account.create()
        self.wallet = _TEST_WALLET
        self.assets = [_ASSET_ID, _SECOND_ASSET_ID]

    def _entries(self) -> tuple[FixedMetadata, ...]:
        """Return one metadata entry per configured asset, in order.

        Returns:
            A standard-market entry and a neg-risk fine-tick entry.
        """
        return (
            FixedMetadata(asset_id=_ASSET_ID, tick_size=Decimal("0.01"), neg_risk=False),
            FixedMetadata(asset_id=_SECOND_ASSET_ID, tick_size=Decimal("0.001"), neg_risk=True),
        )

    def _new_client(
        self, responses: Sequence[MarketMetadata | ExecutionError] = ()
    ) -> _StubMetadataClient:
        """Build a client with deterministic metadata reads.

        Args:
            responses: Metadata values or failures returned by successive fetches.

        Returns:
            The stubbed execution client.
        """
        return _StubMetadataClient(self.account, self.wallet, responses)

    async def test_preload_populates_the_cache_and_skips_the_book(self) -> None:
        """Seed every configured asset and answer both orders from the cache."""
        client = self._new_client()

        cache = client.preload_metadata(self.assets, self._entries())
        standard = await client.build_order(_order(tif="ioc"))
        neg_risk = await client.build_order(
            _order(asset_id=_SECOND_ASSET_ID, price="0.001", tif="ioc")
        )

        self.assertEqual(list(cache), self.assets)
        self.assertEqual(
            cache[_ASSET_ID], MarketMetadata(tick_size=Decimal("0.01"), neg_risk=False)
        )
        self.assertEqual(
            cache[_SECOND_ASSET_ID],
            MarketMetadata(tick_size=Decimal("0.001"), neg_risk=True),
        )
        self.assertEqual(standard.order_type, "FAK")
        self.assertEqual(standard.order.exchange_address, STANDARD_EXCHANGE)
        self.assertEqual(neg_risk.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(client.fetch_count, 0)

    async def test_preload_normalizes_padded_asset_ids(self) -> None:
        """Canonicalize the cache key so a padded id cannot force a cold read."""
        client = self._new_client()
        padded = f"0{_ASSET_ID}"

        cache = client.preload_metadata(
            [padded], (FixedMetadata(asset_id=padded, tick_size=Decimal("0.01"), neg_risk=True),)
        )
        signed = await client.build_order(_order(tif="ioc"))

        self.assertEqual(list(cache), [_ASSET_ID])
        self.assertEqual(signed.order.exchange_address, NEG_RISK_EXCHANGE)
        self.assertEqual(client.fetch_count, 0)

    async def test_missing_entry_is_rejected_and_caches_nothing(self) -> None:
        """Fail closed on an incomplete map, leaving the cache cold."""
        client = self._new_client([MarketMetadata(tick_size=Decimal("0.01"), neg_risk=True)])

        with self.assertRaisesRegex(
            ExecutionError,
            f"missing fixed polymarket metadata for 1 asset\\(s\\): {_SECOND_ASSET_ID}",
        ):
            client.preload_metadata(self.assets, self._entries()[:1])
        await client.build_order(_order(tif="ioc"))

        self.assertEqual(client.fetch_count, 1)

    async def test_duplicate_entry_is_rejected(self) -> None:
        """Reject a second, possibly conflicting, entry for one asset."""
        client = self._new_client()
        conflicting = FixedMetadata(asset_id=_ASSET_ID, tick_size=Decimal("0.1"), neg_risk=True)

        with self.assertRaisesRegex(
            ExecutionError,
            f"duplicate or conflicting fixed polymarket metadata for asset: {_ASSET_ID}",
        ):
            client.preload_metadata(self.assets, (*self._entries(), conflicting))

        self.assertEqual(client.fetch_count, 0)

    async def test_unconfigured_asset_is_rejected(self) -> None:
        """Reject metadata for an asset the run is not configured to trade."""
        client = self._new_client()

        with self.assertRaisesRegex(ExecutionError, "is not a configured asset"):
            client.preload_metadata([_ASSET_ID], self._entries())

        self.assertEqual(client.fetch_count, 0)

    async def test_unsupported_tick_is_rejected(self) -> None:
        """Reject a tick the exchange's fixed amount math cannot express."""
        client = self._new_client()
        entries = (FixedMetadata(asset_id=_ASSET_ID, tick_size=Decimal("0.002"), neg_risk=False),)

        with self.assertRaisesRegex(ExecutionError, "unsupported tick size: 0.002"):
            client.preload_metadata([_ASSET_ID], entries)

        self.assertEqual(client.fetch_count, 0)

    async def test_malformed_asset_id_is_rejected(self) -> None:
        """Reject a non-decimal position id before anything is cached."""
        client = self._new_client()
        entries = (FixedMetadata(asset_id="0x1", tick_size=Decimal("0.01"), neg_risk=False),)

        with self.assertRaisesRegex(ExecutionError, "must be a decimal uint256 string"):
            client.preload_metadata([_ASSET_ID], entries)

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


class ParseCollateralBalanceTests(unittest.TestCase):
    """Exercise offline ``/balance-allowance`` body parsing, no network."""

    def test_parses_base_units_into_usdc(self) -> None:
        """Scale the base-unit balance down into a USDC Decimal."""
        self.assertEqual(parse_collateral_balance(_BALANCE_BODY), Decimal("20"))

    def test_parses_differing_precision_values(self) -> None:
        """Keep every significant unit the venue sends."""
        fractional = dict(_BALANCE_BODY, balance="19999999")
        zero = dict(_BALANCE_BODY, balance="0")
        one_unit = dict(_BALANCE_BODY, balance=1)

        self.assertEqual(parse_collateral_balance(fractional), Decimal("19.999999"))
        self.assertEqual(parse_collateral_balance(zero), Decimal("0"))
        self.assertEqual(parse_collateral_balance(one_unit), Decimal("0.000001"))

    def test_ignores_allowances(self) -> None:
        """Read only the balance; allowance keys and values do not matter."""
        body = {"balance": "5000000", "allowances": {"any-spender": "0"}}

        self.assertEqual(parse_collateral_balance(body), Decimal("5"))

    def test_non_mapping_body_raises(self) -> None:
        """Reject a decoded body that is not an object."""
        for body in (None, [], "/balance-allowance", 20_000_000):
            with self.assertRaises(ExecutionError):
                parse_collateral_balance(body)

    def test_malformed_balance_raises(self) -> None:
        """Reject a balance that is not an integer or numeric string."""
        for raw in ("free usdc", None, True, 12.5, ["20000000"], {"usd": 20}):
            with self.assertRaisesRegex(ExecutionError, "balance must be"):
                parse_collateral_balance(dict(_BALANCE_BODY, balance=raw))

    def test_missing_allowances_raises(self) -> None:
        """Reject a body without the allowances object."""
        body = {"balance": "20000000"}

        with self.assertRaisesRegex(ExecutionError, "unexpected allowances shape"):
            parse_collateral_balance(body)

    def test_negative_balance_raises(self) -> None:
        """Fail closed on a negative balance instead of spending the guess."""
        body = dict(_BALANCE_BODY, balance="-25")

        with self.assertRaisesRegex(ExecutionError, "negative COLLATERAL balance"):
            parse_collateral_balance(body)


class ParsePositionsPageTests(unittest.TestCase):
    """Exercise offline ``/v2/positions`` page parsing, no network."""

    def test_reads_only_token_id_and_current_size(self) -> None:
        """Ignore the endpoint's many enrichment fields."""
        page = parse_positions_page(
            {
                "data": [
                    {"token_id": _ASSET_ID, "current_size": 2.5, "title": "ignored"},
                ],
                "pagination": {"limit": 1, "offset": 0, "has_more": False, "next_cursor": None},
            }
        )

        self.assertEqual(page.data[0].token_id, _ASSET_ID)
        self.assertEqual(page.data[0].current_size, Decimal("2.5"))
        self.assertFalse(page.pagination.has_more)
        self.assertIsNone(page.pagination.next_cursor)

    def test_non_mapping_body_raises(self) -> None:
        """Reject a decoded body that is not a positions page."""
        for body in (None, [], "/v2/positions", 20_000_000):
            with self.assertRaisesRegex(ExecutionError, "unexpected positions response shape"):
                parse_positions_page(body)

    def test_missing_pagination_raises(self) -> None:
        """Reject a page without its cursor envelope."""
        with self.assertRaisesRegex(ExecutionError, "unexpected positions response shape"):
            parse_positions_page({"data": []})

    def test_negative_size_raises(self) -> None:
        """Fail closed on a negative position instead of treating it as flat."""
        body = {
            "data": [{"token_id": _ASSET_ID, "current_size": -1}],
            "pagination": {"has_more": False, "next_cursor": None},
        }

        with self.assertRaisesRegex(ExecutionError, "negative position size"):
            parse_positions_page(body)


class PolymarketAvailableBalanceTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the offline signed collateral balance read, no network."""

    def setUp(self) -> None:
        """Create a fresh throwaway signing account and L2 credentials."""
        self.account: LocalAccount = Account.create()
        self.wallet = _TEST_WALLET
        self.credentials = ApiKeyCreds(
            key="test-key",
            secret=base64.urlsafe_b64encode(b"test-secret").decode(),
            passphrase="test-passphrase",
        )

    def _new_client(
        self, handler: Callable[[httpx.Request], httpx.Response]
    ) -> PolymarketExecutionClient:
        """Build a client over a mock transport with pre-derived credentials.

        Args:
            handler: Response handler for every request the client issues.

        Returns:
            The execution client bound to the mock transport.
        """
        client = PolymarketExecutionClient(self.account, self.wallet, credentials=self.credentials)
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return client

    async def test_reads_collateral_balance_over_l2_auth(self) -> None:
        """Signed-GET the COLLATERAL balance for the Deposit Wallet, once."""
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Return the crafted balance body and record the request."""
            requests.append(request)
            return httpx.Response(200, json=_BALANCE_BODY)

        client = self._new_client(handler)
        try:
            balance = await client.available_balance()
        finally:
            await client.aclose()

        self.assertEqual(balance, Decimal("20"))
        self.assertEqual([request.url.path for request in requests], ["/balance-allowance"])
        query = requests[0].url.params
        self.assertEqual(query["asset_type"], COLLATERAL_ASSET_TYPE)
        self.assertEqual(query["signature_type"], "3")
        self.assertNotIn("token_id", query)
        self.assertEqual(requests[0].headers["POLY_API_KEY"], "test-key")
        self.assertIn("POLY_SIGNATURE", requests[0].headers)

    async def test_reads_open_positions_from_data_api(self) -> None:
        """One public positions read covers every requested token."""
        requests: list[httpx.Request] = []
        unrequested = str((1 << 64) + 3)

        def handler(request: httpx.Request) -> httpx.Response:
            """Record the request and answer with one held token."""
            requests.append(request)
            return httpx.Response(200, json=_positions_page([(_ASSET_ID, 2.0), (unrequested, 9)]))

        client = self._new_client(handler)
        try:
            positions = await client.open_positions([_ASSET_ID, _SECOND_ASSET_ID])
        finally:
            await client.aclose()

        self.assertEqual(positions, {_ASSET_ID: Decimal("2"), _SECOND_ASSET_ID: Decimal("0")})
        self.assertEqual(len(requests), 1)
        self.assertTrue(str(requests[0].url).startswith(DATA_API_BASE_URL + "/v2/positions"))
        query = requests[0].url.params
        self.assertEqual(query["user"], _TEST_WALLET.lower())
        self.assertEqual(query["status"], "OPEN")
        self.assertEqual(query["limit"], str(POSITIONS_PAGE_LIMIT))
        self.assertNotIn("cursor", query)
        self.assertNotIn("POLY_API_KEY", requests[0].headers)
        self.assertNotIn("POLY_SIGNATURE", requests[0].headers)

    async def test_follows_next_cursor_to_the_last_page(self) -> None:
        """Walk every page with the user anchor and the previous cursor."""
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer page one with a cursor, page two without."""
            requests.append(request)
            if "cursor" not in request.url.params:
                return httpx.Response(
                    200, json=_positions_page([(_ASSET_ID, 2.0)], next_cursor="page-2")
                )
            return httpx.Response(200, json=_positions_page([(_SECOND_ASSET_ID, 3.0)]))

        client = self._new_client(handler)
        try:
            positions = await client.open_positions([_ASSET_ID, _SECOND_ASSET_ID])
        finally:
            await client.aclose()

        self.assertEqual(positions, {_ASSET_ID: Decimal("2"), _SECOND_ASSET_ID: Decimal("3")})
        self.assertEqual(len(requests), 2)
        second = requests[1].url.params
        self.assertEqual(second["cursor"], "page-2")
        self.assertEqual(second["user"], _TEST_WALLET.lower())
        self.assertNotIn("status", second)

    async def test_preserves_the_requested_asset_key(self) -> None:
        """Report the caller's id form while matching the canonical token."""
        padded = "0" + _ASSET_ID

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer with the canonical token id."""
            return httpx.Response(200, json=_positions_page([(_ASSET_ID, 2.0)]))

        client = self._new_client(handler)
        try:
            positions = await client.open_positions([padded])
        finally:
            await client.aclose()

        self.assertEqual(positions, {padded: Decimal("2")})

    async def test_empty_asset_list_makes_no_request(self) -> None:
        """Answer an empty request without touching the venue."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Fail the test if any request is issued."""
            raise AssertionError("no request expected")

        client = self._new_client(handler)
        try:
            positions = await client.open_positions([])
        finally:
            await client.aclose()

        self.assertEqual(positions, {})

    async def test_malformed_page_raises(self) -> None:
        """Surface a malformed positions payload as an ExecutionError."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer with a body the parser must reject."""
            return httpx.Response(200, json={"data": "nope", "pagination": {}})

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "unexpected positions response shape"):
                await client.open_positions([_ASSET_ID])
        finally:
            await client.aclose()

    async def test_positions_http_error_raises(self) -> None:
        """Surface a non-200 as an ExecutionError naming the endpoint."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Reject the read with a plain server error."""
            return httpx.Response(500, json={"error": "internal", "code": "internal"})

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "HTTP 500 for /v2/positions"):
                await client.open_positions([_ASSET_ID])
        finally:
            await client.aclose()

    async def test_positions_transport_failure_raises(self) -> None:
        """Surface a connection failure as an ExecutionError."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Simulate the transport failing before any response exists."""
            raise httpx.ConnectError("connection refused", request=request)

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "Data API transport failure"):
                await client.open_positions([_ASSET_ID])
        finally:
            await client.aclose()

    async def test_contradictory_pagination_raises(self) -> None:
        """Refuse a page that claims more data without a cursor."""
        body = {
            "data": [{"token_id": _ASSET_ID, "current_size": 2.0}],
            "pagination": {"has_more": True, "next_cursor": None},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer with contradictory pagination."""
            return httpx.Response(200, json=body)

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "has_more without a next_cursor"):
                await client.open_positions([_ASSET_ID])
        finally:
            await client.aclose()

    async def test_repeated_cursor_raises(self) -> None:
        """Refuse a cursor walk that never advances."""
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer every page with the same cursor."""
            nonlocal calls
            calls += 1
            return httpx.Response(
                200, json=_positions_page([(_ASSET_ID, 2.0)], next_cursor="same-cursor")
            )

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "repeated a cursor"):
                await client.open_positions([_ASSET_ID])
        finally:
            await client.aclose()

        self.assertEqual(calls, 2)

    async def test_resolves_eoa_wallet_signature_type(self) -> None:
        """A wallet equal to the signing EOA queries as wallet type 0."""
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Record the request and answer with the balance body."""
            requests.append(request)
            return httpx.Response(200, json=_BALANCE_BODY)

        client = PolymarketExecutionClient(
            self.account, self.account.address, credentials=self.credentials
        )
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            await client.available_balance()
        finally:
            await client.aclose()

        self.assertEqual(requests[0].url.params["signature_type"], "0")

    async def test_uses_supplied_credentials_without_derivation(self) -> None:
        """No /auth endpoint is touched when credentials were supplied."""
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            """Record every request and answer with the balance body."""
            requests.append(request)
            return httpx.Response(200, json=_BALANCE_BODY)

        client = self._new_client(handler)
        try:
            await client.available_balance()
            await client.available_balance()
        finally:
            await client.aclose()

        self.assertEqual(
            [request.url.path for request in requests],
            ["/balance-allowance", "/balance-allowance"],
        )

    async def test_malformed_body_raises(self) -> None:
        """Surface a malformed balance payload as an ExecutionError."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Answer with a body the parser must reject."""
            return httpx.Response(200, json={"balance": "not-a-number", "allowances": {}})

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "balance must be"):
                await client.available_balance()
        finally:
            await client.aclose()

    async def test_http_error_raises(self) -> None:
        """Surface a non-200 as an ExecutionError naming the endpoint."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Reject the read with a plain server error."""
            return httpx.Response(500, json={"error": "internal"})

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(ExecutionError, "HTTP 500 for /balance-allowance"):
                await client.available_balance()
        finally:
            await client.aclose()

    async def test_transport_failure_raises(self) -> None:
        """Surface a connect failure as a rejection, never an ExecutionError.

        A ``ConnectError`` means the request never left the process, so nothing
        can have filled and the leg is an outright failure rather than an
        ambiguous outcome.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            """Simulate the transport failing before any response exists."""
            raise httpx.ConnectError("connection refused", request=request)

        client = self._new_client(handler)
        try:
            with self.assertRaisesRegex(
                ExecutionRejection, "CLOB request failed before transmission"
            ):
                await client.available_balance()
        finally:
            await client.aclose()


if __name__ == "__main__":
    unittest.main()
