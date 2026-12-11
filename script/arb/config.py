"""Arb config: msgspec structs, TOML loading, fail-fast validation and limit warnings.

The TOML file is a superset of the ingest config: the optional ``[polymarket]``
and ``[hyperliquid]`` sections (at least one required) list the instruments to
subscribe, the optional ``[arb]`` section carries the detector defaults, and
``[[pairs]]`` declares arb pairs whose legs must reference subscribed
instruments. All structs set ``forbid_unknown_fields`` so a typo is a hard
error. Validation runs before any wiring: malformed values raise
``ConfigError`` (the CLI logs and exits 1), duplicates within a venue's list
warn and dedupe (first wins), and limit breaches warn and continue.
"""

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final, Literal

import msgspec
from loguru import logger

from script.ingest.config import HYPERLIQUID_WARN_SUBSCRIPTIONS, POLYMARKET_WARN_ASSETS
from src.common.models import Venue
from src.venues.hyperliquid.feed import normalize_coin

DEFAULT_EDGE: Final = "0.01"
"""Default per-unit edge subtracted from the pair target when a pair omits ``edge``."""

DEFAULT_COOLDOWN_MS: Final = "2000"
"""Default re-arm cooldown in milliseconds when a pair omits ``cooldown_ms``."""

DEFAULT_FEE_BUFFER: Final = "0.02"
"""Default fee reserve per contract, subtracted from the target in the fire test."""

MIN_COOLDOWN_MS: Final = 1000
"""Minimum re-arm cooldown a binary complement pair may configure."""

UNIT_WEIGHT: Final = Decimal(1)
"""The only leg weight a binary ``$1`` complement pair may configure."""


class ConfigError(Exception):
    """Raised when the arb config cannot be loaded or is malformed; the CLI exits 1."""


class ArbDefaults(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The ``[arb]`` section: detector defaults, overridable per pair."""

    edge: str = DEFAULT_EDGE
    cooldown_ms: str = DEFAULT_COOLDOWN_MS
    fee_buffer: str = DEFAULT_FEE_BUFFER


class PolymarketConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The ``[polymarket]`` section: ERC-1155 token ids to subscribe."""

    assets: list[str]


class HyperliquidConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The ``[hyperliquid]`` section: HIP-4 outcome encodings to subscribe."""

    coins: list[str]


class LegConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One pair leg: a subscribed venue instrument, its weight and optional display name."""

    venue: Venue
    asset: str
    weight: str
    name: str | None = None


class PairConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One ``[[pairs]]`` entry: legs plus the long condition, target and sizing inputs.

    ``edge`` and ``cooldown_ms`` fall back to the ``[arb]`` defaults when omitted.
    ``max_size`` is inert in the detector (documented for the execution stage).
    """

    id: int
    condition: Literal["long"]
    target: str
    min_size: str
    max_size: str
    legs: list[LegConfig]
    edge: str | None = None
    cooldown_ms: str | None = None


class ArbConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Root arb config: optional venue sections, detector defaults and arb pairs."""

    pairs: list[PairConfig]
    arb: ArbDefaults = msgspec.field(default_factory=ArbDefaults)
    polymarket: PolymarketConfig | None = None
    hyperliquid: HyperliquidConfig | None = None


class ResolvedLeg(msgspec.Struct, frozen=True):
    """A validated pair leg: venue instrument key, weight and optional display name.

    ``name`` is a presentation-layer label copied from the config; it defaults
    so older configs and directly constructed legs keep working.
    """

    venue: Venue
    asset_id: str
    weight: Decimal
    name: str | None = None


class ResolvedPair(msgspec.Struct, frozen=True):
    """A validated binary ``$1`` pair with ``[arb]`` defaults applied.

    ``fee_buffer`` is the per-contract fee reserve subtracted from the target in
    the detector's fire test; it defaults so a directly constructed pair keeps
    working.
    """

    id: int
    condition: Literal["long"]
    target: Decimal
    min_size: Decimal
    max_size: Decimal
    edge: Decimal
    cooldown_ms: int
    legs: tuple[ResolvedLeg, ...]
    fee_buffer: Decimal = Decimal(DEFAULT_FEE_BUFFER)


class ResolvedArb(msgspec.Struct, frozen=True):
    """Validated arb inputs: subscribed instrument lists and resolved pairs."""

    polymarket_assets: tuple[str, ...]
    hyperliquid_coins: tuple[str, ...]
    pairs: tuple[ResolvedPair, ...]


def leg_name_map(pairs: Sequence[ResolvedPair]) -> dict[tuple[str, str], str]:
    """Collect the display names carried by resolved pair legs.

    Args:
        pairs: Resolved pairs whose legs may carry an optional config name.

    Returns:
        A lookup keyed by venue and resolved asset id; legs without a name are
        absent, so callers fall back to their own asset preview.
    """
    return {
        (leg.venue, leg.asset_id): leg.name
        for pair in pairs
        for leg in pair.legs
        if leg.name is not None
    }


def load_config(path: Path) -> ArbConfig:
    """Read and decode the arb TOML config.

    Args:
        path: Path to the TOML file.

    Returns:
        The decoded config.

    Raises:
        ConfigError: If the file is unreadable, has a syntax error, an unknown
            key, a wrong-typed value or a missing required field.
    """
    try:
        text = path.read_text()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    try:
        return msgspec.toml.decode(text, type=ArbConfig)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from None


def _parse_decimal(raw: str, what: str) -> Decimal:
    """Parse a finite Decimal from a TOML string value.

    Args:
        raw: Raw TOML string value.
        what: Field description used in error messages, e.g. ``pair 1 target``.

    Returns:
        The parsed Decimal.

    Raises:
        ConfigError: If the value is not a decimal number or is not finite.
    """
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ConfigError(f"{what} must be a decimal number: {raw!r}") from None
    if not value.is_finite():
        raise ConfigError(f"{what} must be finite: {raw!r}")
    return value


def _parse_positive(raw: str, what: str) -> Decimal:
    """Parse a finite Decimal that must be greater than zero.

    Args:
        raw: Raw TOML string value.
        what: Field description used in error messages.

    Returns:
        The parsed Decimal.

    Raises:
        ConfigError: If the value is not a decimal, not finite or not > 0.
    """
    value = _parse_decimal(raw, what)
    if value <= 0:
        raise ConfigError(f"{what} must be > 0: {raw!r}")
    return value


def _parse_non_negative(raw: str, what: str) -> Decimal:
    """Parse a finite Decimal that must be zero or greater.

    Args:
        raw: Raw TOML string value.
        what: Field description used in error messages.

    Returns:
        The parsed Decimal.

    Raises:
        ConfigError: If the value is not a decimal, not finite or negative.
    """
    value = _parse_decimal(raw, what)
    if value < 0:
        raise ConfigError(f"{what} must be >= 0: {raw!r}")
    return value


def _parse_fee_buffer(raw: str, what: str) -> Decimal:
    """Parse a finite fee reserve strictly between zero and one.

    Args:
        raw: Raw TOML string value.
        what: Field description used in error messages.

    Returns:
        The parsed fee buffer.

    Raises:
        ConfigError: If the value is not a decimal, not finite, or outside
            ``(0, 1)``: a reserve of one would leave no reachable target and a
            negative reserve would plan a guaranteed loss.
    """
    value = _parse_decimal(raw, what)
    if value <= 0 or value >= 1:
        raise ConfigError(f"{what} must be > 0 and < 1: {raw!r}")
    return value


def _parse_cooldown(raw: str, what: str) -> int:
    """Parse a non-negative millisecond integer from a TOML string value.

    Args:
        raw: Raw TOML string value.
        what: Field description used in error messages.

    Returns:
        The parsed milliseconds.

    Raises:
        ConfigError: If the value is not an integer or is negative.
    """
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{what} must be an integer of milliseconds: {raw!r}") from None
    if value < 0:
        raise ConfigError(f"{what} must be >= 0: {raw!r}")
    return value


def _validate_assets(assets: list[str]) -> tuple[str, ...]:
    """Validate the Polymarket asset id list: non-empty, digit strings, deduped.

    Args:
        assets: Raw asset ids from the config.

    Returns:
        The deduped asset ids, first occurrence kept.

    Raises:
        ConfigError: If the list is empty or any id is not a non-empty digit string.
    """
    if not assets:
        raise ConfigError(
            "polymarket.assets must not be empty;"
            " omit the [polymarket] section for a Hyperliquid-only game"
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
    """Validate the Hyperliquid outcome encoding list: non-empty, normalized, deduped.

    Args:
        coins: Raw outcome encodings from the config, ``<encoding>`` or ``#<encoding>``.

    Returns:
        The deduped normalized coins (``#<encoding>``), first occurrence kept.

    Raises:
        ConfigError: If the list is empty or any encoding is not a non-negative integer.
    """
    if not coins:
        raise ConfigError(
            "hyperliquid.coins must not be empty;"
            " omit the [hyperliquid] section for a Polymarket-only game"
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


def _validate_leg(
    leg: LegConfig, pair_id: int, assets: frozenset[str], coins: frozenset[str]
) -> ResolvedLeg:
    """Validate one pair leg: venue instrument format, subscription and weight.

    Args:
        leg: Raw leg from the config.
        pair_id: Owning pair id, used in error messages.
        assets: Subscribed Polymarket asset ids.
        coins: Subscribed normalized Hyperliquid coins.

    Returns:
        The resolved leg with a normalized instrument key.

    Raises:
        ConfigError: If the asset is malformed for its venue, not subscribed
            on that venue, or the weight is not exactly one.
    """
    if leg.venue == "polymarket":
        if not (leg.asset.isascii() and leg.asset.isdigit()):
            raise ConfigError(
                f"pair {pair_id} polymarket leg asset must be a digit string: {leg.asset!r}"
            )
        if leg.asset not in assets:
            raise ConfigError(f"pair {pair_id} leg asset not in polymarket.assets: {leg.asset!r}")
        asset_id = leg.asset
    else:
        try:
            asset_id = normalize_coin(leg.asset)
        except ValueError as exc:
            raise ConfigError(f"pair {pair_id} hyperliquid leg: {exc}") from None
        if asset_id not in coins:
            raise ConfigError(f"pair {pair_id} leg coin not in hyperliquid.coins: {leg.asset!r}")
    weight = _parse_positive(leg.weight, f"pair {pair_id} leg {asset_id} weight")
    if weight != UNIT_WEIGHT:
        raise ConfigError(
            f"pair {pair_id} leg {asset_id} weight must be exactly {UNIT_WEIGHT}:"
            " arb_exec supports binary $1 pairs only, got"
            f" {leg.weight!r}"
        )
    return ResolvedLeg(venue=leg.venue, asset_id=asset_id, weight=weight, name=leg.name)


def _validate_pair(
    pair: PairConfig,
    default_edge: Decimal,
    default_cooldown_ms: int,
    default_fee_buffer: Decimal,
    assets: frozenset[str],
    coins: frozenset[str],
) -> ResolvedPair:
    """Validate one pair: leg count, duplicate legs, numbers and subscription.

    A pair must be a binary ``$1`` complement: ``target`` exactly one, ``edge``
    non-negative and below the target, every leg weight exactly one and a
    cooldown of at least one second.

    Args:
        pair: Raw pair from the config.
        default_edge: Validated ``[arb]`` edge, used when the pair omits ``edge``.
        default_cooldown_ms: Validated ``[arb]`` cooldown, used when the pair
            omits ``cooldown_ms``.
        default_fee_buffer: Validated ``[arb]`` fee reserve, copied onto the pair.
        assets: Subscribed Polymarket asset ids.
        coins: Subscribed normalized Hyperliquid coins.

    Returns:
        The resolved pair with defaults applied and Decimal math inputs.

    Raises:
        ConfigError: If the pair has fewer than two legs, duplicate
            ``(venue, asset)`` legs, a target other than one, an edge at or
            above the target, a cooldown below one second, a non-unit weight, a
            malformed or non-positive number, or a leg referencing an
            unsubscribed instrument.
    """
    if len(pair.legs) < 2:
        raise ConfigError(f"pair {pair.id} needs at least 2 legs, got {len(pair.legs)}")
    target = _parse_positive(pair.target, f"pair {pair.id} target")
    if target != UNIT_WEIGHT:
        raise ConfigError(
            f"pair {pair.id} target must be exactly {UNIT_WEIGHT}:"
            f" arb_exec supports binary $1 pairs only, got {target}"
        )
    min_size = _parse_positive(pair.min_size, f"pair {pair.id} min_size")
    max_size = _parse_positive(pair.max_size, f"pair {pair.id} max_size")
    edge = (
        _parse_non_negative(pair.edge, f"pair {pair.id} edge")
        if pair.edge is not None
        else default_edge
    )
    if edge >= target:
        raise ConfigError(f"pair {pair.id} edge must be < target: {edge} >= {target}")
    cooldown_ms = (
        _parse_cooldown(pair.cooldown_ms, f"pair {pair.id} cooldown_ms")
        if pair.cooldown_ms is not None
        else default_cooldown_ms
    )
    if cooldown_ms < MIN_COOLDOWN_MS:
        raise ConfigError(f"pair {pair.id} cooldown_ms must be >= {MIN_COOLDOWN_MS}: {cooldown_ms}")
    legs: list[ResolvedLeg] = []
    seen_legs: set[tuple[Venue, str]] = set()
    for leg in pair.legs:
        resolved = _validate_leg(leg, pair.id, assets, coins)
        key = (resolved.venue, resolved.asset_id)
        if key in seen_legs:
            raise ConfigError(
                f"pair {pair.id} has duplicate legs for {resolved.venue} {resolved.asset_id!r}"
            )
        seen_legs.add(key)
        legs.append(resolved)
    return ResolvedPair(
        id=pair.id,
        condition=pair.condition,
        target=target,
        min_size=min_size,
        max_size=max_size,
        edge=edge,
        cooldown_ms=cooldown_ms,
        legs=tuple(legs),
        fee_buffer=default_fee_buffer,
    )


def _validate_pairs(
    pairs: list[PairConfig],
    default_edge: Decimal,
    default_cooldown_ms: int,
    default_fee_buffer: Decimal,
    assets: frozenset[str],
    coins: frozenset[str],
) -> tuple[ResolvedPair, ...]:
    """Validate the pair list: non-empty, unique ids, then each pair in turn.

    Args:
        pairs: Raw ``[[pairs]]`` entries from the config.
        default_edge: Validated ``[arb]`` edge, used when a pair omits ``edge``.
        default_cooldown_ms: Validated ``[arb]`` cooldown, used when a pair
            omits ``cooldown_ms``.
        default_fee_buffer: Validated ``[arb]`` fee reserve, copied onto each pair.
        assets: Subscribed Polymarket asset ids.
        coins: Subscribed normalized Hyperliquid coins.

    Returns:
        Resolved pairs in config order.

    Raises:
        ConfigError: If the list is empty, a pair id repeats or any pair is
            malformed.
    """
    if not pairs:
        raise ConfigError("pairs must not be empty; declare at least one [[pairs]] entry")
    out: list[ResolvedPair] = []
    seen_ids: set[int] = set()
    for pair in pairs:
        if pair.id in seen_ids:
            raise ConfigError(f"duplicate pair id: {pair.id}")
        seen_ids.add(pair.id)
        out.append(
            _validate_pair(
                pair, default_edge, default_cooldown_ms, default_fee_buffer, assets, coins
            )
        )
    return tuple(out)


def _warn_limits(asset_count: int, coin_count: int) -> None:
    """Log the hard-coded subscription limit warnings; breaches never abort.

    Args:
        asset_count: Deduped Polymarket asset count.
        coin_count: Deduped Hyperliquid coin count.
    """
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


def resolve(config: ArbConfig) -> ResolvedArb:
    """Validate a loaded config and produce the resolved arb inputs.

    Args:
        config: The decoded TOML config.

    Returns:
        Deduped Polymarket asset ids, normalized Hyperliquid coins and
        resolved pairs with ``[arb]`` defaults applied.

    Raises:
        ConfigError: If no venue section is present, any venue list or pair is
            malformed, or a leg references an unsubscribed instrument.
    """
    if config.polymarket is None and config.hyperliquid is None:
        raise ConfigError("at least one venue section is required: [polymarket] or [hyperliquid]")
    assets = _validate_assets(config.polymarket.assets) if config.polymarket else ()
    coins = _validate_coins(config.hyperliquid.coins) if config.hyperliquid else ()
    _warn_limits(len(assets), len(coins))
    default_edge = _parse_non_negative(config.arb.edge, "arb.edge")
    default_cooldown_ms = _parse_cooldown(config.arb.cooldown_ms, "arb.cooldown_ms")
    default_fee_buffer = _parse_fee_buffer(config.arb.fee_buffer, "arb.fee_buffer")
    pairs = _validate_pairs(
        config.pairs,
        default_edge,
        default_cooldown_ms,
        default_fee_buffer,
        frozenset(assets),
        frozenset(coins),
    )
    return ResolvedArb(polymarket_assets=assets, hyperliquid_coins=coins, pairs=pairs)
