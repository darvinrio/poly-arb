"""Tests for Hyperliquid execution: the IOC wire path, notional floor and balance reads.

Nothing here opens a transport: every case converts, wraps, signs or parses in
process, so the wire mappings, the 1 USDC floor and the spot balance parser
are proven without an authenticated request or a live venue read.
"""

import unittest
from decimal import Decimal
from typing import Any, Final

import httpx
from eth_account import Account
from eth_account.signers.local import LocalAccount

from src.execution.client import ExecutionError, ExecutionRejection
from src.execution.models import StandardOrder, TimeInForce
from src.venues.hyperliquid.execution import (
    MIN_NOTIONAL,
    TIF_WIRE,
    HyperliquidExecutionClient,
    convert_order,
    order_action,
    parse_spot_available,
    parse_spot_positions,
)
from src.venues.hyperliquid.signing import recover_l1_signer, sign_l1_action

_SPOT_BODY: Final[dict[str, Any]] = {
    "balances": [
        {
            "coin": "USDC",
            "token": 0,
            "total": "36.90001862",
            "hold": "0.0",
            "entryNtl": "0.0",
        }
    ],
    "tokenToAvailableAfterMaintenance": [[0, "36.90001862"]],
}
"""Crafted ``spotClearinghouseState`` info response, mainnet numeric strings."""


class ParseSpotAvailableTests(unittest.TestCase):
    """Exercise offline ``spotClearinghouseState`` body parsing, no network."""

    def test_parses_total_minus_hold_as_exact_decimal(self) -> None:
        """Subtract the held amount from the total into an exact Decimal."""
        self.assertEqual(parse_spot_available(_SPOT_BODY), Decimal("36.90001862"))

    def test_parses_held_balance(self) -> None:
        """Subtract a nonzero hold, the open-order reservation."""
        body = dict(_SPOT_BODY, balances=[dict(_SPOT_BODY["balances"][0], total="50", hold="10")])

        self.assertEqual(parse_spot_available(body), Decimal("40"))

    def test_parses_differing_precision_strings(self) -> None:
        """Keep every significant digit the venue sends."""
        body = dict(
            _SPOT_BODY,
            balances=[
                dict(_SPOT_BODY["balances"][0], total="4.123456789012345678", hold="0.00000001")
            ],
        )

        self.assertEqual(parse_spot_available(body), Decimal("4.123456779012345678"))

    def test_parses_json_number_values(self) -> None:
        """Accept numeric (non-string) fields per JSON coercion."""
        body = dict(_SPOT_BODY, balances=[dict(_SPOT_BODY["balances"][0], total=16, hold=4.5)])

        self.assertEqual(parse_spot_available(body), Decimal("11.5"))

    def test_non_mapping_body_raises(self) -> None:
        """Reject a decoded body that is not an object."""
        for body in (None, [], "spotClearinghouseState", 20.0):
            with self.assertRaises(ExecutionError):
                parse_spot_available(body)

    def test_error_body_raises(self) -> None:
        """Surface a top-level info error as an ExecutionError."""
        body = {"error": "User 0xabc does not exist."}

        with self.assertRaisesRegex(ExecutionError, "does not exist"):
            parse_spot_available(body)

    def test_missing_balances_raises(self) -> None:
        """Reject a shape without a balances list."""
        body = {"tokenToAvailableAfterMaintenance": [[0, "20"]]}

        with self.assertRaisesRegex(ExecutionError, "missing balances list"):
            parse_spot_available(body)

    def test_no_usdc_entry_raises(self) -> None:
        """Reject a balances list without a USDC entry."""
        body = dict(_SPOT_BODY, balances=[{"coin": "HYPE", "token": 1, "total": "5", "hold": "0"}])

        with self.assertRaisesRegex(ExecutionError, "no USDC entry"):
            parse_spot_available(body)

    def test_missing_field_raises(self) -> None:
        """Reject a USDC entry without one of the numeric fields."""
        for field in ("total", "hold"):
            entry = {k: v for k, v in _SPOT_BODY["balances"][0].items() if k != field}
            body = dict(_SPOT_BODY, balances=[entry])

            with self.assertRaisesRegex(ExecutionError, f"missing numeric {field}"):
                parse_spot_available(body)

    def test_non_numeric_field_raises(self) -> None:
        """Reject a field that is not a JSON number or numeric string."""
        for raw in ("free balance", None, True, ["20"], {"usd": 20}):
            body = dict(_SPOT_BODY, balances=[dict(_SPOT_BODY["balances"][0], total=raw)])

            with self.assertRaisesRegex(ExecutionError, "malformed|missing numeric"):
                parse_spot_available(body)

    def test_non_finite_field_raises(self) -> None:
        """Reject a field that coerces to a non-finite Decimal."""
        for raw in ("NaN", "Infinity", "-Infinity", "sNaN"):
            body = dict(_SPOT_BODY, balances=[dict(_SPOT_BODY["balances"][0], hold=raw)])

            with self.assertRaisesRegex(ExecutionError, "non-finite hold"):
                parse_spot_available(body)


class ParseSpotPositionsTests(unittest.TestCase):
    """Exercise offline held-position parsing from a spot body, no network."""

    _BODY: Final[dict[str, Any]] = {
        "balances": [
            {"coin": "USDC", "token": 0, "total": "10", "hold": "0"},
            {"coin": "#44650", "token": 1, "total": "20", "hold": "0"},
            {"coin": "HYPE", "token": 2, "total": "5", "hold": "0"},
        ]
    }
    """Crafted spot body mixing collateral, one outcome coin and another token."""

    def test_reports_each_requested_coin_and_zero_when_absent(self) -> None:
        """Cover every requested coin, defaulting an unheld one to zero."""
        found = parse_spot_positions(self._BODY, ["#44650", "#44651"])

        self.assertEqual(found, {"#44650": Decimal("20"), "#44651": Decimal("0")})

    def test_ignores_usdc_and_unrequested_tokens(self) -> None:
        """Read outcome coins only; collateral and other tokens do not leak in."""
        found = parse_spot_positions(self._BODY, ["#44651"])

        self.assertEqual(found, {"#44651": Decimal("0")})

    def test_accepts_json_number_values(self) -> None:
        """Accept numeric (non-string) totals per JSON coercion."""
        body = {"balances": [{"coin": "#44650", "total": 12.5, "hold": "0"}]}

        self.assertEqual(parse_spot_positions(body, ["#44650"]), {"#44650": Decimal("12.5")})

    def test_non_mapping_body_raises(self) -> None:
        """Reject a decoded body that is not an object."""
        for body in (None, [], "spotClearinghouseState", 20.0):
            with self.assertRaises(ExecutionError):
                parse_spot_positions(body, ["#44650"])

    def test_error_body_raises(self) -> None:
        """Surface a top-level info error as an ExecutionError."""
        with self.assertRaisesRegex(ExecutionError, "does not exist"):
            parse_spot_positions({"error": "User 0xabc does not exist."}, ["#44650"])

    def test_missing_balances_raises(self) -> None:
        """Reject a shape without a balances list."""
        with self.assertRaisesRegex(ExecutionError, "missing balances list"):
            parse_spot_positions({}, ["#44650"])

    def test_malformed_total_raises(self) -> None:
        """Fail closed when an entry's total is not a JSON number."""
        for raw in ("free", None, True, ["20"], {"usd": 20}):
            body = {"balances": [{"coin": "#44650", "total": raw}]}

            with self.assertRaisesRegex(ExecutionError, "missing numeric total|malformed total"):
                parse_spot_positions(body, ["#44650"])

    def test_non_finite_total_raises(self) -> None:
        """Reject a total that coerces to a non-finite Decimal."""
        for raw in ("NaN", "Infinity", "-Infinity", "sNaN"):
            body = {"balances": [{"coin": "#44650", "total": raw}]}

            with self.assertRaisesRegex(ExecutionError, "non-finite total"):
                parse_spot_positions(body, ["#44650"])

    def test_negative_total_raises(self) -> None:
        """Fail closed on a negative position instead of treating it as flat."""
        body = {"balances": [{"coin": "#44650", "total": "-1"}]}

        with self.assertRaisesRegex(ExecutionError, "negative total"):
            parse_spot_positions(body, ["#44650"])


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
        with self.assertRaisesRegex(ExecutionRejection, "USDC minimum"):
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
