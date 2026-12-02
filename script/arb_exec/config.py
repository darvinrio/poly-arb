"""Strict configuration for the production arbitrage execution demo.

The execution command consumes a superset of the detector TOML.  Subscription
sections, detector defaults and pair declarations use the same shape as
``script.arb``; execution adds a finite notional target, a signal-age limit, the
balance-ledger refresh interval, per-attempt and per-run USDC notional caps, one
authoritative Polymarket metadata entry per configured asset, and an optional
``[risk]`` section for exposure safety.  The ``[arb]`` section also carries the
per-contract fee reserve subtracted from the detector target and from every
repair ceiling.

Decoding intentionally permits an empty pair list and empty metadata list.  The
operator-provided subscription seeds are therefore readable by the validator,
which then reports one actionable incomplete-config error instead of exposing a
low-level TOML missing-field error.  All cross-field checks happen in
:func:`resolve`, before any service or venue connection is constructed.

Resolved pairs are the detector's own ``ResolvedLeg``/``ResolvedPair`` structs:
the execution config is a strict superset of the detector config, so both the
shared ``ArbDetectService`` and the execution service consume one pair type
instead of a converted copy.
"""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final, Literal

import msgspec
from loguru import logger

from script.arb.config import ResolvedLeg, ResolvedPair
from script.ingest.config import HYPERLIQUID_WARN_SUBSCRIPTIONS, POLYMARKET_WARN_ASSETS
from src.common.models import Venue
from src.venues.hyperliquid.feed import normalize_coin
from src.venues.polymarket.signing import ROUNDING_BY_TICK

DEFAULT_EDGE: Final[str] = "0.01"
"""Default detector edge used when a pair omits ``edge``."""

DEFAULT_COOLDOWN_MS: Final[str] = "2000"
"""Default detector cooldown used when a pair omits ``cooldown_ms``."""

DEFAULT_LEG_NOTIONAL_TARGET: Final[str] = "2"
"""Default cheapest-leg notional target in USDC."""

DEFAULT_MAX_SIGNAL_AGE_MS: Final[str] = "1000"
"""Default maximum accepted signal age in milliseconds."""

DEFAULT_BALANCE_REFRESH_MS: Final[str] = "60000"
"""Default balance-ledger maintenance interval in milliseconds."""

DEFAULT_MAX_UNMATCHED_USDC: Final[str] = "20"
"""Default aggregate unmatched-exposure breaker threshold in USDC."""

DEFAULT_MAX_UNMATCHED_DUST_USDC: Final[str] = "0.10"
"""Default valued residual per pair a run writes off as dust instead of repairing."""

DEFAULT_MAX_PAIR_NOTIONAL: Final[str] = "25"
"""Default USDC cap on the sum of all leg notionals in one attempt."""

DEFAULT_MAX_RUN_NOTIONAL: Final[str] = "100"
"""Default USDC cap on all admitted entry and completion notionals in a run."""

DEFAULT_FEE_BUFFER: Final[str] = "0.02"
"""Default fee reserve per contract, subtracted from the target and repair ladder."""

DEFAULT_EXIT_MODE: Final[str] = "complete_else_unwind"
"""Default repair mode: complete the missing leg first, else sell the over-held one."""

DEFAULT_MAX_EXIT_SLIPPAGE: Final[str] = "0.05"
"""Default discount below the entry price an exit bid may accept."""

DEFAULT_EXIT_BOOK_MAX_AGE_MS: Final[str] = "1000"
"""Default age after which a cached book is too old to price an exit."""

DEFAULT_PENDING_RESOLVE_ATTEMPTS: Final[str] = "3"
"""Default number of order-status reads spent resolving an unresolved leg."""

DEFAULT_PENDING_RESOLVE_INTERVAL_MS: Final[str] = "250"
"""Default spacing between order-status reads for one unresolved leg."""

DEFAULT_REPAIR_COSTS: Final[tuple[str, ...]] = ("0.98", "0.99", "1.00")
"""Default repair ladder: one completion ceiling per attempt, ending at break-even."""

DEFAULT_REPAIR_INTERVAL_MS: Final[str] = "2000"
"""Default spacing between persistent repair passes for a latched pair."""

DEFAULT_UNRESOLVED_GRACE_MS: Final[str] = "5000"
"""Default age a missing order record must reach before a hold may be cleared."""

DEFAULT_CANCEL_STUCK_FAK: Final[bool] = True
"""Default: cancel an immediate-or-cancel order its venue still reports as live."""

DEFAULT_LIFECYCLE_EVENTS: Final[bool] = True
"""Default: record the audit-only execution lifecycle event stream."""

ExitMode = Literal["complete_else_unwind", "unwind"]
"""How an unmatched residual is repaired; v1 only sells the over-held leg."""

MIN_LEG_NOTIONAL_TARGET: Final[Decimal] = Decimal("1")
"""Operator-confirmed minimum cheapest-leg notional in USDC."""

MIN_COOLDOWN_MS: Final[int] = 1000
"""Minimum re-arm cooldown a binary complement pair may configure."""

UNIT_WEIGHT: Final[Decimal] = Decimal(1)
"""The only leg weight a binary ``$1`` complement pair may configure."""

MAX_REPAIR_COST: Final[Decimal] = Decimal(1)
"""Highest repair ceiling a pair may configure before the fee buffer is applied."""

_UINT256_MAX: Final[int] = (1 << 256) - 1
"""Largest valid decimal ERC-1155 position id."""


class ConfigError(Exception):
    """Raised when the arb execution config cannot be loaded or is invalid."""


class ExecutionConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Strict fields from the optional ``[execution]`` section."""

    leg_notional_target: str = DEFAULT_LEG_NOTIONAL_TARGET
    max_signal_age_ms: str = DEFAULT_MAX_SIGNAL_AGE_MS
    balance_refresh_ms: str = DEFAULT_BALANCE_REFRESH_MS
    max_pair_notional: str = DEFAULT_MAX_PAIR_NOTIONAL
    max_run_notional: str = DEFAULT_MAX_RUN_NOTIONAL
    lifecycle_events: bool = DEFAULT_LIFECYCLE_EVENTS


class ArbDefaults(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Detector defaults from the optional ``[arb]`` section."""

    edge: str = DEFAULT_EDGE
    cooldown_ms: str = DEFAULT_COOLDOWN_MS
    fee_buffer: str = DEFAULT_FEE_BUFFER


class RiskConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Strict fields from the optional ``[risk]`` section."""

    max_unmatched_usdc: str = DEFAULT_MAX_UNMATCHED_USDC
    max_unmatched_dust_usdc: str = DEFAULT_MAX_UNMATCHED_DUST_USDC
    exit_mode: str = DEFAULT_EXIT_MODE
    max_exit_slippage: str = DEFAULT_MAX_EXIT_SLIPPAGE
    exit_book_max_age_ms: str = DEFAULT_EXIT_BOOK_MAX_AGE_MS
    pending_resolve_attempts: str = DEFAULT_PENDING_RESOLVE_ATTEMPTS
    pending_resolve_interval_ms: str = DEFAULT_PENDING_RESOLVE_INTERVAL_MS
    repair_costs: list[str] = msgspec.field(default_factory=lambda: list(DEFAULT_REPAIR_COSTS))
    repair_interval_ms: str = DEFAULT_REPAIR_INTERVAL_MS
    unresolved_grace_ms: str = DEFAULT_UNRESOLVED_GRACE_MS
    cancel_stuck_fak: bool = DEFAULT_CANCEL_STUCK_FAK


class PolymarketMarketConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One fixed Polymarket tick-size and neg-risk metadata entry."""

    asset: str
    tick_size: str
    neg_risk: bool


class PolymarketConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Polymarket subscriptions and authoritative per-asset execution metadata."""

    assets: list[str]
    markets: list[PolymarketMarketConfig] = msgspec.field(default_factory=list)


class HyperliquidConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Hyperliquid outcome coins used by the execution demo."""

    coins: list[str]


class LegConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One configured pair leg, its detector weight and optional display name."""

    venue: Venue
    asset: str
    weight: str
    name: str | None = None


class PairConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One ``[[pairs]]`` declaration before cross-field resolution."""

    id: int
    condition: Literal["long"]
    target: str
    min_size: str
    max_size: str
    legs: list[LegConfig]
    edge: str | None = None
    cooldown_ms: str | None = None


class ArbExecConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Decoded arb-execution TOML before cross-field validation."""

    pairs: list[PairConfig] = msgspec.field(default_factory=list)
    execution: ExecutionConfig = msgspec.field(default_factory=ExecutionConfig)
    arb: ArbDefaults = msgspec.field(default_factory=ArbDefaults)
    risk: RiskConfig = msgspec.field(default_factory=RiskConfig)
    polymarket: PolymarketConfig | None = None
    hyperliquid: HyperliquidConfig | None = None


class ResolvedExecution(msgspec.Struct, frozen=True):
    """Validated execution limits, sizing target and ledger refresh interval.

    ``max_pair_notional`` caps one attempt's total leg notional and
    ``max_run_notional`` caps the run's admitted entry/completion notional; they
    default so a directly constructed planner input keeps working.
    """

    leg_notional_target: Decimal
    max_signal_age_ms: int
    balance_refresh_ms: int
    max_pair_notional: Decimal = Decimal(DEFAULT_MAX_PAIR_NOTIONAL)
    max_run_notional: Decimal = Decimal(DEFAULT_MAX_RUN_NOTIONAL)
    lifecycle_events: bool = DEFAULT_LIFECYCLE_EVENTS


class ResolvedRisk(msgspec.Struct, frozen=True):
    """Validated exposure-safety limits.

    The defaults match the TOML defaults so a directly constructed service or a
    test can override one limit without repeating the rest. ``repair_costs`` is
    the effective ladder after every configured rung is capped at
    ``1 - fee_buffer``; ``fee_buffer`` is the fee reserve that produced it.
    """

    max_unmatched_usdc: Decimal = Decimal(DEFAULT_MAX_UNMATCHED_USDC)
    max_unmatched_dust_usdc: Decimal = Decimal(DEFAULT_MAX_UNMATCHED_DUST_USDC)
    exit_mode: ExitMode = DEFAULT_EXIT_MODE
    max_exit_slippage: Decimal = Decimal(DEFAULT_MAX_EXIT_SLIPPAGE)
    exit_book_max_age_ms: int = int(DEFAULT_EXIT_BOOK_MAX_AGE_MS)
    pending_resolve_attempts: int = int(DEFAULT_PENDING_RESOLVE_ATTEMPTS)
    pending_resolve_interval_ms: int = int(DEFAULT_PENDING_RESOLVE_INTERVAL_MS)
    repair_costs: tuple[Decimal, ...] = tuple(Decimal(cost) for cost in DEFAULT_REPAIR_COSTS)
    repair_interval_ms: int = int(DEFAULT_REPAIR_INTERVAL_MS)
    unresolved_grace_ms: int = int(DEFAULT_UNRESOLVED_GRACE_MS)
    cancel_stuck_fak: bool = DEFAULT_CANCEL_STUCK_FAK
    fee_buffer: Decimal = Decimal(DEFAULT_FEE_BUFFER)


class ResolvedPolymarketMarket(msgspec.Struct, frozen=True):
    """Validated authoritative metadata for one normalized PM asset id."""

    asset_id: str
    tick_size: Decimal
    neg_risk: bool


class ResolvedArbExec(msgspec.Struct, frozen=True):
    """Complete, validated inputs for the execution command."""

    execution: ResolvedExecution
    polymarket_assets: tuple[str, ...]
    polymarket_metadata: dict[str, ResolvedPolymarketMarket]
    hyperliquid_coins: tuple[str, ...]
    pairs: tuple[ResolvedPair, ...]
    risk: ResolvedRisk

    @property
    def polymarket_markets(self) -> tuple[ResolvedPolymarketMarket, ...]:
        """Return metadata values in configured asset order."""
        return tuple(self.polymarket_metadata.values())


def load_config(path: Path) -> ArbExecConfig:
    """Read and strictly decode an arb-execution TOML file.

    Args:
        path: Path to the TOML file.

    Returns:
        The decoded configuration, before cross-field validation.

    Raises:
        ConfigError: If the file cannot be read, contains invalid TOML, has an
            unknown key, or contains a value of the wrong type.
    """
    try:
        text = path.read_text()
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    try:
        return msgspec.toml.decode(text, type=ArbExecConfig)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from None


def _parse_decimal(raw: str, what: str) -> Decimal:
    """Parse a finite decimal from a TOML string.

    Args:
        raw: Raw TOML string.
        what: Field description used in the error message.

    Returns:
        The parsed finite Decimal.

    Raises:
        ConfigError: If the value is not a finite decimal.
    """
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ConfigError(f"{what} must be a decimal number: {raw!r}") from None
    if not value.is_finite():
        raise ConfigError(f"{what} must be finite: {raw!r}")
    return value


def _parse_positive(raw: str, what: str) -> Decimal:
    """Parse a finite, strictly positive decimal.

    Args:
        raw: Raw TOML string.
        what: Field description used in the error message.

    Returns:
        The parsed positive Decimal.

    Raises:
        ConfigError: If the value is malformed or not greater than zero.
    """
    value = _parse_decimal(raw, what)
    if value <= 0:
        raise ConfigError(f"{what} must be > 0: {raw!r}")
    return value


def _parse_non_negative(raw: str, what: str) -> Decimal:
    """Parse a finite decimal that may be zero.

    Args:
        raw: Raw TOML string.
        what: Field description used in the error message.

    Returns:
        The parsed non-negative Decimal.

    Raises:
        ConfigError: If the value is malformed or negative.
    """
    value = _parse_decimal(raw, what)
    if value < 0:
        raise ConfigError(f"{what} must be >= 0: {raw!r}")
    return value


def _parse_fee_buffer(raw: str, what: str) -> Decimal:
    """Parse a finite fee reserve strictly between zero and one.

    Args:
        raw: Raw TOML string.
        what: Field description used in the error message.

    Returns:
        The parsed fee buffer.

    Raises:
        ConfigError: If the value is malformed or outside ``(0, 1)``.
    """
    value = _parse_decimal(raw, what)
    if value <= 0 or value >= 1:
        raise ConfigError(f"{what} must be > 0 and < 1: {raw!r}")
    return value


def _parse_integer(raw: str, what: str) -> int:
    """Parse a non-negative integer from a TOML string.

    Args:
        raw: Raw TOML string.
        what: Field description used in the error message.

    Returns:
        The parsed non-negative integer.

    Raises:
        ConfigError: If the value is not an integer or is negative.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be a non-negative integer: {raw!r}") from None
    if value < 0:
        raise ConfigError(f"{what} must be >= 0: {raw!r}")
    return value


def _parse_repair_costs(values: list[str], what: str) -> tuple[Decimal, ...]:
    """Parse the ordered repair ladder into strictly valid ceilings.

    The ladder's length is the number of repair attempts a pair receives, so it
    may not be empty, and an entry below its predecessor would make a later
    attempt stricter than an earlier one — a misconfiguration, not a ladder. A
    ceiling above ``1`` would plan a completion above the binary payout, so it
    is rejected here rather than silently capped.

    Args:
        values: Raw TOML decimal strings, in attempt order.
        what: Field description used in the error message.

    Returns:
        The parsed ceilings in attempt order.

    Raises:
        ConfigError: If the array is empty, an entry is not a finite positive
            decimal, an entry is above one, or an entry is below its
            predecessor.
    """
    if not values:
        raise ConfigError(f"{what} must be a non-empty array of decimal strings")
    costs: list[Decimal] = []
    for index, raw in enumerate(values):
        cost = _parse_positive(raw, f"{what}[{index}]")
        if cost > MAX_REPAIR_COST:
            raise ConfigError(f"{what}[{index}] must be <= {MAX_REPAIR_COST}: {raw!r}")
        if costs and cost < costs[-1]:
            raise ConfigError(
                f"{what} must be non-decreasing: {what}[{index}] = {raw!r} is below {costs[-1]}"
            )
        costs.append(cost)
    return tuple(costs)


def _normalize_asset_id(raw: str) -> str:
    """Validate and canonicalize a decimal Polymarket asset id.

    Args:
        raw: Candidate asset id.

    Returns:
        The canonical decimal id without leading zeroes.

    Raises:
        ConfigError: If the id is not an unsigned decimal uint256 string.
    """
    if not raw.isascii() or not raw.isdigit():
        raise ConfigError(f"polymarket asset id must be a non-empty digit string: {raw!r}")
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"polymarket asset id is not a valid uint256: {raw!r}") from None
    if value > _UINT256_MAX:
        raise ConfigError(f"polymarket asset id exceeds uint256: {raw!r}")
    return str(value)


def _validate_assets(assets: list[str]) -> tuple[str, ...]:
    """Validate, canonicalize and deduplicate the PM subscription list.

    Args:
        assets: Raw PM asset ids.

    Returns:
        Canonical asset ids in first-occurrence order.

    Raises:
        ConfigError: If the list is empty or an id is malformed.
    """
    if not assets:
        raise ConfigError(
            "polymarket.assets must not be empty;"
            " omit the [polymarket] section for a Hyperliquid-only game"
        )
    out: list[str] = []
    seen: set[str] = set()
    for raw in assets:
        asset = _normalize_asset_id(raw)
        if asset in seen:
            logger.warning("duplicate polymarket asset ignored (keeping first): {}", asset)
            continue
        seen.add(asset)
        out.append(asset)
    return tuple(out)


def _validate_coins(coins: list[str]) -> tuple[str, ...]:
    """Validate, normalize and deduplicate the HL subscription list.

    Args:
        coins: Raw outcome encodings, with or without a leading ``#``.

    Returns:
        Normalized ``#<encoding>`` coins in first-occurrence order.

    Raises:
        ConfigError: If the list is empty or an encoding is malformed.
    """
    if not coins:
        raise ConfigError(
            "hyperliquid.coins must not be empty;"
            " omit the [hyperliquid] section for a Polymarket-only game"
        )
    out: list[str] = []
    seen: set[str] = set()
    for raw in coins:
        try:
            coin = normalize_coin(raw)
        except ValueError as exc:
            raise ConfigError(f"hyperliquid coin: {exc}") from None
        if coin in seen:
            logger.warning("duplicate hyperliquid coin ignored (keeping first): {}", coin)
            continue
        seen.add(coin)
        out.append(coin)
    return tuple(out)


def _parse_tick_size(raw: str, asset_id: str) -> Decimal:
    """Parse and validate one supported Polymarket tick size.

    Args:
        raw: Raw tick-size string.
        asset_id: Owning asset id for the error message.

    Returns:
        The parsed tick size.

    Raises:
        ConfigError: If the value is not a positive supported tick.
    """
    tick_size = _parse_positive(raw, f"polymarket market {asset_id} tick_size")
    if tick_size not in ROUNDING_BY_TICK:
        supported = ", ".join(str(value) for value in ROUNDING_BY_TICK)
        raise ConfigError(
            f"polymarket market {asset_id} tick_size is unsupported: {tick_size};"
            f" supported values are {supported}"
        )
    return tick_size


def _validate_markets(
    markets: list[PolymarketMarketConfig], assets: tuple[str, ...]
) -> dict[str, ResolvedPolymarketMarket]:
    """Validate the complete PM metadata map and return it in asset order.

    Args:
        markets: Raw metadata entries.
        assets: Canonical configured PM asset ids.

    Returns:
        A one-entry-per-asset metadata map.

    Raises:
        ConfigError: If an entry is malformed, duplicated, unconfigured, or an
            asset has no metadata entry.
    """
    if not assets:
        if markets:
            raise ConfigError("polymarket.markets is present without polymarket.assets")
        return {}

    metadata: dict[str, ResolvedPolymarketMarket] = {}
    for market in markets:
        asset_id = _normalize_asset_id(market.asset)
        if asset_id not in assets:
            raise ConfigError(f"polymarket market asset is not in polymarket.assets: {asset_id}")
        if asset_id in metadata:
            raise ConfigError(f"duplicate or conflicting polymarket metadata for asset: {asset_id}")
        if not isinstance(market.neg_risk, bool):
            raise ConfigError(
                f"polymarket market {asset_id} neg_risk must be a bool: {market.neg_risk!r}"
            )
        metadata[asset_id] = ResolvedPolymarketMarket(
            asset_id=asset_id,
            tick_size=_parse_tick_size(market.tick_size, asset_id),
            neg_risk=market.neg_risk,
        )

    missing = tuple(asset for asset in assets if asset not in metadata)
    if missing:
        missing_text = ", ".join(missing)
        raise ConfigError(
            "incomplete arb_exec config: missing [[polymarket.markets]] metadata for "
            f"{len(missing)} asset(s): {missing_text}"
        )
    return {asset: metadata[asset] for asset in assets}


def _validate_leg(
    leg: LegConfig, pair_id: int, assets: frozenset[str], coins: frozenset[str]
) -> ResolvedLeg:
    """Validate one pair leg and resolve its venue-native id.

    Args:
        leg: Raw leg configuration.
        pair_id: Owning pair id used in errors.
        assets: Subscribed canonical PM assets.
        coins: Subscribed normalized HL coins.

    Returns:
        The resolved leg.

    Raises:
        ConfigError: If the leg id is malformed, unsubscribed or weighted
            other than exactly one.
    """
    if leg.venue == "polymarket":
        asset_id = _normalize_asset_id(leg.asset)
        if asset_id not in assets:
            raise ConfigError(f"pair {pair_id} leg asset not in polymarket.assets: {asset_id}")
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
            f" arb_exec supports binary $1 pairs only, got {leg.weight!r}"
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
    """Validate one pair's numeric fields, legs and detector defaults.

    A pair must be a binary ``$1`` complement: ``target`` exactly one, ``edge``
    non-negative and below the target, every leg weight exactly one and a
    cooldown of at least one second.

    Args:
        pair: Raw pair configuration.
        default_edge: Validated ``[arb]`` default edge.
        default_cooldown_ms: Validated ``[arb]`` default cooldown.
        default_fee_buffer: Validated ``[arb]`` fee reserve, copied onto the pair.
        assets: Subscribed canonical PM assets.
        coins: Subscribed normalized HL coins.

    Returns:
        The resolved pair.

    Raises:
        ConfigError: If the pair shape or any value is invalid.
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
    if min_size > max_size:
        raise ConfigError(f"pair {pair.id} min_size must be <= max_size: {min_size} > {max_size}")
    edge = (
        _parse_non_negative(pair.edge, f"pair {pair.id} edge")
        if pair.edge is not None
        else default_edge
    )
    if edge >= target:
        raise ConfigError(f"pair {pair.id} edge must be < target: {edge} >= {target}")
    cooldown_ms = (
        _parse_integer(pair.cooldown_ms, f"pair {pair.id} cooldown_ms")
        if pair.cooldown_ms is not None
        else default_cooldown_ms
    )
    if cooldown_ms < MIN_COOLDOWN_MS:
        raise ConfigError(f"pair {pair.id} cooldown_ms must be >= {MIN_COOLDOWN_MS}: {cooldown_ms}")
    legs: list[ResolvedLeg] = []
    seen: set[tuple[Venue, str]] = set()
    for leg in pair.legs:
        resolved = _validate_leg(leg, pair.id, assets, coins)
        key = (resolved.venue, resolved.asset_id)
        if key in seen:
            raise ConfigError(
                f"pair {pair.id} has duplicate legs for {resolved.venue} {resolved.asset_id!r}"
            )
        seen.add(key)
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
    """Validate pair ids and every pair in config order.

    Args:
        pairs: Raw pair declarations.
        default_edge: Validated ``[arb]`` default edge.
        default_cooldown_ms: Validated ``[arb]`` default cooldown.
        default_fee_buffer: Validated ``[arb]`` fee reserve, copied onto each pair.
        assets: Subscribed canonical PM assets.
        coins: Subscribed normalized HL coins.

    Returns:
        Resolved pairs in config order.

    Raises:
        ConfigError: If a pair id repeats or a pair is invalid.
    """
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


def _resolve_execution(config: ExecutionConfig) -> ResolvedExecution:
    """Validate the execution section and convert its strings.

    Args:
        config: Decoded execution section.

    Returns:
        Resolved target, age, balance-refresh and notional-cap values.

    Raises:
        ConfigError: If any execution value is outside its contract, the
            per-attempt cap exceeds the per-run cap, or the lifecycle switch is
            not a bool.
    """
    target = _parse_decimal(config.leg_notional_target, "execution.leg_notional_target")
    if target < MIN_LEG_NOTIONAL_TARGET:
        raise ConfigError(
            "execution.leg_notional_target must be finite and >= 1 USDC: "
            f"{config.leg_notional_target!r}"
        )
    age = _parse_integer(config.max_signal_age_ms, "execution.max_signal_age_ms")
    refresh_ms = _parse_integer(config.balance_refresh_ms, "execution.balance_refresh_ms")
    if refresh_ms <= 0:
        raise ConfigError(
            f"execution.balance_refresh_ms must be > 0: {config.balance_refresh_ms!r}"
        )
    max_pair_notional = _parse_positive(config.max_pair_notional, "execution.max_pair_notional")
    max_run_notional = _parse_positive(config.max_run_notional, "execution.max_run_notional")
    if max_pair_notional > max_run_notional:
        raise ConfigError(
            "execution.max_pair_notional must be <= execution.max_run_notional:"
            f" {max_pair_notional} > {max_run_notional}"
        )
    if not isinstance(config.lifecycle_events, bool):
        raise ConfigError(f"execution.lifecycle_events must be a bool: {config.lifecycle_events!r}")
    return ResolvedExecution(
        leg_notional_target=target,
        max_signal_age_ms=age,
        balance_refresh_ms=refresh_ms,
        max_pair_notional=max_pair_notional,
        max_run_notional=max_run_notional,
        lifecycle_events=config.lifecycle_events,
    )


def _resolve_risk(config: RiskConfig, fee_buffer: Decimal) -> ResolvedRisk:
    """Validate the risk section and convert its strings.

    Every configured repair rung is kept in order but capped at
    ``1 - fee_buffer`` so no attempt deliberately completes above a fee-adjusted
    break-even.

    Args:
        config: Decoded risk section.
        fee_buffer: Validated ``[arb]`` fee reserve per contract.

    Returns:
        The resolved exposure-safety limits with the capped repair ladder.

    Raises:
        ConfigError: If the breaker threshold is not strictly positive, the dust
            tolerance is not below the breaker, the exit mode is unknown, the
            slippage is outside ``[0, 1)``, the book age limit, the resolve
            cadence or the unresolved grace is not a positive integer, or the
            repair ladder is empty, above one, or not non-decreasing.
    """
    threshold = _parse_positive(config.max_unmatched_usdc, "risk.max_unmatched_usdc")
    dust = _parse_non_negative(config.max_unmatched_dust_usdc, "risk.max_unmatched_dust_usdc")
    if dust >= threshold:
        raise ConfigError(
            f"risk.max_unmatched_dust_usdc must be < risk.max_unmatched_usdc: {dust} >= {threshold}"
        )
    if config.exit_mode not in ("complete_else_unwind", "unwind"):
        raise ConfigError(
            f"risk.exit_mode must be 'complete_else_unwind' or 'unwind': {config.exit_mode!r}"
        )
    slippage = _parse_non_negative(config.max_exit_slippage, "risk.max_exit_slippage")
    if slippage >= 1:
        raise ConfigError(f"risk.max_exit_slippage must be < 1: {config.max_exit_slippage!r}")
    age = _parse_integer(config.exit_book_max_age_ms, "risk.exit_book_max_age_ms")
    if age <= 0:
        raise ConfigError(f"risk.exit_book_max_age_ms must be > 0: {config.exit_book_max_age_ms!r}")
    resolve_attempts = _parse_integer(
        config.pending_resolve_attempts, "risk.pending_resolve_attempts"
    )
    if resolve_attempts <= 0:
        raise ConfigError(
            f"risk.pending_resolve_attempts must be > 0: {config.pending_resolve_attempts!r}"
        )
    resolve_interval_ms = _parse_integer(
        config.pending_resolve_interval_ms, "risk.pending_resolve_interval_ms"
    )
    if resolve_interval_ms <= 0:
        raise ConfigError(
            f"risk.pending_resolve_interval_ms must be > 0: {config.pending_resolve_interval_ms!r}"
        )
    exit_mode: ExitMode = "unwind" if config.exit_mode == "unwind" else "complete_else_unwind"
    ceiling = MAX_REPAIR_COST - fee_buffer
    repair_costs = tuple(
        min(cost, ceiling) for cost in _parse_repair_costs(config.repair_costs, "risk.repair_costs")
    )
    repair_interval_ms = _parse_integer(config.repair_interval_ms, "risk.repair_interval_ms")
    if repair_interval_ms <= 0:
        raise ConfigError(f"risk.repair_interval_ms must be > 0: {config.repair_interval_ms!r}")
    unresolved_grace_ms = _parse_integer(config.unresolved_grace_ms, "risk.unresolved_grace_ms")
    if unresolved_grace_ms <= 0:
        raise ConfigError(f"risk.unresolved_grace_ms must be > 0: {config.unresolved_grace_ms!r}")
    if not isinstance(config.cancel_stuck_fak, bool):
        raise ConfigError(f"risk.cancel_stuck_fak must be a bool: {config.cancel_stuck_fak!r}")
    return ResolvedRisk(
        max_unmatched_usdc=threshold,
        max_unmatched_dust_usdc=dust,
        exit_mode=exit_mode,
        max_exit_slippage=slippage,
        exit_book_max_age_ms=age,
        pending_resolve_attempts=resolve_attempts,
        pending_resolve_interval_ms=resolve_interval_ms,
        repair_costs=repair_costs,
        repair_interval_ms=repair_interval_ms,
        unresolved_grace_ms=unresolved_grace_ms,
        cancel_stuck_fak=config.cancel_stuck_fak,
        fee_buffer=fee_buffer,
    )


def _warn_limits(asset_count: int, coin_count: int) -> None:
    """Log non-fatal subscription sanity warnings.

    Args:
        asset_count: Deduplicated PM asset count.
        coin_count: Deduplicated HL coin count.
    """
    if asset_count > POLYMARKET_WARN_ASSETS:
        logger.warning(
            "polymarket: {} assets > {} — single-subscription sanity cap; heads-up only",
            asset_count,
            POLYMARKET_WARN_ASSETS,
        )
    subscriptions = 2 * coin_count
    if subscriptions > HYPERLIQUID_WARN_SUBSCRIPTIONS:
        logger.warning(
            "hyperliquid: {} coins x 2 subs = {} ws subscriptions > {} per IP",
            coin_count,
            subscriptions,
            HYPERLIQUID_WARN_SUBSCRIPTIONS,
        )


def _incomplete_message(config: ArbExecConfig) -> str:
    """Build an actionable error for a readable but non-executable seed.

    Args:
        config: Decoded configuration.

    Returns:
        A concise message listing missing pair and metadata sections.
    """
    details = ["declare at least one [[pairs]] entry"]
    if config.polymarket is not None and len(config.polymarket.markets) < len(
        config.polymarket.assets
    ):
        details.append(
            f"add [[polymarket.markets]] metadata for all {len(config.polymarket.assets)} "
            "configured Polymarket asset(s)"
        )
    return "incomplete arb_exec config: " + "; ".join(details)


def resolve(config: ArbExecConfig) -> ResolvedArbExec:
    """Validate decoded inputs and produce normalized execution configuration.

    Args:
        config: Decoded TOML configuration.

    Returns:
        Validated execution settings, subscriptions, metadata and pairs.

    Raises:
        ConfigError: If the config is incomplete or any value fails validation.
    """
    if config.polymarket is None and config.hyperliquid is None:
        raise ConfigError("at least one venue section is required: [polymarket] or [hyperliquid]")

    assets = _validate_assets(config.polymarket.assets) if config.polymarket is not None else ()
    coins = _validate_coins(config.hyperliquid.coins) if config.hyperliquid is not None else ()
    _warn_limits(len(assets), len(coins))
    execution = _resolve_execution(config.execution)
    fee_buffer = _parse_fee_buffer(config.arb.fee_buffer, "arb.fee_buffer")
    risk = _resolve_risk(config.risk, fee_buffer)

    if not config.pairs:
        raise ConfigError(_incomplete_message(config))

    default_edge = _parse_non_negative(config.arb.edge, "arb.edge")
    default_cooldown_ms = _parse_integer(config.arb.cooldown_ms, "arb.cooldown_ms")
    metadata = _validate_markets(
        config.polymarket.markets if config.polymarket is not None else [], assets
    )
    pairs = _validate_pairs(
        config.pairs,
        default_edge,
        default_cooldown_ms,
        fee_buffer,
        frozenset(assets),
        frozenset(coins),
    )
    return ResolvedArbExec(
        execution=execution,
        polymarket_assets=assets,
        polymarket_metadata=metadata,
        hyperliquid_coins=coins,
        pairs=pairs,
        risk=risk,
    )
