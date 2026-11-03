"""Tests for Hyperliquid execution: the IOC wire path, notional floor and balance reads.

Nothing here opens a transport: every case converts, wraps, signs or parses in
process, so the wire mappings, the 1 USDC floor and the ``withdrawable`` parser
are proven without an authenticated request or a live venue read.
"""

import unittest
from decimal import Decimal
from typing import Any, Final

import httpx
from eth_account import Account
from eth_account.signers.local import LocalAccount

from src.execution.client import ExecutionError
from src.execution.models import StandardOrder, TimeInForce
from src.venues.hyperliquid.execution import (
    MIN_NOTIONAL,
    TIF_WIRE,
    HyperliquidExecutionClient,
    convert_order,
    order_action,
    parse_withdrawable,
)
from src.venues.hyperliquid.signing import recover_l1_signer, sign_l1_action

_STATE_BODY: Final[dict[str, Any]] = {
    "marginSummary": {
        "accountValue": "20.0",
        "totalNtlPos": "0.0",
        "totalRawUsd": "20.0",
        "totalMarginUsed": "0.0",
    },
    "crossMaintenanceMarginUsed": "0.0",
    "withdrawable": "20.0",
    "timestamp": 1767000000000,
}
"""Crafted HLPv3 ``clearinghouseState`` info response, mainnet numeric strings."""


class ParseWithdrawableTests(unittest.TestCase):
    """Exercise offline ``clearinghouseState`` body parsing, no network."""

    def test_parses_withdrawable_as_exact_decimal(self) -> None:
        """Read the withdrawable field into an exact Decimal."""
        self.assertEqual(parse_withdrawable(_STATE_BODY), Decimal("20.0"))

    def test_parses_differing_precision_strings(self) -> None:
        """Keep every significant digit the venue sends."""
        high_precision = dict(_STATE_BODY, withdrawable="4.123456789012345678")
        zero = dict(_STATE_BODY, withdrawable="0")
        fractional = dict(_STATE_BODY, withdrawable="0.00000001")

        self.assertEqual(parse_withdrawable(high_precision), Decimal("4.123456789012345678"))
        self.assertEqual(parse_withdrawable(zero), Decimal("0"))
        self.assertEqual(parse_withdrawable(fractional), Decimal("0.00000001"))

    def test_parses_json_number_values(self) -> None:
        """Accept a numeric (non-string) withdrawable per JSON coercion."""
        self.assertEqual(parse_withdrawable(dict(_STATE_BODY, withdrawable=16)), Decimal("16"))
        self.assertEqual(parse_withdrawable(dict(_STATE_BODY, withdrawable=4.5)), Decimal("4.5"))

    def test_non_mapping_body_raises(self) -> None:
        """Reject a decoded body that is not an object."""
        for body in (None, [], "clearinghouseState", 20.0):
            with self.assertRaises(ExecutionError):
                parse_withdrawable(body)

    def test_error_body_raises(self) -> None:
        """Surface a top-level info error as an ExecutionError."""
        body = {"error": "User 0xabc does not exist."}

        with self.assertRaisesRegex(ExecutionError, "does not exist"):
            parse_withdrawable(body)

    def test_missing_withdrawable_raises(self) -> None:
        """Reject a shape without a withdrawable field."""
        body = {"marginSummary": {"accountValue": "20.0"}, "timestamp": 1}

        with self.assertRaisesRegex(ExecutionError, "missing numeric withdrawable"):
            parse_withdrawable(body)

    def test_non_numeric_withdrawable_raises(self) -> None:
        """Reject a withdrawable that is not a JSON number or numeric string."""
        for raw in ("free margin", None, True, ["20"], {"usd": 20}):
            with self.assertRaisesRegex(ExecutionError, "malformed|missing numeric"):
                parse_withdrawable(dict(_STATE_BODY, withdrawable=raw))

    def test_non_finite_withdrawable_raises(self) -> None:
        """Reject a withdrawable that coerces to a non-finite Decimal."""
        for raw in ("NaN", "Infinity", "-Infinity", "sNaN"):
            with self.assertRaisesRegex(ExecutionError, "non-finite withdrawable"):
                parse_withdrawable(dict(_STATE_BODY, withdrawable=raw))


_COIN: Final = "#44650"
_CLIENT_ORDER_ID: Final = "0x" + "cd" * 16
_NONCE: Final = 1_757_000_000_000


def _order(*, size: str = "20", price: str = "0.5", tif: TimeInForce = "gtc") -> StandardOrder:
    """Build a valid standardized Hyperliquid order for the wire-path tests.

    Args:
        size: Integral share size.
        price: Limit price with at most 5 decimal places.
        tif: Standard time-in-force; ``gtc`` unless a test needs another wire value.

    Returns:
        The standardized limit order.
    """
    return StandardOrder(
        venue="hyperliquid",
        asset_id=_COIN,
        direction="buy",
        size=Decimal(size),
        price=Decimal(price),
        tif=tif,
        client_order_id=_CLIENT_ORDER_ID,
    )


class HyperliquidIocWireTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the common ``ioc`` order on the exchange's own wire shape."""

    def setUp(self) -> None:
        """Create a fresh throwaway signing account for each test."""
        self.account: LocalAccount = Account.create()

    def test_ioc_maps_to_the_exchange_ioc_wire_value(self) -> None:
        """Map the common ``ioc`` to ``Ioc`` and carry it into the action."""
        self.assertEqual(TIF_WIRE["ioc"], "Ioc")

        wire = convert_order(_order(tif="ioc"))
        action = order_action(wire)

        self.assertEqual(wire.t.limit.tif, "Ioc")
        self.assertTrue(wire.b)
        self.assertEqual(wire.c, _CLIENT_ORDER_ID)
        self.assertEqual(
            action,
            {
                "type": "order",
                "orders": [
                    {
                        "a": wire.a,
                        "b": True,
                        "p": "0.5",
                        "s": "20",
                        "r": False,
                        "t": {"limit": {"tif": "Ioc"}},
                        "c": _CLIENT_ORDER_ID,
                    }
                ],
                "grouping": "na",
            },
        )

    def test_resting_time_in_forces_keep_their_wire_values(self) -> None:
        """Leave GTC and ALO mappings untouched while IOC is proven."""
        self.assertEqual(convert_order(_order(tif="gtc")).t.limit.tif, "Gtc")
        self.assertEqual(convert_order(_order(tif="alo")).t.limit.tif, "Alo")

    def test_ioc_action_signs_and_recovers_offline(self) -> None:
        """Sign the IOC action and recover the signer without any request."""
        action = order_action(convert_order(_order(tif="ioc")))

        signature = sign_l1_action(self.account, action, None, _NONCE, None, True)
        recovered = recover_l1_signer(action, signature, None, _NONCE, None, True)

        self.assertEqual(recovered, self.account.address.lower())

    def test_below_minimum_notional_is_rejected_locally(self) -> None:
        """Report a sub-1 USDC IOC order before anything is signed or sent."""
        with self.assertRaisesRegex(ExecutionError, "USDC minimum"):
            convert_order(_order(size="20", price="0.04", tif="ioc"))

    def test_exactly_the_minimum_notional_is_accepted(self) -> None:
        """Accept the 1 USDC floor itself, with no venue probe involved."""
        self.assertEqual(MIN_NOTIONAL, Decimal("1"))

        wire = convert_order(_order(size="20", price="0.05", tif="ioc"))

        self.assertEqual(wire.p, "0.05")
        self.assertEqual(wire.s, "20")

    async def test_ioc_conversion_makes_no_exchange_request(self) -> None:
        """Keep the whole IOC path offline: a client that must never be called."""
        client = HyperliquidExecutionClient(self.account)
        transport = httpx.AsyncClient(transport=httpx.MockTransport(self._no_request))
        client._http = transport
        try:
            wire = convert_order(_order(tif="ioc"))
        finally:
            await transport.aclose()
        self.assertEqual(wire.t.limit.tif, "Ioc")

    def _no_request(self, request: httpx.Request) -> httpx.Response:
        """Fail the test if the offline IOC path reaches the exchange.

        Args:
            request: The unexpected exchange request.

        Raises:
            AssertionError: Always; an offline test must make no request.
        """
        raise AssertionError(f"offline IOC proof made a request: {request.method} {request.url}")


if __name__ == "__main__":
    unittest.main()
