"""Tests for Hyperliquid execution: HIP-4 parsing and offline balance reads."""

import unittest
from decimal import Decimal
from typing import Any, Final

from src.execution.client import ExecutionError
from src.venues.hyperliquid.execution import parse_withdrawable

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


if __name__ == "__main__":
    unittest.main()
