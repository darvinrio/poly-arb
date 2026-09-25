"""Tests for the offline arb-execution configuration validator."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from script.arb_exec.config import ConfigError, ResolvedArbExec, load_config, resolve


def _config_text(
    *,
    target: str = "2",
    markets: str = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "2"
tick_size = "0.001"
neg_risk = false
""",
    extra: str = "",
) -> str:
    """Build a complete cross-venue TOML fixture.

    Args:
        target: Execution notional target.
        markets: PM metadata table text.
        extra: Additional TOML text appended to the fixture.

    Returns:
        Complete TOML fixture.
    """
    return f"""
[execution]
leg_notional_target = "{target}"

[polymarket]
assets = ["1", "2"]
{markets}
[hyperliquid]
coins = ["44650", "#44651"]
{extra}
[[pairs]]
id = 1
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
]

[[pairs]]
id = 2
condition = "long"
target = "1.0"
min_size = "1"
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "hyperliquid", asset = "44650", weight = "1" }},
]

[[pairs]]
id = 3
condition = "long"
target = "2.0"
min_size = "1"
max_size = "500"
legs = [
    {{ venue = "polymarket", asset = "1", weight = "1" }},
    {{ venue = "polymarket", asset = "2", weight = "1" }},
    {{ venue = "hyperliquid", asset = "#44651", weight = "1" }},
]
"""


class ArbExecConfigTests(unittest.TestCase):
    """Exercise strict decoding, cross-field validation and pair-shape support."""

    def _load_text(self, text: str) -> ResolvedArbExec:
        """Decode and resolve a TOML fixture in a temporary directory.

        Args:
            text: TOML fixture text.

        Returns:
            The resolved configuration object.
        """
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(text)
            return resolve(load_config(path))

    def test_seed_is_readable_but_incomplete(self) -> None:
        """Keep the operator asset-only seed explicit about missing execution data."""
        config = load_config(Path("script/arb/arm_v_lat.toml"))

        polymarket = config.polymarket
        self.assertIsNotNone(polymarket)
        if polymarket is None:
            self.fail("seed config has no Polymarket section")
        self.assertEqual(len(polymarket.assets), 6)
        with self.assertRaisesRegex(ConfigError, "incomplete arb_exec config"):
            resolve(config)

    def test_complete_config_resolves_all_pair_shapes(self) -> None:
        """Accept same-venue, cross-venue and multi-leg pairs with defaults."""
        resolved = self._load_text(_config_text())

        self.assertEqual(resolved.execution.leg_notional_target, 2)
        self.assertEqual(resolved.execution.max_signal_age_ms, 1000)
        self.assertEqual(resolved.polymarket_assets, ("1", "2"))
        self.assertEqual(resolved.hyperliquid_coins, ("#44650", "#44651"))
        self.assertEqual(len(resolved.polymarket_metadata), 2)
        self.assertEqual([pair.id for pair in resolved.pairs], [1, 2, 3])
        self.assertEqual(len(resolved.pairs[0].legs), 2)
        self.assertEqual(resolved.pairs[1].legs[1].venue, "hyperliquid")
        self.assertEqual(len(resolved.pairs[2].legs), 3)

    def test_target_below_confirmed_minimum_is_rejected(self) -> None:
        """Reject a finite target below the confirmed one-USDC minimum."""
        with self.assertRaisesRegex(ConfigError, "leg_notional_target.*>= 1"):
            self._load_text(_config_text(target="0.99"))

    def test_missing_metadata_is_rejected(self) -> None:
        """Reject an executable pair set without one entry per PM asset."""
        markets = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true
"""
        with self.assertRaisesRegex(ConfigError, "missing.*metadata"):
            self._load_text(_config_text(markets=markets))

    def test_duplicate_metadata_is_rejected(self) -> None:
        """Reject duplicate metadata even when the values would be compatible."""
        markets = """
[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "1"
tick_size = "0.01"
neg_risk = true

[[polymarket.markets]]
asset = "2"
tick_size = "0.001"
neg_risk = false
"""
        with self.assertRaisesRegex(ConfigError, "duplicate.*metadata"):
            self._load_text(_config_text(markets=markets))

    def test_unknown_toml_field_is_rejected(self) -> None:
        """Keep typos in the execution section hard errors."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(_config_text(extra='\n[unknown]\nvalue = "x"\n'))
            with self.assertRaisesRegex(ConfigError, "unknown field"):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
