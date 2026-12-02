"""Offline match-card to ``script.arb_exec`` TOML rendering.

The builder is deterministic and network-free: it reads one or more reviewed
match cards, emits the proven ``eng_v_esp`` combination set and renders a
complete, commented ``arb_exec`` TOML. Every complete fixture produces twelve
pairs — for each of ``home_win``/``draw``/``away_win`` a cross-venue
Polymarket-YES/Hyperliquid-NO, a cross-venue Hyperliquid-YES/Polymarket-NO and
both same-venue YES/NO pairs. A Polymarket-only card produces the three
same-venue Polymarket pairs. The ``[risk]`` block states the spec 015 exposure
brake defaults explicitly instead of leaving the generated file to inherit
them.

Pair ids are assigned sequentially in card order and then outcome order, and the
output contains no timestamps or other run state, so rebuilding the same cards
is byte-identical. The written file is validated with the real
``script.arb_exec.config`` loader before the build is reported as successful.
"""

from pathlib import Path
from typing import Final

import msgspec
from loguru import logger

from script.arb_config.gamma import event_url, metadata_url
from script.arb_config.models import (
    OUTCOME_KEYS,
    OUTCOME_LABELS,
    CardError,
    CardOutcome,
    MatchCard,
    decode_card,
)
from script.arb_exec.config import (
    DEFAULT_CANCEL_STUCK_FAK,
    DEFAULT_EXIT_BOOK_MAX_AGE_MS,
    DEFAULT_EXIT_MODE,
    DEFAULT_FEE_BUFFER,
    DEFAULT_LIFECYCLE_EVENTS,
    DEFAULT_MAX_EXIT_SLIPPAGE,
    DEFAULT_MAX_PAIR_NOTIONAL,
    DEFAULT_MAX_RUN_NOTIONAL,
    DEFAULT_MAX_UNMATCHED_DUST_USDC,
    DEFAULT_MAX_UNMATCHED_USDC,
    DEFAULT_PENDING_RESOLVE_ATTEMPTS,
    DEFAULT_PENDING_RESOLVE_INTERVAL_MS,
    DEFAULT_REPAIR_COSTS,
    DEFAULT_REPAIR_INTERVAL_MS,
    DEFAULT_UNRESOLVED_GRACE_MS,
    ConfigError,
    ResolvedArbExec,
    load_config,
    resolve,
)

DEFAULT_TARGET: Final[str] = "1.0"
"""Default pair target written into a generated config."""

DEFAULT_MIN_SIZE: Final[str] = "4"
"""Default pair minimum size."""

DEFAULT_MAX_SIZE: Final[str] = "500"
"""Default pair maximum size."""

DEFAULT_PAIR_EDGE: Final[str] = "0.02"
"""Default per-pair edge, matching the proven ``eng_v_esp`` pairs."""

DEFAULT_PAIR_COOLDOWN_MS: Final[str] = "5000"
"""Default per-pair cooldown in milliseconds."""

DEFAULT_ARB_EDGE: Final[str] = "0.01"
"""Default ``[arb]`` edge used by pairs that omit one."""

DEFAULT_ARB_COOLDOWN_MS: Final[str] = "2000"
"""Default ``[arb]`` cooldown used by pairs that omit one."""

DEFAULT_LEG_NOTIONAL_TARGET: Final[str] = "2"
"""Default cheapest-leg notional target in USDC."""

DEFAULT_MAX_SIGNAL_AGE_MS: Final[str] = "1000"
"""Default maximum accepted signal age in milliseconds."""

DEFAULT_BALANCE_REFRESH_MS: Final[str] = "60000"
"""Default balance-ledger refresh interval in milliseconds."""

SIDES: Final[tuple[str, str]] = ("yes", "no")
"""Token sides in display order."""

_INDENT: Final[str] = "    "
"""Indentation for array members and inline pair legs."""


class BuildError(Exception):
    """Raised when a generated config cannot be written or does not resolve."""


class BuildOptions(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Numeric defaults written into a generated ``arb_exec`` TOML."""

    target: str = DEFAULT_TARGET
    min_size: str = DEFAULT_MIN_SIZE
    max_size: str = DEFAULT_MAX_SIZE
    edge: str = DEFAULT_PAIR_EDGE
    cooldown_ms: str = DEFAULT_PAIR_COOLDOWN_MS
    arb_edge: str = DEFAULT_ARB_EDGE
    arb_cooldown_ms: str = DEFAULT_ARB_COOLDOWN_MS
    leg_notional_target: str = DEFAULT_LEG_NOTIONAL_TARGET
    max_signal_age_ms: str = DEFAULT_MAX_SIGNAL_AGE_MS
    balance_refresh_ms: str = DEFAULT_BALANCE_REFRESH_MS


class Leg(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One generated pair leg with its frozen outcome name."""

    venue: str
    asset: str
    name: str | None = None


class PairPlan(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One generated pair before its sequential id is assigned."""

    outcome: str
    description: str
    legs: tuple[Leg, ...]


def _leg(venue: str, asset: str, name: str) -> Leg:
    """Build one leg with its frozen outcome name.

    Args:
        venue: ``"polymarket"`` or ``"hyperliquid"``.
        asset: Venue-native asset id or coin.
        name: Human-facing outcome and side, e.g. ``"DRAW NO"``.

    Returns:
        The leg.
    """
    return Leg(venue=venue, asset=asset, name=name)


def _cross_venue(outcome: str, label: str, yes: Leg, no: Leg) -> PairPlan:
    """Build one cross-venue YES/NO pair plan.

    Args:
        outcome: Outcome key.
        label: Human-facing outcome label.
        yes: The YES leg.
        no: The NO leg.

    Returns:
        The pair plan.
    """
    return PairPlan(
        outcome=outcome,
        description=f"Cross-venue long: buy {label} YES on {yes.venue.title()} and NO on"
        f" {no.venue.title()}.",
        legs=(yes, no),
    )


def _same_venue(outcome: str, label: str, venue: str, yes: Leg, no: Leg) -> PairPlan:
    """Build one same-venue YES/NO pair plan.

    Args:
        outcome: Outcome key.
        label: Human-facing outcome label.
        venue: Venue name.
        yes: The YES leg.
        no: The NO leg.

    Returns:
        The pair plan.
    """
    return PairPlan(
        outcome=outcome,
        description=f"Same-venue long: buy {label} YES and NO on {venue.title()}.",
        legs=(yes, no),
    )


def build_pairs(card: MatchCard) -> tuple[PairPlan, ...]:
    """Generate every supported pair for one match card.

    Args:
        card: Reviewed card; the Polymarket side is always present and the
            Hyperliquid side is emitted only when frozen into the card.

    Returns:
        Twelve plans for a complete card, three for a Polymarket-only card, in
        outcome order and then cross-venue/same-venue order.
    """
    plans: list[PairPlan] = []
    for key in OUTCOME_KEYS:
        slot: CardOutcome = card.outcome(key)
        label = OUTCOME_LABELS[key]
        pm = slot.polymarket
        hl = slot.hyperliquid
        pm_yes = _leg("polymarket", pm.yes, f"{label} YES")
        pm_no = _leg("polymarket", pm.no, f"{label} NO")
        if hl is not None:
            hl_yes = _leg("hyperliquid", hl.yes, f"{label} YES")
            hl_no = _leg("hyperliquid", hl.no, f"{label} NO")
            plans.append(_cross_venue(key, label, pm_yes, hl_no))
            plans.append(_cross_venue(key, label, hl_yes, pm_no))
        plans.append(_same_venue(key, label, "polymarket", pm_yes, pm_no))
        if hl is not None:
            plans.append(_same_venue(key, label, "hyperliquid", hl_yes, hl_no))
    return tuple(plans)


def _header(cards: tuple[MatchCard, ...]) -> list[str]:
    """Render the generated-file header naming every source fixture.

    Args:
        cards: Cards the config was built from.

    Returns:
        Header lines without a trailing newline.
    """
    lines = [
        "# Arb config generated by `uv run arb-config build`.",
        "#",
    ]
    if len(cards) == 1:
        card = cards[0]
        lines.extend(
            [
                f"# Fixture: {card.title}",
                f"# Kickoff: {card.kickoff}",
                f"# Slug:    {card.slug}",
                f"# Event:   {event_url(card.slug)}",
            ]
        )
    else:
        lines.append("# Fixtures:")
        for card in cards:
            lines.append(f"#   {card.kickoff}  {card.title}  ({card.slug})")
    lines.extend(
        [
            "#",
            "# Consumed unchanged by `uv run python -m script.arb_exec`. Rebuild from",
            "# the reviewed match card rather than editing here; the card is the",
            "# source of truth for tokens, coins and frozen metadata.",
        ]
    )
    return lines


def _asset_rows(cards: tuple[MatchCard, ...]) -> list[tuple[str, str, str]]:
    """Return every distinct Polymarket token with its label and metadata URL.

    Args:
        cards: Cards in build order.

    Returns:
        ``(token, label, metadata URL)`` in card, outcome and side order,
        deduplicated by token id.
    """
    rows: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for card in cards:
        for key in OUTCOME_KEYS:
            side = card.outcome(key).polymarket
            for role in SIDES:
                token = getattr(side, role)
                if token in seen:
                    continue
                seen.add(token)
                rows.append((token, f"{OUTCOME_LABELS[key]} {role.upper()}", metadata_url(token)))
    return rows


def _coin_rows(cards: tuple[MatchCard, ...]) -> list[tuple[str, str]]:
    """Return every distinct Hyperliquid coin with its label.

    Args:
        cards: Cards in build order.

    Returns:
        ``(coin, label)`` in card and outcome order, deduplicated by coin.
    """
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for card in cards:
        for key in OUTCOME_KEYS:
            side = card.outcome(key).hyperliquid
            if side is None:
                continue
            for role in SIDES:
                coin = getattr(side, role)
                if coin in seen:
                    continue
                seen.add(coin)
                rows.append((coin, f"{OUTCOME_LABELS[key]} {role.upper()}"))
    return rows


def _market_rows(cards: tuple[MatchCard, ...]) -> list[tuple[str, str, bool, str]]:
    """Return every distinct frozen token metadata entry with its label.

    Args:
        cards: Cards in build order.

    Returns:
        ``(token, tick_size, neg_risk, label)`` in card, outcome and side order.
    """
    rows: list[tuple[str, str, bool, str]] = []
    seen: set[str] = set()
    for token, label, _url in _asset_rows(cards):
        if token in seen:
            continue
        seen.add(token)
        market = next(
            card.polymarket_markets[token] for card in cards if token in card.polymarket_markets
        )
        rows.append((token, market.tick_size, market.neg_risk, label))
    return rows


def render_toml(cards: tuple[MatchCard, ...], options: BuildOptions | None = None) -> str:
    """Render a complete ``arb_exec`` TOML from reviewed match cards.

    Args:
        cards: Cards in build order; pair ids follow this order.
        options: Numeric defaults; :class:`BuildOptions` defaults when omitted.

    Returns:
        Deterministic TOML text ending in a newline.
    """
    resolved_options = options or BuildOptions()
    pairs = [plan for card in cards for plan in build_pairs(card)]
    lines = _header(cards)

    lines.extend(
        [
            "",
            "[arb]",
            f'edge = "{resolved_options.arb_edge}"         # fire when cost < target - edge',
            f'cooldown_ms = "{resolved_options.arb_cooldown_ms}"  # re-arm wait, per pair',
            f'fee_buffer = "{DEFAULT_FEE_BUFFER}"          # fee reserve per contract,'
            " subtracted from the target and each repair ceiling",
            "",
            "[execution]",
            f'leg_notional_target = "{resolved_options.leg_notional_target}"',
            f'max_signal_age_ms = "{resolved_options.max_signal_age_ms}"',
            f'balance_refresh_ms = "{resolved_options.balance_refresh_ms}"',
            f'max_pair_notional = "{DEFAULT_MAX_PAIR_NOTIONAL}"'
            "   # cap on one attempt's total leg notional",
            f'max_run_notional = "{DEFAULT_MAX_RUN_NOTIONAL}"'
            "   # cap on a run's admitted entry/completion notional",
            f"lifecycle_events = {'true' if DEFAULT_LIFECYCLE_EVENTS else 'false'}"
            "   # audit-only lifecycle event datasets; false keeps the old row volume",
            "",
            "# Exposure safety. A pair holding unmatched inventory latches until an",
            "# exit leaves the venue flat; the run halts when aggregate unmatched",
            "# notional reaches max_unmatched_usdc. A residual too small for any",
            "# venue size grid is written off as dust instead of being traded.",
            "[risk]",
            f'max_unmatched_usdc = "{DEFAULT_MAX_UNMATCHED_USDC}"'
            "   # aggregate unmatched-exposure breaker",
            f'max_unmatched_dust_usdc = "{DEFAULT_MAX_UNMATCHED_DUST_USDC}"'
            "   # residual a pair may write off as dust and leave at the venue",
            f'exit_mode = "{DEFAULT_EXIT_MODE}"  # complete the missing leg first, else unwind',
            f'max_exit_slippage = "{DEFAULT_MAX_EXIT_SLIPPAGE}"'
            "   # bid may sit this far below the entry price",
            f'exit_book_max_age_ms = "{DEFAULT_EXIT_BOOK_MAX_AGE_MS}"'
            "   # older book means no exit is priced",
            f'pending_resolve_attempts = "{DEFAULT_PENDING_RESOLVE_ATTEMPTS}"'
            "   # order-status reads per unresolved leg",
            f'pending_resolve_interval_ms = "{DEFAULT_PENDING_RESOLVE_INTERVAL_MS}"'
            "   # spacing between those reads",
            "repair_costs = ["
            + ", ".join(f'"{cost}"' for cost in DEFAULT_REPAIR_COSTS)
            + "]  # one completion ceiling per repair attempt; length = attempts",
            f'repair_interval_ms = "{DEFAULT_REPAIR_INTERVAL_MS}"'
            "   # spacing between persistent repair passes",
            f'unresolved_grace_ms = "{DEFAULT_UNRESOLVED_GRACE_MS}"'
            "   # age a missing order record must reach before a hold may clear",
            f"cancel_stuck_fak = {'true' if DEFAULT_CANCEL_STUCK_FAK else 'false'}"
            "   # cancel a FAK the venue still reports live after the grace",
            "",
            "[polymarket]",
            "assets = [",
        ]
    )
    for token, label, url in _asset_rows(cards):
        lines.append(f'{_INDENT}"{token}", # {label}  {url}')
    lines.append("]")

    lines.extend(
        [
            "",
            "# Fixed per-token metadata frozen during review. Re-discover the card",
            "# when the book may have moved to a new tick.",
        ]
    )
    for token, tick_size, neg_risk, label in _market_rows(cards):
        lines.extend(
            [
                "",
                f"# {label}",
                "[[polymarket.markets]]",
                f'asset = "{token}"',
                f'tick_size = "{tick_size}"',
                f"neg_risk = {'true' if neg_risk else 'false'}",
            ]
        )

    coin_rows = _coin_rows(cards)
    if coin_rows:
        lines.extend(["", "[hyperliquid]", "coins = ["])
        for coin, label in coin_rows:
            lines.append(f'{_INDENT}"{coin}", # {label}')
        lines.append("]")

    for pair_id, plan in enumerate(pairs, start=1):
        lines.extend(
            [
                "",
                f"# {plan.description}",
                "# Fires when 1*ask_yes + 1*ask_no < target - edge at top of book.",
                "[[pairs]]",
                f"id = {pair_id}",
                'condition = "long"',
                f'target = "{resolved_options.target}"',
                f'min_size = "{resolved_options.min_size}"',
                f'max_size = "{resolved_options.max_size}"',
                f'edge = "{resolved_options.edge}"',
                f'cooldown_ms = "{resolved_options.cooldown_ms}"',
                "legs = [",
            ]
        )
        for leg in plan.legs:
            lines.append(
                f'{_INDENT}{{ venue = "{leg.venue}", asset = "{leg.asset}", weight = "1",'
                f' name = "{leg.name}" }},'
            )
        lines.append("]")

    return "\n".join(lines) + "\n"


def load_card(path: Path) -> MatchCard:
    """Read and validate one match card file.

    Args:
        path: JSON card written by the review stage.

    Returns:
        The validated card.

    Raises:
        CardError: If the file cannot be read or does not decode into a card.
    """
    try:
        text = path.read_text()
    except (OSError, UnicodeError) as exc:
        raise CardError(f"cannot read match card {path}: {exc}") from None
    try:
        return decode_card(text)
    except CardError as exc:
        raise CardError(f"{path}: {exc}") from None


def write_toml(text: str, path: Path) -> Path:
    r"""Write rendered TOML with ``\n`` line endings.

    Args:
        text: Rendered config.
        path: Destination file.

    Returns:
        The written path.

    Raises:
        BuildError: If the destination directory or file cannot be written.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, newline="\n")
    except OSError as exc:
        raise BuildError(f"cannot write config {path}: {exc}") from None
    return path


def validate_file(path: Path) -> ResolvedArbExec:
    """Validate a written config with the real ``arb_exec`` loader.

    Args:
        path: Generated TOML path.

    Returns:
        The resolved execution configuration.

    Raises:
        BuildError: If the file does not decode or does not resolve, naming the
            failing check.
    """
    try:
        config = load_config(path)
    except ConfigError as exc:
        raise BuildError(f"generated config failed to load: {exc}") from None
    try:
        resolved = resolve(config)
    except ConfigError as exc:
        raise BuildError(f"generated config failed to resolve: {exc}") from None
    logger.info(
        "validated {}: {} pair(s), {} polymarket asset(s), {} hyperliquid coin(s)",
        path,
        len(resolved.pairs),
        len(resolved.polymarket_assets),
        len(resolved.hyperliquid_coins),
    )
    return resolved
