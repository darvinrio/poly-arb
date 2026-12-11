"""Ingest config: msgspec structs, TOML loading, fail-fast validation and limit warnings."""

from pathlib import Path
from typing import Final

import msgspec
from loguru import logger

from src.venues.hyperliquid.feed import normalize_coin

POLYMARKET_WARN_ASSETS: Final = 100
"""Sanity cap for the Polymarket asset list; the documented 100-token CLOB
market-channel cap was removed 2025-05-28 — heads-up only."""

HYPERLIQUID_WARN_SUBSCRIPTIONS: Final = 1000
"""Per-IP ws subscription limit; 2 subs per coin (l2 + l2Book) means more than
500 coins breaches it."""


class ConfigError(Exception):
    """Raised when the ingest config cannot be loaded or is malformed; the CLI exits 1."""


class PolymarketConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The ``[polymarket]`` section: ERC-1155 token ids to ingest."""

    assets: list[str]


class HyperliquidConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The ``[hyperliquid]`` section: HIP-4 outcome encodings to ingest."""

    coins: list[str]


class IngestConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Root ingest config; both venue sections are required."""

    polymarket: PolymarketConfig
    hyperliquid: HyperliquidConfig


class ResolvedIngest(msgspec.Struct, frozen=True):
    """Validated ingest inputs: deduped Polymarket asset ids and normalized Hyperliquid coins."""

    polymarket_assets: tuple[str, ...]
    hyperliquid_coins: tuple[str, ...]


def load_config(path: Path) -> IngestConfig:
    """Read and decode the ingest TOML config."""
    try:
        text = path.read_text()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    try:
        return msgspec.toml.decode(text, type=IngestConfig)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from None


def _validate_assets(assets: list[str]) -> tuple[str, ...]:
    """Validate the Polymarket asset id list: non-empty, digit strings, deduped."""
    if not assets:
        raise ConfigError(
            "polymarket.assets must not be empty; for PM-only ingest use"
            " `uv run python -m src.venues.polymarket`"
        )
    out: list[str] = []
    seen: set[str] = set()
    for asset in assets:
        if not (asset.isascii() and asset.isdigit()):
            raise ConfigError(f"polymarket asset id must be a non-empty digit string: {asset!r}")
        if asset in seen:
            logger.warning("duplicate polymarket asset ignored (keeping first): {}", asset)
            continue
        seen.add(asset)
        out.append(asset)
    return tuple(out)


def _validate_coins(coins: list[str]) -> tuple[str, ...]:
    """Validate the Hyperliquid outcome encoding list: non-empty, normalized coins, deduped."""
    if not coins:
        raise ConfigError(
            "hyperliquid.coins must not be empty; for HL-only ingest use"
            " `uv run python -m src.venues.hyperliquid`"
        )
    out: list[str] = []
    seen: set[str] = set()
    for coin in coins:
        try:
            normalized = normalize_coin(coin)
        except ValueError as exc:
            raise ConfigError(f"hyperliquid coin: {exc}") from None
        if normalized in seen:
            logger.warning("duplicate hyperliquid coin ignored (keeping first): {}", normalized)
            continue
        seen.add(normalized)
        out.append(normalized)
    return tuple(out)


def _warn_limits(asset_count: int, coin_count: int) -> None:
    """Log the hard-coded subscription limit warnings; breaches never abort."""
    if asset_count > POLYMARKET_WARN_ASSETS:
        logger.warning(
            "polymarket: {} assets > {} — single-subscription sanity cap; the documented"
            " 100-token market-channel cap was removed 2025-05-28, no limit today"
            " — heads-up only",
            asset_count,
            POLYMARKET_WARN_ASSETS,
        )
    subscriptions = 2 * coin_count
    if subscriptions > HYPERLIQUID_WARN_SUBSCRIPTIONS:
        logger.warning(
            "hyperliquid: {} coins x 2 subs = {} ws subscriptions > {} per IP (l2 + l2Book"
            " per coin); limits: 1000 subs/IP, 10 conns/IP, 30 new conns/min,"
            " 2000 outbound msgs/min",
            coin_count,
            subscriptions,
            HYPERLIQUID_WARN_SUBSCRIPTIONS,
        )


def resolve(config: IngestConfig) -> ResolvedIngest:
    """Validate a loaded config and produce the resolved ingest inputs."""
    assets = _validate_assets(config.polymarket.assets)
    coins = _validate_coins(config.hyperliquid.coins)
    _warn_limits(len(assets), len(coins))
    return ResolvedIngest(polymarket_assets=assets, hyperliquid_coins=coins)
