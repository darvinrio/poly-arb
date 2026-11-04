"""Typed schemas for the interactive arb config generator.

Gamma returns large untyped JSON objects; only the fields this tool needs are
declared, and everything else is ignored. The decoded structs are then reduced
to a :class:`Fixture`, the six labelled Polymarket tokens that the review UI and
the match card both operate on.
"""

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
