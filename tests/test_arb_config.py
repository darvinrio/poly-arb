"""Tests for the interactive soccer fixture to ``arb_exec`` TOML generator."""

import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import msgspec

from script.arb_config.gamma import (
    SPORTS_MARKET_TYPE,
    build_fixture,
    classify_slot,
    collect_fixtures,
    metadata_url,
    normalize_team,
)
from script.arb_config.models import (
    OUTCOME_KEYS,
    CardError,
    CardMarket,
    CardOutcome,
    Fixture,
    GammaEvent,
    GammaMarket,
    HyperliquidContest,
    HyperliquidMatch,
    HyperliquidOutcome,
    MatchCard,
    MatchStatus,
    Pairing,
    TokenSide,
    decode_card,
    encode_card,
    validate_card,
)
from script.arb_config.outcomes import (
    CONTEST_DRAW,
    CONTEST_PARTICIPANT,
    HyperliquidError,
    MatchError,
    build_contests,
    contest_by_start_id,
    fetch_outcome_meta,
    match_from_contest,
    outcome_coin,
    outcome_sides,
    pair_fixtures,
    resolve_orientation,
)
from script.arb_config.render import (
    BuildError,
    build_pairs,
    load_card,
    render_toml,
    validate_file,
    write_toml,
)
from script.arb_config.review import MetadataError, build_card, card_path, write_card
from script.arb_exec.config import (
    DEFAULT_EXIT_MODE,
    DEFAULT_MAX_EXIT_SLIPPAGE,
    DEFAULT_MAX_UNMATCHED_USDC,
)

_KICKOFF: str = "2026-11-04T17:45:00Z"
"""Kickoff shared by the synthetic fixture and its Hyperliquid triplet."""

_HOME: str = "Fenerbahçe SK"
"""Home team from the acceptance fixture in spec 016."""

_AWAY: str = "Liverpool FC"
"""Away team from the acceptance fixture in spec 016."""

_SLUG: str = "ucl-fen-liv-2026-11-04"
"""Gamma slug of the acceptance fixture."""

_CARD_TOKENS: tuple[str, ...] = (
    "1001",
    "1002",
    "2001",
    "2002",
    "3001",
    "3002",
)
"""Six digit-only Polymarket token ids used to build valid cards."""


def _side(prefix: str) -> TokenSide:
    """Build one YES/NO token pair from a text prefix.

    Args:
        prefix: Prefix of the two token ids.

    Returns:
        The token pair, with ``-yes`` and ``-no`` suffixes.
    """
    return TokenSide(yes=f"{prefix}-yes", no=f"{prefix}-no")


def _market(
    title: str,
    *,
    token_yes: str = "1",
    token_no: str = "2",
    outcomes: str = '["Yes", "No"]',
    sports_market_type: str = SPORTS_MARKET_TYPE,
    active: bool = True,
    closed: bool = False,
    accepting_orders: bool = True,
    neg_risk: bool = True,
    game_start_time: str | None = _KICKOFF,
) -> GammaMarket:
    """Build one synthetic Gamma moneyline submart.

    Args:
        title: ``groupItemTitle`` of the submart.
        token_yes: Token id named ``Yes``.
        token_no: Token id named ``No``.
        outcomes: JSON-encoded outcome names, in token-array order.
        sports_market_type: ``sportsMarketType`` of the submart.
        active: Whether the market is active.
        closed: Whether the market is closed.
        accepting_orders: Whether the market accepts orders.
        neg_risk: Whether the market is neg-risk.
        game_start_time: Kickoff timestamp, or ``None`` to omit it.

    Returns:
        The decoded Gamma market.
    """
    return GammaMarket(
        group_item_title=title,
        sports_market_type=sports_market_type,
        outcomes=outcomes,
        clob_token_ids=msgspec.json.encode([token_yes, token_no]).decode(),
        neg_risk=neg_risk,
        accepting_orders=accepting_orders,
        active=active,
        closed=closed,
        game_start_time=game_start_time,
        question=title,
    )


def _event(
    markets: list[GammaMarket],
    *,
    title: str = f"{_HOME} vs. {_AWAY}",
    slug: str = _SLUG,
    active: bool = True,
    closed: bool = False,
    archived: bool = False,
    neg_risk: bool = True,
    enable_order_book: bool = True,
) -> GammaEvent:
    """Build one synthetic Gamma event.

    Args:
        markets: Markets embedded in the event.
        title: Event title carrying ``Home vs. Away``.
        slug: Gamma event slug.
        active: Whether the event is active.
        closed: Whether the event is closed.
        archived: Whether the event is archived.
        neg_risk: Whether the event is neg-risk.
        enable_order_book: Whether the event has an order book.

    Returns:
        The decoded Gamma event.
    """
    return GammaEvent(
        slug=slug,
        title=title,
        active=active,
        closed=closed,
        archived=archived,
        neg_risk=neg_risk,
        enable_order_book=enable_order_book,
        end_date="2026-11-04T19:45:00Z",
        markets=markets,
    )


def _three_way_event() -> GammaEvent:
    """Build the acceptance fixture with its three moneyline markets.

    Returns:
        An eligible Gamma event whose tokens are named rather than positional.
    """
    return _event(
        [
            _market(
                f"Draw ({_HOME} vs. {_AWAY})",
                token_yes="draw-yes",
                token_no="draw-no",
            ),
            _market(_AWAY, token_yes="away-yes", token_no="away-no"),
            _market(
                _HOME,
                token_yes="home-no",
                token_no="home-yes",
                outcomes='["No", "Yes"]',
            ),
        ]
    )


def _fixture() -> Fixture:
    """Build the acceptance Polymarket fixture.

    Returns:
        A fixture whose token ids differ per outcome and side.
    """
    return Fixture(
        slug=_SLUG,
        title=f"{_HOME} vs. {_AWAY}",
        kickoff=_KICKOFF,
        home=_HOME,
        away=_AWAY,
        home_win=_side("home"),
        draw=_side("draw"),
        away_win=_side("away"),
        neg_risk=True,
    )


def _contest(
    start_id: int,
    first: str = "Fenerbahce",
    second: str = "Liverpool",
) -> HyperliquidContest:
    """Build one synthetic Hyperliquid triplet.

    Args:
        start_id: First outcome id of the triplet.
        first: Participant listed first, normally the home team.
        second: Participant listed second, normally the away team.

    Returns:
        The reconstructed contest.
    """
    return HyperliquidContest(
        start_id=start_id,
        first=first,
        second=second,
        first_coins=outcome_sides(start_id),
        draw_coins=outcome_sides(start_id + 1),
        second_coins=outcome_sides(start_id + 2),
    )


def _card(*, hyperliquid: bool = True) -> MatchCard:
    """Build a complete reviewed match card.

    Args:
        hyperliquid: Whether every outcome carries Hyperliquid coins.

    Returns:
        The synthetic card.
    """
    tokens = iter(_CARD_TOKENS)
    outcomes = {
        key: CardOutcome(
            polymarket=TokenSide(yes=next(tokens), no=next(tokens)),
            hyperliquid=outcome_sides(start_id) if hyperliquid else None,
        )
        for key, start_id in zip(OUTCOME_KEYS, (22240, 22241, 22242), strict=True)
    }
    return MatchCard(
        slug=_SLUG,
        title=f"{_HOME} vs. {_AWAY}",
        kickoff=_KICKOFF,
        home=_HOME,
        away=_AWAY,
        outcomes=outcomes,
        polymarket_markets={
            token: CardMarket(tick_size="0.01", neg_risk=True) for token in _CARD_TOKENS
        },
    )


def _without_risk_block(text: str) -> str:
    """Remove the explicit ``[risk]`` table and leg names from rendered TOML.

    Args:
        text: Rendered config.

    Returns:
        The same config without its ``[risk]`` section or leg names, mimicking
        a config generated before specs 015 and 026.
    """
    kept: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line == "[risk]":
            skipping = True
            continue
        if skipping and line.startswith("["):
            skipping = False
        if not skipping:
            if ", name = " in line:
                line = line.split(", name = ")[0] + " },\n"
            kept.append(line)
    return "\n".join(kept) + "\n"


class TeamNormalizationTests(unittest.TestCase):
    """Exercise the team-name key used by classification and pairing."""

    def test_diacritics_and_club_suffixes_are_removed(self) -> None:
        """Compare ``Fenerbahçe SK`` with the ASCII Hyperliquid participant name."""
        self.assertEqual(normalize_team("Fenerbahçe SK"), "fenerbahce")
        self.assertEqual(normalize_team("Liverpool FC"), "liverpool")
        self.assertEqual(normalize_team("Real Madrid CF"), "real madrid")

    def test_punctuation_and_case_are_ignored(self) -> None:
        """Fold punctuation, case and spacing into one comparison key."""
        self.assertEqual(normalize_team("  Paris Saint-Germain  "), "paris saint germain")
        self.assertEqual(normalize_team("PARIS SAINT-GERMAIN"), "paris saint germain")

    def test_empty_name_has_no_key(self) -> None:
        """Return an empty key when a name carries no alphanumeric tokens."""
        self.assertEqual(normalize_team("  ---  "), "")


class FixtureClassificationTests(unittest.TestCase):
    """Exercise slot classification and full three-way eligibility."""

    def test_slots_are_classified_by_title(self) -> None:
        """Map each moneyline title to its home, draw or away slot."""
        self.assertEqual(classify_slot(_HOME, _HOME, _AWAY), "home_win")
        self.assertEqual(classify_slot("Liverpool FC", _HOME, _AWAY), "away_win")
        self.assertEqual(
            classify_slot(f"Draw ({_HOME} vs. {_AWAY})", _HOME, _AWAY),
            "draw",
        )
        self.assertIsNone(classify_slot("Arsenal FC", _HOME, _AWAY))

    def test_fixture_maps_tokens_by_outcome_name(self) -> None:
        """Follow the ``outcomes`` names, not the token-array position."""
        fixture = build_fixture(_three_way_event())

        self.assertEqual(fixture.home_win, TokenSide(yes="home-yes", no="home-no"))
        self.assertEqual(fixture.draw, TokenSide(yes="draw-yes", no="draw-no"))
        self.assertEqual(fixture.away_win, TokenSide(yes="away-yes", no="away-no"))
        self.assertEqual(fixture.kickoff, _KICKOFF)
        self.assertEqual((fixture.home, fixture.away), (_HOME, _AWAY))

    def test_ineligible_events_are_reported_with_a_reason(self) -> None:
        """Keep every non-three-way event visible through its skip reason."""
        cases: dict[str, tuple[GammaEvent, str]] = {
            "closed": (_event([], closed=True), "closed or archived"),
            "not active": (_event([], active=False), "not active"),
            "not neg-risk": (_event([], neg_risk=False), "not neg-risk"),
            "no order book": (_event([], enable_order_book=False), "order book is disabled"),
            "bad title": (_event([], title="Fenerbahce"), "not 'Home vs. Away'"),
            "two markets": (
                _event([_market(_HOME), _market(_AWAY)]),
                "expected 3 moneyline markets",
            ),
            "duplicate slot": (
                _event([_market(_HOME), _market(_HOME), _market(_AWAY)]),
                "duplicate home_win",
            ),
            "not accepting": (
                _event(
                    [
                        _market(_HOME, accepting_orders=False),
                        _market(_AWAY),
                        _market(f"Draw ({_HOME} vs. {_AWAY})"),
                    ]
                ),
                "not accepting orders",
            ),
            "non-Yes/No": (
                _event(
                    [
                        _market(_HOME, outcomes='["Home", "Away"]'),
                        _market(_AWAY),
                        _market(f"Draw ({_HOME} vs. {_AWAY})"),
                    ]
                ),
                "outcomes are not Yes/No",
            ),
            "wrong market type": (
                _event(
                    [
                        _market(_HOME, sports_market_type="totals"),
                        _market(_AWAY),
                        _market(f"Draw ({_HOME} vs. {_AWAY})"),
                    ]
                ),
                "expected 3 moneyline markets",
            ),
        }
        for name, (event, reason) in cases.items():
            with self.subTest(name=name):
                fixtures, skipped = collect_fixtures([event])
                self.assertEqual(fixtures, [])
                self.assertEqual(len(skipped), 1)
                self.assertIn(reason, skipped[0].reason)

    def test_collected_fixtures_are_sorted_by_kickoff(self) -> None:
        """Return eligible fixtures in kickoff order regardless of input order."""
        late = _event(
            [
                _market(_HOME, token_yes="late-home-yes", token_no="late-home-no"),
                _market(_AWAY, token_yes="late-away-yes", token_no="late-away-no"),
                _market(
                    f"Draw ({_HOME} vs. {_AWAY})",
                    token_yes="late-draw-yes",
                    token_no="late-draw-no",
                ),
            ],
            slug="late",
        )
        for market in late.markets:
            market.game_start_time = "2026-11-05T17:45:00Z"
        early = _event(
            [
                _market(_HOME, token_yes="early-home-yes", token_no="early-home-no"),
                _market(_AWAY, token_yes="early-away-yes", token_no="early-away-no"),
                _market(
                    f"Draw ({_HOME} vs. {_AWAY})",
                    token_yes="early-draw-yes",
                    token_no="early-draw-no",
                ),
            ],
            slug="early",
        )
        fixtures, skipped = collect_fixtures([late, early])

        self.assertEqual([fixture.slug for fixture in fixtures], ["early", "late"])
        self.assertEqual(skipped, [])

    def test_metadata_url_points_at_the_public_book(self) -> None:
        """Show the operator the exact CLOB URL that reports tick and risk."""
        self.assertEqual(
            metadata_url("123"),
            "https://clob.polymarket.com/book?token_id=123",
        )


class HyperliquidTripletTests(unittest.TestCase):
    """Exercise triplet reconstruction, coin derivation and fixture joining."""

    def test_outcome_coins_are_ten_times_the_id_plus_side(self) -> None:
        """Derive YES/NO coins without a second Hyperliquid lookup."""
        self.assertEqual(outcome_coin(22240, 0), "#222400")
        self.assertEqual(outcome_coin(22240, 1), "#222401")
        self.assertEqual(
            outcome_sides(22241),
            TokenSide(yes="#222410", no="#222411"),
        )

    def test_only_a_contest_draw_middle_forms_a_triplet(self) -> None:
        """Ignore a fallback middle interleaved between two real contests."""
        outcomes = [
            HyperliquidOutcome(
                outcome=22238, name=CONTEST_PARTICIPANT, description="participant:A"
            ),
            HyperliquidOutcome(outcome=22239, name="template fallback", description="other"),
            HyperliquidOutcome(
                outcome=22240, name=CONTEST_PARTICIPANT, description="participant:Fenerbahce"
            ),
            HyperliquidOutcome(outcome=22241, name=CONTEST_DRAW, description="draw"),
            HyperliquidOutcome(
                outcome=22242, name=CONTEST_PARTICIPANT, description="participant:Liverpool"
            ),
        ]
        contests = build_contests(outcomes)

        self.assertEqual([contest.start_id for contest in contests], [22240])
        self.assertEqual((contests[0].first, contests[0].second), ("Fenerbahce", "Liverpool"))

    def test_missing_triplet_member_is_ignored(self) -> None:
        """Do not invent a contest from a truncated id run."""
        contests = build_contests(
            [
                HyperliquidOutcome(
                    outcome=1, name=CONTEST_PARTICIPANT, description="participant:A"
                ),
                HyperliquidOutcome(outcome=2, name=CONTEST_DRAW, description="draw"),
            ]
        )

        self.assertEqual(contests, [])

    def test_pairing_matches_the_acceptance_fixture(self) -> None:
        """Join ``Fenerbahçe SK`` / ``Liverpool FC`` to the 22240 triplet."""
        pairings = pair_fixtures([_fixture()], [_contest(22240)])

        self.assertEqual(len(pairings), 1)
        pairing = pairings[0]
        self.assertEqual(pairing.status, MatchStatus.MATCHED)
        self.assertIsNotNone(pairing.match)
        match = pairing.match
        if match is None:
            self.fail("acceptance fixture should match the triplet")
        self.assertEqual(match.start_id, 22240)
        self.assertEqual(match.home_win, TokenSide(yes="#222400", no="#222401"))
        self.assertEqual(match.draw, TokenSide(yes="#222410", no="#222411"))
        self.assertEqual(match.away_win, TokenSide(yes="#222420", no="#222421"))

    def test_reversed_triplet_is_unmatched(self) -> None:
        """Refuse a silent swap: a reversed pair is a miss with no candidate."""
        pairings = pair_fixtures(
            [_fixture()],
            [_contest(22240, first="Liverpool", second="Fenerbahce")],
        )

        self.assertEqual(pairings[0].status, MatchStatus.UNMATCHED)
        self.assertIsNone(pairings[0].match)
        self.assertEqual(pairings[0].candidates, ())

    def test_two_matching_triplets_are_ambiguous(self) -> None:
        """Carry both candidate ids so the human can choose one."""
        pairings = pair_fixtures([_fixture()], [_contest(22240), _contest(30000)])

        self.assertEqual(pairings[0].status, MatchStatus.AMBIGUOUS)
        self.assertIsNone(pairings[0].match)
        self.assertEqual(pairings[0].candidates, (22240, 30000))

    def test_unrelated_triplet_is_unmatched(self) -> None:
        """Leave a fixture with no Hyperliquid contest unresolved."""
        pairings = pair_fixtures(
            [_fixture()],
            [_contest(22240, first="Arsenal", second="Chelsea")],
        )

        self.assertEqual(pairings[0].status, MatchStatus.UNMATCHED)

    def test_manual_choice_maps_reversed_triplet(self) -> None:
        """Orient a reversed operator-picked triplet onto the fixture slots."""
        reversed_contest = _contest(22240, first="Liverpool", second="Fenerbahce")

        match = match_from_contest(reversed_contest, _fixture(), home_first=False)

        self.assertEqual(match.home, "Fenerbahce")
        self.assertEqual(match.away, "Liverpool")
        self.assertEqual(match.home_win, outcome_sides(22242))
        self.assertEqual(match.away_win, outcome_sides(22240))

    def test_unresolvable_names_need_explicit_orientation(self) -> None:
        """Leave unknown names unresolved, then honour the operator's orientation."""
        contest = _contest(22240, first="Fenerbahce", second="Milan")

        self.assertIsNone(resolve_orientation(contest, _fixture()))

        match = match_from_contest(contest, _fixture(), home_first=True)

        self.assertEqual(match.home, "Fenerbahce")
        self.assertEqual(match.away, "Milan")
        self.assertEqual(match.home_win, outcome_sides(22240))
        self.assertEqual(match.away_win, outcome_sides(22242))

    def test_contest_lookup_reports_unknown_start_id(self) -> None:
        """Fail loudly when the reviewed card names a triplet that vanished."""
        with self.assertRaisesRegex(MatchError, "no Hyperliquid contest starts"):
            contest_by_start_id([_contest(22240)], 99999)

    def test_outcome_meta_http_failure_is_a_hyperliquid_error(self) -> None:
        """Surface a transport failure instead of an empty contest list."""

        def _handler(request: httpx.Request) -> httpx.Response:
            """Fail the request as if Hyperliquid were unreachable."""
            raise httpx.ConnectError("boom", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(_handler)) as client,
            self.assertRaisesRegex(HyperliquidError, "request failed"),
        ):
            fetch_outcome_meta(client)


class MatchCardTests(unittest.TestCase):
    """Exercise card validation and the review-to-card handoff."""

    def test_card_round_trips_through_json(self) -> None:
        """Encode and decode a complete card without losing tokens or metadata."""
        card = _card()

        decoded = decode_card(encode_card(card))

        self.assertEqual(decoded.token_ids(), _CARD_TOKENS)
        self.assertEqual(
            decoded.coin_ids(),
            tuple(f"#2224{index}{side}" for index in (0, 1, 2) for side in (0, 1)),
        )

    def test_card_without_frozen_metadata_is_rejected(self) -> None:
        """Name the token whose tick/risk metadata is missing."""
        card = _card()
        incomplete = MatchCard(
            slug=card.slug,
            title=card.title,
            kickoff=card.kickoff,
            home=card.home,
            away=card.away,
            outcomes=card.outcomes,
            polymarket_markets={},
        )

        with self.assertRaisesRegex(CardError, "no frozen metadata"):
            validate_card(incomplete)

    def test_card_with_a_repeated_token_is_rejected(self) -> None:
        """Reject a card that would subscribe to the same token twice."""
        outcomes = {
            "home_win": CardOutcome(polymarket=TokenSide(yes="1", no="2")),
            "draw": CardOutcome(polymarket=TokenSide(yes="1", no="3")),
            "away_win": CardOutcome(polymarket=TokenSide(yes="4", no="5")),
        }
        card = MatchCard(
            slug=_SLUG,
            title="x vs. y",
            kickoff=_KICKOFF,
            home="x",
            away="y",
            outcomes=outcomes,
            polymarket_markets={
                token: CardMarket(tick_size="0.01", neg_risk=True) for token in "12345"
            },
        )

        with self.assertRaisesRegex(CardError, "repeats Polymarket token"):
            validate_card(card)

    def test_card_with_an_unknown_outcome_is_rejected(self) -> None:
        """Reject a card whose outcome map has a key the builder cannot order."""
        outcomes = {
            **{key: CardOutcome(polymarket=TokenSide(yes="1", no="2")) for key in OUTCOME_KEYS},
            "extra": CardOutcome(polymarket=TokenSide(yes="3", no="4")),
        }
        card = MatchCard(
            slug=_SLUG,
            title="x vs. y",
            kickoff=_KICKOFF,
            home="x",
            away="y",
            outcomes=outcomes,
            polymarket_markets={
                token: CardMarket(tick_size="0.01", neg_risk=True) for token in "1234"
            },
        )

        with self.assertRaisesRegex(CardError, "unknown outcome"):
            validate_card(card)

    def test_malformed_json_is_a_card_error(self) -> None:
        """Report a broken card file as a card error, not a decoder traceback."""
        with self.assertRaisesRegex(CardError, "invalid match card"):
            decode_card("{not json")

    def test_review_builds_all_six_tokens_and_coins(self) -> None:
        """Freeze a matched pairing into the six-token, six-coin card."""
        pairing = Pairing(
            fixture=_fixture(),
            status=MatchStatus.MATCHED,
            match=HyperliquidMatch(
                start_id=22240,
                home="Fenerbahce",
                away="Liverpool",
                home_win=outcome_sides(22240),
                draw=outcome_sides(22241),
                away_win=outcome_sides(22242),
            ),
        )
        markets = {
            token: CardMarket(tick_size="0.01", neg_risk=True)
            for token in (
                "home-yes",
                "home-no",
                "draw-yes",
                "draw-no",
                "away-yes",
                "away-no",
            )
        }

        card = build_card(pairing, markets)

        self.assertEqual(card.token_ids(), tuple(markets))
        self.assertEqual(
            card.coin_ids(),
            ("#222400", "#222401", "#222410", "#222411", "#222420", "#222421"),
        )

    def test_review_builds_a_polymarket_only_card(self) -> None:
        """Leave the Hyperliquid side absent when the fixture is unmatched."""
        pairing = Pairing(
            fixture=_fixture(),
            status=MatchStatus.UNMATCHED,
            match=None,
        )
        markets = {
            token: CardMarket(tick_size="0.01", neg_risk=True)
            for token in (
                "home-yes",
                "home-no",
                "draw-yes",
                "draw-no",
                "away-yes",
                "away-no",
            )
        }

        card = build_card(pairing, markets)

        self.assertEqual(card.coin_ids(), ())
        self.assertTrue(all(slot.hyperliquid is None for slot in card.outcomes.values()))

    def test_review_requires_metadata_for_every_token(self) -> None:
        """Refuse to freeze a card with a token the CLOB did not describe."""
        pairing = Pairing(
            fixture=_fixture(),
            status=MatchStatus.UNMATCHED,
            match=None,
        )

        with self.assertRaisesRegex(MetadataError, "no frozen metadata"):
            build_card(pairing, {})

    def test_card_write_refuses_to_overwrite_unless_forced(self) -> None:
        """Protect a reviewed card from an accidental second review."""
        card = _card()
        with TemporaryDirectory() as directory:
            matches = Path(directory)
            path = write_card(card, matches_dir=matches)
            self.assertEqual(path, card_path(_SLUG, matches))

            with self.assertRaisesRegex(CardError, "pass --force"):
                write_card(card, matches_dir=matches)

            write_card(card, matches_dir=matches, force=True)


class CombinationTests(unittest.TestCase):
    """Exercise the deterministic ``eng_v_esp`` pair set."""

    def test_complete_card_builds_twelve_pairs_in_order(self) -> None:
        """Emit four pairs per outcome, in outcome and venue order."""
        plans = build_pairs(_card())

        self.assertEqual(len(plans), 12)
        self.assertEqual(
            [plan.outcome for plan in plans],
            [
                "home_win",
                "home_win",
                "home_win",
                "home_win",
                "draw",
                "draw",
                "draw",
                "draw",
                "away_win",
                "away_win",
                "away_win",
                "away_win",
            ],
        )
        self.assertEqual(
            [(leg.venue, leg.asset) for leg in plans[0].legs],
            [("polymarket", "1001"), ("hyperliquid", "#222401")],
        )
        self.assertEqual([leg.name for leg in plans[0].legs], ["HOME WIN YES", "HOME WIN NO"])
        self.assertEqual([leg.name for leg in plans[4].legs], ["DRAW YES", "DRAW NO"])
        self.assertEqual(
            [(leg.venue, leg.asset) for leg in plans[1].legs],
            [("hyperliquid", "#222400"), ("polymarket", "1002")],
        )
        self.assertEqual(
            [(leg.venue, leg.asset) for leg in plans[2].legs],
            [("polymarket", "1001"), ("polymarket", "1002")],
        )
        self.assertEqual(
            [(leg.venue, leg.asset) for leg in plans[3].legs],
            [("hyperliquid", "#222400"), ("hyperliquid", "#222401")],
        )

    def test_polymarket_only_card_builds_three_pairs(self) -> None:
        """Emit only the same-venue Polymarket pair when no coins are frozen."""
        plans = build_pairs(_card(hyperliquid=False))

        self.assertEqual(len(plans), 3)
        for plan in plans:
            self.assertEqual({leg.venue for leg in plan.legs}, {"polymarket"})

    def test_pairs_are_assigned_sequential_ids(self) -> None:
        """Number pairs 1..12 in card and outcome order."""
        text = render_toml((_card(),))

        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("id = ")],
            [f"id = {pair_id}" for pair_id in range(1, 13)],
        )
        self.assertIn('weight = "1", name = "HOME WIN YES" },', text)
        self.assertIn('weight = "1", name = "AWAY WIN NO" },', text)

    def test_rendering_is_byte_identical(self) -> None:
        """Rebuild the same card into exactly the same bytes."""
        first = render_toml((_card(),))
        second = render_toml((_card(),))

        self.assertEqual(first, second)

    def test_rendered_toml_resolves_with_the_real_loader(self) -> None:
        """Validate the generated file through ``load_config`` and ``resolve``."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "generated.toml"
            write_toml(render_toml((_card(),)), path)

            resolved = validate_file(path)

        self.assertEqual(len(resolved.pairs), 12)
        self.assertEqual(len(resolved.polymarket_assets), 6)
        self.assertEqual(len(resolved.hyperliquid_coins), 6)
        self.assertEqual([pair.id for pair in resolved.pairs], list(range(1, 13)))
        self.assertEqual(
            [leg.name for leg in resolved.pairs[0].legs],
            ["HOME WIN YES", "HOME WIN NO"],
        )
        self.assertEqual(
            resolved.risk.max_unmatched_usdc,
            Decimal(DEFAULT_MAX_UNMATCHED_USDC),
        )
        self.assertEqual(resolved.risk.exit_mode, DEFAULT_EXIT_MODE)
        self.assertEqual(
            resolved.risk.max_exit_slippage,
            Decimal(DEFAULT_MAX_EXIT_SLIPPAGE),
        )

    def test_rendered_toml_documents_the_risk_defaults(self) -> None:
        """State the exposure brake explicitly with the spec 015 defaults."""
        text = render_toml((_card(),))

        self.assertIn("[risk]", text)
        self.assertIn(f'max_unmatched_usdc = "{DEFAULT_MAX_UNMATCHED_USDC}"', text)
        self.assertIn(f'exit_mode = "{DEFAULT_EXIT_MODE}"', text)
        self.assertIn(f'max_exit_slippage = "{DEFAULT_MAX_EXIT_SLIPPAGE}"', text)
        self.assertIn("exit_book_max_age_ms", text)

    def test_rendered_toml_resolves_without_the_risk_block(self) -> None:
        """Keep configs generated before spec 015 loadable through the loader."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.toml"
            write_toml(_without_risk_block(render_toml((_card(),))), path)
            self.assertNotIn("[risk]", path.read_text())

            resolved = validate_file(path)

        self.assertEqual(len(resolved.pairs), 12)
        self.assertEqual([leg.name for leg in resolved.pairs[0].legs], [None, None])
        self.assertEqual(
            resolved.risk.max_unmatched_usdc,
            Decimal(DEFAULT_MAX_UNMATCHED_USDC),
        )

    def test_invalid_card_file_is_reported(self) -> None:
        """Name the failing check instead of raising a decoder error."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "broken.json"
            path.write_text("{}")

            with self.assertRaisesRegex(CardError, "invalid match card"):
                load_card(path)

    def test_build_error_names_an_unwritable_destination(self) -> None:
        """Report a destination whose parent is a file as a build error."""
        with TemporaryDirectory() as directory:
            blocker = Path(directory) / "blocker"
            blocker.write_text("not a directory")
            path = blocker / "config.toml"

            with self.assertRaisesRegex(BuildError, "cannot write config"):
                write_toml("x", path)


if __name__ == "__main__":
    unittest.main()
