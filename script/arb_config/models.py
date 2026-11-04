"""Typed schemas for the interactive arb config generator.

Gamma returns large untyped JSON objects; only the fields this tool needs are
declared, and everything else is ignored. The decoded structs are then reduced
to a :class:`Fixture`, the six labelled Polymarket tokens that the review UI and
the match card both operate on. :class:`MatchCard` freezes a reviewed fixture —
tokens, coins and metadata — for the offline builder.
"""

from enum import StrEnum

import msgspec

OUTCOME_KEYS: tuple[str, str, str] = ("home_win", "draw", "away_win")
"""The three slots of a soccer moneyline fixture, in display and pair order."""

OUTCOME_LABELS: dict[str, str] = {
    "home_win": "HOME WIN",
    "draw": "DRAW",
    "away_win": "AWAY WIN",
}
"""Human-facing label for each outcome slot."""


class TokenSide(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The YES and NO token ids of one outcome on one venue."""

    yes: str
    no: str


class Fixture(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One upcoming Gamma fixture with its six labelled Polymarket tokens."""

    slug: str
    title: str
    kickoff: str
    home: str
    away: str
    home_win: TokenSide
    draw: TokenSide
    away_win: TokenSide
    neg_risk: bool

    def outcome_rows(self) -> tuple[tuple[str, str, TokenSide], ...]:
        """Return every outcome slot with its label and token pair.

        Returns:
            ``(label, outcome key, tokens)`` in ``OUTCOME_KEYS`` order.
        """
        return (
            (OUTCOME_LABELS["home_win"], "home_win", self.home_win),
            (OUTCOME_LABELS["draw"], "draw", self.draw),
            (OUTCOME_LABELS["away_win"], "away_win", self.away_win),
        )


class SkippedEvent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A soccer event that could not be classified as a three-way fixture."""

    slug: str
    title: str
    reason: str


class GammaEventRef(msgspec.Struct, forbid_unknown_fields=False):
    """The event fields embedded in a Gamma market's ``events`` array."""

    slug: str
    title: str
    end_date: str | None = msgspec.field(name="endDate", default=None)
    closed: bool | None = None
    active: bool | None = None
    archived: bool | None = None
    neg_risk: bool | None = msgspec.field(name="negRisk", default=None)
    enable_order_book: bool | None = msgspec.field(name="enableOrderBook", default=None)


class GammaMarket(msgspec.Struct, forbid_unknown_fields=False):
    """The Gamma market fields this generator reads."""

    question: str | None = None
    group_item_title: str | None = msgspec.field(name="groupItemTitle", default=None)
    sports_market_type: str | None = msgspec.field(name="sportsMarketType", default=None)
    outcomes: str | None = None
    clob_token_ids: str | None = msgspec.field(name="clobTokenIds", default=None)
    neg_risk: bool | None = msgspec.field(name="negRisk", default=None)
    accepting_orders: bool | None = msgspec.field(name="acceptingOrders", default=None)
    active: bool | None = None
    closed: bool | None = None
    game_start_time: str | None = msgspec.field(name="gameStartTime", default=None)
    events: list[GammaEventRef] = msgspec.field(default_factory=list)


class GammaEvent(msgspec.Struct, forbid_unknown_fields=False):
    """One event with the moneyline markets grouped under it."""

    slug: str
    title: str
    end_date: str | None = msgspec.field(name="endDate", default=None)
    closed: bool | None = None
    active: bool | None = None
    archived: bool | None = None
    neg_risk: bool | None = msgspec.field(name="negRisk", default=None)
    enable_order_book: bool | None = msgspec.field(name="enableOrderBook", default=None)
    markets: list[GammaMarket] = msgspec.field(default_factory=list)


class GammaTag(msgspec.Struct, forbid_unknown_fields=False):
    """The tag fields needed to resolve a tag slug to its numeric id."""

    id: str
    slug: str
    label: str | None = None


class HyperliquidOutcome(msgspec.Struct, forbid_unknown_fields=False):
    """One ``outcomeMeta`` entry: a venue outcome id and its template names."""

    outcome: int
    name: str
    description: str = ""


class OutcomeMeta(msgspec.Struct, forbid_unknown_fields=False):
    """The ``outcomeMeta`` response envelope; only the outcomes are read."""

    outcomes: list[HyperliquidOutcome] = msgspec.field(default_factory=list)


class HyperliquidContest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A three-way contest reconstructed from three consecutive outcome ids.

    Hyperliquid lists the contest in home/away order, the same direction as the
    Gamma event title: ``first`` is home and ``second`` is away. Each slot
    carries the two outcome coins (YES, NO) derived from its id.
    """

    start_id: int
    first: str
    second: str
    first_coins: TokenSide
    draw_coins: TokenSide
    second_coins: TokenSide

    @property
    def end_id(self) -> int:
        """The last outcome id of the triplet."""
        return self.start_id + 2


class HyperliquidMatch(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A contest oriented to one fixture's home/away slots."""

    start_id: int
    home: str
    away: str
    home_win: TokenSide
    draw: TokenSide
    away_win: TokenSide


class CardMarket(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen CLOB metadata for one Polymarket token in a match card."""

    tick_size: str
    neg_risk: bool


class CardOutcome(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One outcome slot as frozen into a match card.

    The Hyperliquid side is ``None`` for a Polymarket-only card, so the builder
    knows which half of its combination set is unavailable.
    """

    polymarket: TokenSide
    hyperliquid: TokenSide | None = None


class MatchCard(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One reviewed fixture: the durable input to the offline builder.

    The card is the single source of truth between the networked ``discover``
    stage and the offline ``build`` stage. It carries the fixture identity, the
    six Polymarket tokens grouped by outcome, the same six Hyperliquid coins
    when the fixture was matched and the frozen CLOB metadata for every
    Polymarket token.
    """

    slug: str
    title: str
    kickoff: str
    home: str
    away: str
    outcomes: dict[str, CardOutcome]
    polymarket_markets: dict[str, CardMarket] = msgspec.field(default_factory=dict)

    def outcome(self, key: str) -> CardOutcome:
        """Return one outcome slot, or raise when the card is incomplete.

        Args:
            key: Outcome key, one of :data:`OUTCOME_KEYS`.

        Returns:
            The frozen outcome slot.

        Raises:
            KeyError: If the card has no such slot.
        """
        try:
            return self.outcomes[key]
        except KeyError:
            raise KeyError(f"match card {self.slug} has no {key!r} outcome") from None

    def token_ids(self) -> tuple[str, ...]:
        """Return every Polymarket token id in outcome and side order.

        Returns:
            Six token ids: ``home_win`` YES/NO, ``draw`` YES/NO, ``away_win``
            YES/NO.
        """
        return tuple(
            token
            for key in OUTCOME_KEYS
            for token in (self.outcome(key).polymarket.yes, self.outcome(key).polymarket.no)
        )

    def coin_ids(self) -> tuple[str, ...]:
        """Return every Hyperliquid coin the card recorded, in pair order.

        Returns:
            Six coins for a complete card, empty when no slot has a Hyperliquid
            side, or just the matched subset for a partial card.
        """
        return tuple(
            coin
            for key in OUTCOME_KEYS
            if (side := self.outcome(key).hyperliquid) is not None
            for coin in (side.yes, side.no)
        )


class CardError(Exception):
    """Raised when a match card is malformed or incomplete."""


def validate_card(card: MatchCard) -> None:
    """Check that a card carries all three outcomes and all token metadata.

    Args:
        card: Card to check, normally just decoded from disk.

    Raises:
        CardError: If a slot is missing or unknown, a token id repeats, or a
            Polymarket token has no frozen metadata.
    """
    missing = [key for key in OUTCOME_KEYS if key not in card.outcomes]
    if missing:
        raise CardError(f"match card {card.slug} is missing outcome(s): {', '.join(missing)}")
    unknown = [key for key in card.outcomes if key not in OUTCOME_KEYS]
    if unknown:
        raise CardError(f"match card {card.slug} has unknown outcome(s): {', '.join(unknown)}")
    tokens = [token for key in OUTCOME_KEYS for token in _token_pair(card, key)]
    duplicates = sorted({token for token in tokens if tokens.count(token) > 1})
    if duplicates:
        raise CardError(
            f"match card {card.slug} repeats Polymarket token(s): {', '.join(duplicates)}"
        )
    absent = [token for token in tokens if token not in card.polymarket_markets]
    if absent:
        raise CardError(
            f"match card {card.slug} has no frozen metadata for token(s): {', '.join(absent)}"
        )


def _token_pair(card: MatchCard, key: str) -> tuple[str, str]:
    """Return one slot's Polymarket YES/NO token ids.

    Args:
        card: Card being checked.
        key: Outcome key, one of :data:`OUTCOME_KEYS`.

    Returns:
        The YES and NO token ids.
    """
    side = card.outcome(key).polymarket
    return side.yes, side.no


def encode_card(card: MatchCard) -> str:
    """Render a match card as reviewable, newline-terminated JSON.

    Args:
        card: Validated card to encode.

    Returns:
        Indented JSON text.
    """
    return msgspec.json.format(msgspec.json.encode(card), indent=2).decode() + "\n"


def decode_card(text: str) -> MatchCard:
    """Decode and validate a match card.

    Args:
        text: JSON text read from a card file.

    Returns:
        The validated card.

    Raises:
        CardError: If the text does not decode into a complete card.
    """
    try:
        card = msgspec.json.decode(text, type=MatchCard)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise CardError(f"invalid match card: {exc}") from None
    validate_card(card)
    return card


class MatchStatus(StrEnum):
    """How a Polymarket fixture related to the Hyperliquid contests."""

    MATCHED = "matched"
    UNMATCHED = "unmatched"
    AMBIGUOUS = "ambiguous"


class Pairing(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One fixture with its Hyperliquid match state.

    ``candidates`` lists the start ids of every contest that matched both
    participants; more than one means :attr:`MatchStatus.AMBIGUOUS` and the
    human must choose a triplet in the review stage.
    """

    fixture: Fixture
    status: MatchStatus
    match: HyperliquidMatch | None
    candidates: tuple[int, ...] = ()

    def coin_rows(self) -> tuple[tuple[str, str, TokenSide, TokenSide | None], ...]:
        """Return each outcome slot with its Polymarket and Hyperliquid tokens.

        Returns:
            ``(label, outcome key, polymarket tokens, hyperliquid tokens)`` in
            ``OUTCOME_KEYS`` order; the Hyperliquid side is ``None`` when the
            fixture is unmatched or ambiguous.
        """
        match = self.match
        return (
            (
                OUTCOME_LABELS["home_win"],
                "home_win",
                self.fixture.home_win,
                match.home_win if match else None,
            ),
            (
                OUTCOME_LABELS["draw"],
                "draw",
                self.fixture.draw,
                match.draw if match else None,
            ),
            (
                OUTCOME_LABELS["away_win"],
                "away_win",
                self.fixture.away_win,
                match.away_win if match else None,
            ),
        )
