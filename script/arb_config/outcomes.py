"""Hyperliquid three-way contest discovery and Polymarket fixture matching."""

from typing import Final

import httpx
import msgspec
from loguru import logger

from script.arb_config.gamma import normalize_team
from script.arb_config.models import (
    Fixture,
    HyperliquidContest,
    HyperliquidMatch,
    HyperliquidOutcome,
    MatchStatus,
    OutcomeMeta,
    Pairing,
    TokenSide,
)
from src.venues.hyperliquid.execution import INFO_URL

CONTEST_PARTICIPANT: Final[str] = "template:sportsContestParticipant2"
"""Template name of a three-way contest participant outcome."""

CONTEST_DRAW: Final[str] = "template:sportsContestDraw2"
"""Template name of a three-way contest draw outcome."""

PARTICIPANT_PREFIX: Final[str] = "participant:"
"""Prefix of a participant outcome's description."""

YES_SIDE: Final[int] = 0
"""Outcome side offset for YES."""

NO_SIDE: Final[int] = 1
"""Outcome side offset for NO."""

TIMEOUT_S: Final[float] = 20.0
"""Per-request HTTP timeout in seconds."""

_OUTCOME_META_REQUEST: Final[dict[str, str]] = {"type": "outcomeMeta"}
"""Unsigned info request that returns the outcome catalogue."""


class HyperliquidError(Exception):
    """Raised when Hyperliquid ``outcomeMeta`` cannot be read or decoded."""


class MatchError(Exception):
    """Raised when a manually chosen triplet cannot be oriented to a fixture."""


def outcome_coin(outcome_id: int, side: int) -> str:
    """Derive one Hyperliquid outcome coin from its id and side."""
    return f"#{10 * outcome_id + side}"


def outcome_sides(outcome_id: int) -> TokenSide:
    """Build the YES/NO coin pair for one outcome id."""
    return TokenSide(
        yes=outcome_coin(outcome_id, YES_SIDE),
        no=outcome_coin(outcome_id, NO_SIDE),
    )


def _participant(outcome: HyperliquidOutcome) -> str | None:
    """Extract a participant name from an outcome, if it is one."""
    if outcome.name != CONTEST_PARTICIPANT:
        return None
    if not outcome.description.startswith(PARTICIPANT_PREFIX):
        return None
    name = outcome.description.removeprefix(PARTICIPANT_PREFIX).strip()
    return name or None


def build_contests(outcomes: list[HyperliquidOutcome]) -> list[HyperliquidContest]:
    """Reconstruct every three-way contest from consecutive outcome ids."""
    by_id = {outcome.outcome: outcome for outcome in outcomes}
    contests: list[HyperliquidContest] = []
    for start_id in sorted(by_id):
        first = by_id.get(start_id)
        middle = by_id.get(start_id + 1)
        second = by_id.get(start_id + 2)
        if first is None or middle is None or second is None:
            continue
        if middle.name != CONTEST_DRAW:
            continue
        first_name = _participant(first)
        second_name = _participant(second)
        if first_name is None or second_name is None:
            continue
        contests.append(
            HyperliquidContest(
                start_id=start_id,
                first=first_name,
                second=second_name,
                first_coins=outcome_sides(start_id),
                draw_coins=outcome_sides(start_id + 1),
                second_coins=outcome_sides(start_id + 2),
            )
        )
    return contests


def _match(contest: HyperliquidContest, fixture: Fixture) -> HyperliquidMatch | None:
    """Join one contest to a fixture on its normalised home/away pair."""
    home = normalize_team(fixture.home)
    away = normalize_team(fixture.away)
    first = normalize_team(contest.first)
    second = normalize_team(contest.second)
    if not home or not away or home == away:
        return None
    if first != home or second != away:
        if first == away and second == home:
            logger.warning(
                "Hyperliquid triplet {} lists {} vs {} in reverse of fixture {};"
                " leaving it unmatched",
                contest.start_id,
                contest.first,
                contest.second,
                fixture.slug,
            )
        return None
    return HyperliquidMatch(
        start_id=contest.start_id,
        home=contest.first,
        away=contest.second,
        home_win=contest.first_coins,
        draw=contest.draw_coins,
        away_win=contest.second_coins,
    )


def resolve_orientation(contest: HyperliquidContest, fixture: Fixture) -> bool | None:
    """Decide whether a contest lists the fixture's home side first."""
    home = normalize_team(fixture.home)
    away = normalize_team(fixture.away)
    first = normalize_team(contest.first)
    second = normalize_team(contest.second)
    if not home or not away or home == away:
        return None
    if first == home and second == away:
        return True
    if first == away and second == home:
        return False
    return None


def match_from_contest(
    contest: HyperliquidContest,
    fixture: Fixture,
    *,
    home_first: bool,
) -> HyperliquidMatch:
    """Orient an operator-chosen contest onto a fixture's home/away slots."""
    if home_first:
        return HyperliquidMatch(
            start_id=contest.start_id,
            home=contest.first,
            away=contest.second,
            home_win=contest.first_coins,
            draw=contest.draw_coins,
            away_win=contest.second_coins,
        )
    logger.warning(
        "Hyperliquid triplet {} lists {} vs {} in reverse of fixture {}; mapping coins by name",
        contest.start_id,
        contest.first,
        contest.second,
        fixture.slug,
    )
    return HyperliquidMatch(
        start_id=contest.start_id,
        home=contest.second,
        away=contest.first,
        home_win=contest.second_coins,
        draw=contest.draw_coins,
        away_win=contest.first_coins,
    )


def contest_by_start_id(contests: list[HyperliquidContest], start_id: int) -> HyperliquidContest:
    """Find a reconstructed contest by its first outcome id."""
    for contest in contests:
        if contest.start_id == start_id:
            return contest
    raise MatchError(f"no Hyperliquid contest starts at outcome id {start_id}")


def pair_fixtures(
    fixtures: list[Fixture],
    contests: list[HyperliquidContest],
) -> list[Pairing]:
    """Match every fixture against the reconstructed contests."""
    pairings: list[Pairing] = []
    for fixture in fixtures:
        matches = [match for contest in contests if (match := _match(contest, fixture)) is not None]
        if len(matches) == 1:
            pairings.append(
                Pairing(
                    fixture=fixture,
                    status=MatchStatus.MATCHED,
                    match=matches[0],
                )
            )
            continue
        status = MatchStatus.UNMATCHED if not matches else MatchStatus.AMBIGUOUS
        pairings.append(
            Pairing(
                fixture=fixture,
                status=status,
                match=None,
                candidates=tuple(match.start_id for match in matches),
            )
        )
    return pairings


def fetch_outcome_meta(client: httpx.Client) -> list[HyperliquidOutcome]:
    """Fetch the Hyperliquid outcome catalogue."""
    try:
        response = client.post(INFO_URL, json=_OUTCOME_META_REQUEST, timeout=TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise HyperliquidError(f"Hyperliquid outcomeMeta request failed: {exc}") from None
    if response.status_code != 200:
        raise HyperliquidError(f"Hyperliquid returned HTTP {response.status_code} for outcomeMeta")
    try:
        decoded = msgspec.json.decode(response.content, type=OutcomeMeta)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise HyperliquidError(f"Hyperliquid returned an undecodable outcomeMeta: {exc}") from None
    logger.debug("decoded {} Hyperliquid outcomes", len(decoded.outcomes))
    return decoded.outcomes


def make_client() -> httpx.Client:
    """Build the Hyperliquid info HTTP client."""
    return httpx.Client()
