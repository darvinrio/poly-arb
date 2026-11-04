"""Polymarket Gamma discovery for upcoming three-way soccer fixtures.

The Gamma events endpoint is paged by end date, but ``event.startDate`` is the
market's creation time, not kickoff: a Champions League game listed weeks in
advance has an old ``startDate`` and a current ``endDate``. The window filter
therefore uses ``end_date_min``/``end_date_max`` and the kickoff itself is read
from each moneyline market's ``gameStartTime``.

Every event is reduced to six labelled Polymarket tokens — home win YES/NO, draw
YES/NO and away win YES/NO — or reported as a skipped event with a reason.
"""

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Final

import httpx
import msgspec
from loguru import logger

from script.arb_config.models import (
    Fixture,
    GammaEvent,
    GammaMarket,
    SkippedEvent,
    TokenSide,
)
from src.venues.polymarket.auth import CLOB_BASE_URL
from src.venues.polymarket.execution import BOOK_PATH

GAMMA_BASE_URL: Final[str] = "https://gamma-api.polymarket.com"
"""Gamma API base URL, the only market-discovery environment in v1."""

EVENTS_PATH: Final[str] = "/events"
"""Gamma endpoint listing events with their embedded markets."""

SPORTS_MARKET_TYPE: Final[str] = "moneyline"
"""The only sports market type this generator classifies."""

POLYMARKET_EVENT_URL: Final[str] = "https://polymarket.com/event"
"""Human-readable event page; appended with the Gamma event slug."""

PAGE_LIMIT: Final[int] = 100
"""Gamma's maximum page size."""

GAMMA_MAX_OFFSET: Final[int] = 2000
"""Gamma's hard offset cap; deeper reads must split the date window."""

MIN_SPLIT_WINDOW: Final[timedelta] = timedelta(hours=1)
"""Smallest window the splitter tries before accepting a partial result."""

MAX_SPLIT_DEPTH: Final[int] = 8
"""Recursion cap for date-window splitting."""

TIMEOUT_S: Final[float] = 20.0
"""Per-request HTTP timeout in seconds."""

_CLUB_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        "ac",
        "afc",
        "as",
        "bk",
        "ca",
        "cd",
        "cf",
        "club",
        "cs",
        "ec",
        "fc",
        "ff",
        "fk",
        "hk",
        "if",
        "kv",
        "mfk",
        "nk",
        "rsc",
        "sc",
        "se",
        "sk",
        "ss",
        "ssc",
        "sv",
        "ud",
        "us",
        "vfb",
        "vfl",
    }
)
"""Trailing club-designator tokens removed before team-name comparison."""

_TITLE_SPLIT: Final[re.Pattern[str]] = re.compile(r"\s+vs\.?\s+", re.IGNORECASE)
"""Separator between the two teams in a Gamma event title."""

_DRAW_PREFIX: Final[str] = "draw"
"""Prefix of a draw submart's ``groupItemTitle``."""


class DiscoveryError(Exception):
    """Raised when Gamma cannot be read or an event is not a three-way fixture."""


def normalize_team(name: str) -> str:
    """Normalise a team name for equality checks.

    The name is case-folded, transliterated to ASCII, reduced to lowercase
    alphanumeric tokens and stripped of common trailing club designators, so
    ``"Fenerbahçe SK"`` and ``"Fenerbahce"`` compare equal.

    Args:
        name: Raw team name from Gamma or Hyperliquid.

    Returns:
        The normalised comparison key; empty when the name has no tokens.
    """
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    tokens = re.findall(r"[a-z0-9]+", folded.casefold())
    while len(tokens) > 1 and tokens[-1] in _CLUB_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def classify_slot(group_item_title: str, home: str, away: str) -> str | None:
    """Classify one moneyline submart into its fixture slot.

    Args:
        group_item_title: The submart's ``groupItemTitle`` (team name or
            ``"Draw (A vs. B)"``).
        home: Raw home team name from the event title.
        away: Raw away team name from the event title.

    Returns:
        ``"home_win"``, ``"draw"``, ``"away_win"`` or ``None`` when the title
        matches neither team.
    """
    title = group_item_title.strip()
    if title.casefold().startswith(_DRAW_PREFIX):
        return "draw"
    candidate = normalize_team(title)
    if candidate and candidate == normalize_team(home):
        return "home_win"
    if candidate and candidate == normalize_team(away):
        return "away_win"
    return None


def metadata_url(token_id: str) -> str:
    """Build the CLOB API URL that reports one token's execution metadata.

    Args:
        token_id: Decimal ERC-1155 position id.

    Returns:
        The public ``GET /book`` URL for the token.
    """
    return f"{CLOB_BASE_URL}{BOOK_PATH}?token_id={token_id}"


def event_url(slug: str) -> str:
    """Build the human-readable Polymarket event page URL.

    Args:
        slug: Gamma event slug.

    Returns:
        The public event URL.
    """
    return f"{POLYMARKET_EVENT_URL}/{slug}"


def _json_string_list(raw: str | None, what: str) -> list[str]:
    """Decode a Gamma field that carries a JSON array as a string.

    Args:
        raw: Raw JSON text from Gamma (for example ``clobTokenIds``).
        what: Field description used in the error message.

    Returns:
        The decoded string array.

    Raises:
        DiscoveryError: If the field is absent or not a JSON string array.
    """
    if raw is None:
        raise DiscoveryError(f"{what} is missing")
    try:
        values = msgspec.json.decode(raw, type=list[str])
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise DiscoveryError(f"{what} is not a JSON string array: {exc}") from None
    return values


def _token_side(market: GammaMarket, market_title: str) -> TokenSide:
    """Map a submart's YES and NO token ids by outcome name.

    Args:
        market: The decoded Gamma submart.
        market_title: The submart title used in error messages.

    Returns:
        The YES/NO token pair.

    Raises:
        DiscoveryError: If outcomes are not exactly ``Yes`` and ``No`` or the
            two arrays do not line up.
    """
    outcomes = _json_string_list(market.outcomes, f"market {market_title!r} outcomes")
    token_ids = _json_string_list(market.clob_token_ids, f"market {market_title!r} clobTokenIds")
    if len(outcomes) != 2 or len(token_ids) != 2:
        raise DiscoveryError(
            f"market {market_title!r} must have exactly 2 outcomes and 2 token ids,"
            f" got {len(outcomes)} and {len(token_ids)}"
        )
    by_name = {
        name.strip().casefold(): token for name, token in zip(outcomes, token_ids, strict=True)
    }
    if set(by_name) != {"yes", "no"} or len(by_name) != 2:
        raise DiscoveryError(f"market {market_title!r} outcomes are not Yes/No: {outcomes}")
    return TokenSide(yes=by_name["yes"], no=by_name["no"])


def _parse_time(raw: str, what: str) -> datetime:
    """Parse one Gamma timestamp into an aware UTC datetime.

    Args:
        raw: Timestamp text such as ``"2026-11-04 17:45:00+00"``.
        what: Field description used in the error message.

    Returns:
        The parsed UTC datetime.

    Raises:
        DiscoveryError: If the text is not a parseable timestamp.
    """
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise DiscoveryError(f"{what} is not a timestamp: {raw!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    """Render an aware datetime as a compact UTC ISO string.

    Args:
        value: Timestamp to render.

    Returns:
        Text such as ``"2026-11-04T17:45:00Z"``.
    """
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _kickoff(markets: list[GammaMarket], event: GammaEvent) -> datetime:
    """Read the fixture kickoff from a moneyline market, then the event.

    ``gameStartTime`` is the actual kickoff. ``endDate`` is only a last-resort
    fallback: it is normally identical but can lag or lead the kickoff in stale
    data, so using it is logged rather than silent.

    Args:
        markets: The event's moneyline markets.
        event: The owning event, whose ``endDate`` is the fallback.

    Returns:
        The parsed kickoff in UTC.

    Raises:
        DiscoveryError: If neither source carries a timestamp.
    """
    for market in markets:
        if market.game_start_time:
            return _parse_time(market.game_start_time, "gameStartTime")
    if event.end_date:
        logger.warning(
            "event {} has no gameStartTime; using endDate {} as kickoff",
            event.slug,
            event.end_date,
        )
        return _parse_time(event.end_date, "endDate")
    raise DiscoveryError("event has no gameStartTime or endDate")


def build_fixture(event: GammaEvent) -> Fixture:
    """Reduce one Gamma event to a three-way fixture.

    Args:
        event: The decoded Gamma event.

    Returns:
        The fixture with six labelled Polymarket tokens.

    Raises:
        DiscoveryError: If the event is closed, not a moneyline event, lacks one
            of the three slots, or a market is not accepting orders.
    """
    if event.closed or event.archived:
        raise DiscoveryError("event is closed or archived")
    if not event.active:
        raise DiscoveryError("event is not active")
    if event.enable_order_book is False:
        raise DiscoveryError("event order book is disabled")
    if event.neg_risk is not True:
        raise DiscoveryError("event is not neg-risk")

    parts = [part.strip() for part in _TITLE_SPLIT.split(event.title.strip())]
    if len(parts) != 2 or not all(parts):
        raise DiscoveryError(f"title is not 'Home vs. Away': {event.title!r}")
    home, away = parts

    markets = [
        market for market in event.markets if market.sports_market_type == SPORTS_MARKET_TYPE
    ]
    if len(markets) != 3:
        raise DiscoveryError(f"expected 3 moneyline markets, found {len(markets)}")

    slots: dict[str, TokenSide] = {}
    for market in markets:
        title = market.group_item_title or market.question or ""
        if market.closed or not market.active or not market.accepting_orders:
            raise DiscoveryError(f"market {title!r} is not accepting orders")
        if market.neg_risk is not True:
            raise DiscoveryError(f"market {title!r} is not neg-risk")
        slot = classify_slot(title, home, away)
        if slot is None:
            raise DiscoveryError(f"market {title!r} matches neither team or draw")
        if slot in slots:
            raise DiscoveryError(f"duplicate {slot} market for this fixture")
        slots[slot] = _token_side(market, title)

    missing = [slot for slot in ("home_win", "draw", "away_win") if slot not in slots]
    if missing:
        raise DiscoveryError(f"missing market slot(s): {', '.join(missing)}")

    return Fixture(
        slug=event.slug,
        title=event.title.strip(),
        kickoff=_iso_utc(_kickoff(markets, event)),
        home=home,
        away=away,
        home_win=slots["home_win"],
        draw=slots["draw"],
        away_win=slots["away_win"],
        neg_risk=True,
    )


def collect_fixtures(
    events: list[GammaEvent],
) -> tuple[list[Fixture], list[SkippedEvent]]:
    """Classify every event, keeping fixtures and reporting skipped events.

    Args:
        events: Decoded Gamma events from :func:`fetch_events`.

    Returns:
        The fixtures sorted by kickoff, and the skipped events in input order.
    """
    fixtures: list[Fixture] = []
    skipped: list[SkippedEvent] = []
    for event in events:
        try:
            fixtures.append(build_fixture(event))
        except DiscoveryError as exc:
            skipped.append(SkippedEvent(slug=event.slug, title=event.title, reason=str(exc)))
    fixtures.sort(key=lambda fixture: fixture.kickoff)
    return fixtures, skipped


def _page_window(
    client: httpx.Client,
    *,
    tag: str,
    start: datetime,
    end: datetime,
) -> tuple[list[GammaEvent], bool]:
    """Page one date window, stopping at Gamma's offset cap.

    Args:
        client: HTTP client bound to :data:`GAMMA_BASE_URL`.
        tag: Gamma tag slug, normally ``"soccer"``.
        start: Inclusive window start (``end_date_min``).
        end: Inclusive window end (``end_date_max``).

    Returns:
        The decoded events in page order, and whether the offset cap truncated
        the result before an empty page.

    Raises:
        DiscoveryError: If Gamma returns an unexpected status or an undecodable
            body.
    """
    events: list[GammaEvent] = []
    offset = 0
    while offset <= GAMMA_MAX_OFFSET:
        params = {
            "tag_slug": tag,
            "closed": "false",
            "end_date_min": _iso_utc(start),
            "end_date_max": _iso_utc(end),
            "order": "endDate",
            "ascending": "true",
            "limit": PAGE_LIMIT,
            "offset": offset,
        }
        try:
            response = client.get(EVENTS_PATH, params=params, timeout=TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise DiscoveryError(f"Gamma request failed: {exc}") from None
        if response.status_code == 422 and offset > 0 and b"offset too large" in response.content:
            return events, True
        if response.status_code != 200:
            raise DiscoveryError(f"Gamma returned HTTP {response.status_code} for {EVENTS_PATH}")
        try:
            decoded = msgspec.json.decode(response.content, type=list[GammaEvent])
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            raise DiscoveryError(f"Gamma returned an undecodable body: {exc}") from None
        if not decoded or len(decoded) < PAGE_LIMIT:
            events.extend(decoded)
            return events, False
        events.extend(decoded)
        offset += PAGE_LIMIT
    return events, True


def _collect_window(
    client: httpx.Client,
    *,
    tag: str,
    start: datetime,
    end: datetime,
    depth: int,
) -> list[GammaEvent]:
    """Collect one date window, splitting it when the offset cap is reached.

    A busy soccer week exceeds Gamma's 2000-event offset ceiling, so a single
    paged read silently misses the tail of the window. Splitting the window in
    half keeps every request under the cap while preserving the documented
    date-range query.

    Args:
        client: HTTP client bound to :data:`GAMMA_BASE_URL`.
        tag: Gamma tag slug, normally ``"soccer"``.
        start: Inclusive window start.
        end: Inclusive window end.
        depth: Current split depth.

    Returns:
        Every decoded event in the window; the halves may overlap at their
        shared boundary and are deduplicated by the caller.

    Raises:
        DiscoveryError: If Gamma returns an unexpected status or an undecodable
            body.
    """
    events, truncated = _page_window(client, tag=tag, start=start, end=end)
    if not truncated:
        return events
    span = end - start
    if depth >= MAX_SPLIT_DEPTH or span <= MIN_SPLIT_WINDOW:
        logger.warning(
            "Gamma offset cap reached for {} to {}; listing may be incomplete",
            _iso_utc(start),
            _iso_utc(end),
        )
        return events
    midpoint = start + span / 2
    return _collect_window(
        client, tag=tag, start=start, end=midpoint, depth=depth + 1
    ) + _collect_window(client, tag=tag, start=midpoint, end=end, depth=depth + 1)


def fetch_events(
    client: httpx.Client,
    *,
    tag: str,
    days: int,
    now: datetime,
) -> list[GammaEvent]:
    """Fetch soccer events whose end date falls inside the window.

    Args:
        client: HTTP client bound to :data:`GAMMA_BASE_URL`.
        tag: Gamma tag slug, normally ``"soccer"``.
        days: Number of days ahead to include.
        now: Current UTC time, used as the window start.

    Returns:
        Every decoded event in the window, deduplicated by slug in page order.

    Raises:
        DiscoveryError: If Gamma returns a non-200 or an undecodable body.
    """
    collected = _collect_window(
        client,
        tag=tag,
        start=now,
        end=now + timedelta(days=days),
        depth=0,
    )
    unique: dict[str, GammaEvent] = {}
    for event in collected:
        unique.setdefault(event.slug, event)
    return list(unique.values())


def make_client() -> httpx.Client:
    """Build the Gamma HTTP client used by the discover command.

    Returns:
        A client bound to :data:`GAMMA_BASE_URL`.
    """
    return httpx.Client(base_url=GAMMA_BASE_URL)
