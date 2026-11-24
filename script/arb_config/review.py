"""Interactive review of discovered fixtures and match-card writing.

The human reviews one fixture at a time: the panel repeats the six labelled
Polymarket tokens, their CLOB metadata URLs and the matching Hyperliquid coins,
then offers accept, edit a token, choose a Hyperliquid triplet or skip. Nothing
is written until a fixture is accepted, and CLOB metadata is fetched only for
accepted fixtures, so listing keeps costing nothing.

The written ``script/arb_config/matches/<slug>.json`` card is the durable
artifact between this networked stage and the offline builder: it freezes the
six Polymarket tokens, the six Hyperliquid coins (when matched) and each
token's ``tick_size``/``neg_risk``.

No home/away swap action exists: Hyperliquid lists a contest in the same order
as the Gamma title, so a reversed triplet is left unmatched in the automatic
join. The operator's manual pick is authoritative; when the participant names
do not resolve, the review asks which side is home before mapping the coins.
"""

import sys
from pathlib import Path
from typing import Final

import httpx
import msgspec
import questionary
from loguru import logger
from rich import box
from rich.console import Console
from rich.table import Table

from script.arb_config.gamma import event_url, metadata_url
from script.arb_config.models import (
    OUTCOME_LABELS,
    CardError,
    CardMarket,
    CardOutcome,
    MatchCard,
    MatchStatus,
    Pairing,
    TokenSide,
    encode_card,
    validate_card,
)
from script.arb_config.outcomes import (
    HyperliquidContest,
    MatchError,
    contest_by_start_id,
    match_from_contest,
    resolve_orientation,
)
from src.venues.polymarket.auth import CLOB_BASE_URL
from src.venues.polymarket.execution import (
    BOOK_PATH,
    ExecutionError,
    parse_market_metadata,
    validate_asset_id,
)

CARD_DIR: Final[Path] = Path("script/arb_config/matches")
"""Default directory for one JSON match card per reviewed fixture."""

METADATA_TIMEOUT_S: Final[float] = 10.0
"""Bounded per-token CLOB timeout, so one hung asset cannot stall a review."""

SIDES: Final[tuple[str, str]] = ("yes", "no")
"""Token sides in review display order."""

ACCEPT: Final[str] = "accept"
EDIT_TOKEN: Final[str] = "edit token"
CHOOSE_TRIPLET: Final[str] = "choose Hyperliquid triplet"
SKIP: Final[str] = "skip"
"""Per-fixture review actions."""

console = Console()
"""Rich console shared by the listing and the review panel."""


class ReviewError(Exception):
    """Raised when the review cannot run or was cancelled."""


class MetadataError(Exception):
    """Raised when a Polymarket token's CLOB metadata cannot be frozen."""


class ReviewOutcome(msgspec.Struct, frozen=True):
    """What one review run wrote and what it left behind."""

    written: tuple[Path, ...]
    skipped: int
    failed: int

    @property
    def accepted(self) -> int:
        """Number of cards written in this run."""
        return len(self.written)


def card_path(slug: str, matches_dir: Path = CARD_DIR) -> Path:
    """Return the card file for one event slug.

    Args:
        slug: Gamma event slug, which is also the card's file name.
        matches_dir: Directory holding the cards.

    Returns:
        ``<matches_dir>/<slug>.json``.
    """
    return matches_dir / f"{slug}.json"


def print_pairing(pairing: Pairing) -> None:
    """Print one fixture's six labelled tokens, coins and metadata URLs.

    Args:
        pairing: Fixture with its Hyperliquid match state.
    """
    fixture = pairing.fixture
    console.print()
    console.print(f"[bold]{fixture.title}[/bold]  [cyan]{fixture.kickoff}[/cyan]")
    console.print(f"  slug: {fixture.slug}  neg_risk: {fixture.neg_risk}")
    console.print(f"  event: {event_url(fixture.slug)}")
    _print_match_state(pairing)
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("Outcome", style="bold", no_wrap=True)
    table.add_column("Side", no_wrap=True)
    table.add_column("Polymarket token")
    table.add_column("Hyperliquid coin", no_wrap=True)
    table.add_column("Metadata API", overflow="fold")
    for label, _key, polymarket, hyperliquid in pairing.coin_rows():
        for side in SIDES:
            token = getattr(polymarket, side)
            coin = "[dim]—[/dim]" if hyperliquid is None else getattr(hyperliquid, side)
            table.add_row(label, side.upper(), token, coin, metadata_url(token))
    console.print(table)


def _print_match_state(pairing: Pairing) -> None:
    """Print the Hyperliquid match status for one fixture.

    Args:
        pairing: Fixture with its Hyperliquid match state.
    """
    if pairing.match is not None:
        console.print(
            f"  hyperliquid: [green]matched[/green] triplet {pairing.match.start_id}"
            f" ({pairing.match.home} / {pairing.match.away})"
        )
        return
    if pairing.status is MatchStatus.AMBIGUOUS:
        candidates = ", ".join(str(candidate) for candidate in pairing.candidates)
        console.print(f"  hyperliquid: [yellow]ambiguous[/yellow] triplets {candidates}")
        return
    console.print("  hyperliquid: [yellow]unmatched[/yellow] no contest for both participants")


def fetch_market_metadata(client: httpx.Client, token_id: str) -> CardMarket:
    """Read one token's ``tick_size``/``neg_risk`` from the public CLOB book.

    Args:
        client: HTTP client bound to :data:`CLOB_BASE_URL`.
        token_id: Polymarket ERC-1155 position id.

    Returns:
        The frozen metadata for the card.

    Raises:
        MetadataError: If the id is malformed, the request fails, the CLOB does
            not answer 200 or the body cannot be parsed.
    """
    try:
        token = validate_asset_id(token_id)
    except ExecutionError as exc:
        raise MetadataError(f"{token_id}: {exc}") from None
    try:
        response = client.get(BOOK_PATH, params={"token_id": token}, timeout=METADATA_TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise MetadataError(f"{token}: CLOB request failed: {exc}") from None
    if response.status_code != 200:
        raise MetadataError(f"{token}: CLOB returned HTTP {response.status_code}")
    try:
        body: object = response.json()
    except ValueError:
        raise MetadataError(f"{token}: CLOB returned a non-JSON response") from None
    try:
        metadata = parse_market_metadata(body)
    except ExecutionError as exc:
        raise MetadataError(f"{token}: {exc}") from None
    return CardMarket(tick_size=str(metadata.tick_size), neg_risk=metadata.neg_risk)


def build_card(pairing: Pairing, markets: dict[str, CardMarket]) -> MatchCard:
    """Freeze one reviewed fixture into a match card.

    Args:
        pairing: Accepted fixture with its Hyperliquid match state.
        markets: Frozen metadata keyed by Polymarket token id.

    Returns:
        The validated card.

    Raises:
        MetadataError: If a token has no frozen metadata.
        CardError: If the assembled card is incomplete.
    """
    fixture = pairing.fixture
    tokens = _tokens(pairing)
    absent = [token for token in tokens if token not in markets]
    if absent:
        raise MetadataError(f"no frozen metadata for token(s): {', '.join(absent)}")
    card = MatchCard(
        slug=fixture.slug,
        title=fixture.title,
        kickoff=fixture.kickoff,
        home=fixture.home,
        away=fixture.away,
        outcomes={
            key: CardOutcome(polymarket=polymarket, hyperliquid=hyperliquid)
            for _label, key, polymarket, hyperliquid in pairing.coin_rows()
        },
        polymarket_markets={token: markets[token] for token in tokens},
    )
    validate_card(card)
    return card


class CardExistsError(CardError):
    """Raised when a card file is in the way and ``--force`` was not given."""


def write_card(card: MatchCard, *, matches_dir: Path = CARD_DIR, force: bool = False) -> Path:
    """Write one card, refusing to overwrite unless forced.

    Args:
        card: Validated card to write.
        matches_dir: Directory holding the cards.
        force: Overwrite an existing card when true.

    Returns:
        The written path.

    Raises:
        CardExistsError: If the card already exists and ``force`` is false.
        OSError: If the directory or file cannot be written.
    """
    path = card_path(card.slug, matches_dir)
    if path.exists() and not force:
        raise CardExistsError(f"{path} already exists; pass --force to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encode_card(card))
    logger.info("wrote match card {} ({} tokens)", path, len(card.token_ids()))
    return path


def review_pairings(
    pairings: list[Pairing],
    *,
    contests: list[HyperliquidContest],
    matches_dir: Path = CARD_DIR,
    force: bool = False,
    accept_all: bool = False,
) -> ReviewOutcome:
    """Let the human review fixtures and write one card per accepted fixture.

    Args:
        pairings: Every discovered fixture with its Hyperliquid match state.
        contests: Reconstructed Hyperliquid contests, offered when the human
            picks a triplet by hand.
        matches_dir: Directory holding the cards.
        force: Overwrite existing cards without asking.
        accept_all: Accept every matched fixture without prompting; unmatched
            fixtures are skipped. Never prompts, so it is safe without a TTY.

    Returns:
        The written paths, the skipped count and the failed count.

    Raises:
        ReviewError: If an interactive review is requested without a terminal or
            the human cancels a prompt.
    """
    written: list[Path] = []
    skipped = 0
    failed = 0
    cache: dict[str, CardMarket] = {}
    if accept_all:
        chosen = [pairing for pairing in pairings if pairing.match is not None]
        skipped = len(pairings) - len(chosen)
        logger.info(
            "accepting {} matched fixture(s); {} without a Hyperliquid match skipped",
            len(chosen),
            skipped,
        )
    else:
        _require_tty()
        chosen = _select_pairings(pairings)
        if not chosen:
            logger.info("no fixtures selected; nothing written")
            return ReviewOutcome(written=(), skipped=len(pairings), failed=0)

    with httpx.Client(base_url=CLOB_BASE_URL) as client:
        for candidate in chosen:
            pairing = candidate if accept_all else _review_one(candidate, contests)
            if pairing is None:
                skipped += 1
                continue
            path = card_path(pairing.fixture.slug, matches_dir)
            overwrite = force
            if path.exists() and not force:
                if accept_all:
                    logger.error("{} already exists; pass --force to overwrite", path)
                    failed += 1
                    continue
                if not _ask(questionary.confirm(f"{path} exists; overwrite?").ask()):
                    logger.info("kept existing card {}", path)
                    skipped += 1
                    continue
                overwrite = True
            try:
                markets = {
                    token: _freeze_metadata(client, token, cache) for token in _tokens(pairing)
                }
                card = build_card(pairing, markets)
                written.append(write_card(card, matches_dir=matches_dir, force=overwrite))
            except (MetadataError, CardError) as exc:
                logger.error("{}: {}", pairing.fixture.slug, exc)
                failed += 1

    logger.info(
        "review finished: {} card(s) written, {} skipped, {} failed", len(written), skipped, failed
    )
    return ReviewOutcome(written=tuple(written), skipped=skipped, failed=failed)


def _tokens(pairing: Pairing) -> tuple[str, ...]:
    """Return the six Polymarket token ids of one pairing in slot order.

    Args:
        pairing: Fixture being accepted.

    Returns:
        ``home_win`` YES/NO, ``draw`` YES/NO, ``away_win`` YES/NO.
    """
    return tuple(
        getattr(polymarket, side)
        for _label, _key, polymarket, _hyperliquid in pairing.coin_rows()
        for side in SIDES
    )


def _freeze_metadata(
    client: httpx.Client, token_id: str, cache: dict[str, CardMarket]
) -> CardMarket:
    """Return one token's metadata, fetching it once per review run.

    Args:
        client: HTTP client bound to :data:`CLOB_BASE_URL`.
        token_id: Polymarket ERC-1155 position id.
        cache: Metadata already fetched in this run, keyed by token id.

    Returns:
        The frozen metadata.

    Raises:
        MetadataError: If the token's metadata cannot be read.
    """
    cached = cache.get(token_id)
    if cached is not None:
        return cached
    metadata = fetch_market_metadata(client, token_id)
    cache[token_id] = metadata
    return metadata


def _require_tty() -> None:
    """Refuse an interactive review without a terminal.

    Raises:
        ReviewError: If stdin or stdout is not a terminal.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ReviewError("the review needs an interactive terminal; use --list or --yes")


def _ask[ANSWER](answer: ANSWER | None) -> ANSWER:
    """Return a questionary answer, treating a cancel as an abort.

    Args:
        answer: The prompt's answer, ``None`` when the human cancelled.

    Returns:
        The non-``None`` answer.

    Raises:
        ReviewError: If the prompt was cancelled.
    """
    if answer is None:
        raise ReviewError("review cancelled")
    return answer


def _select_pairings(pairings: list[Pairing]) -> list[Pairing]:
    """Let the human check which fixtures to review.

    Fixtures already matched to a Hyperliquid triplet are checked by default;
    unmatched and ambiguous ones are listed but unchecked.

    Args:
        pairings: Every discovered fixture.

    Returns:
        The selected fixtures in display order.

    Raises:
        ReviewError: If the prompt was cancelled.
    """
    choices = [
        questionary.Choice(
            title=(f"{pairing.fixture.kickoff[:16]}  {pairing.fixture.title}  [{pairing.status}]"),
            value=index,
            checked=pairing.match is not None,
        )
        for index, pairing in enumerate(pairings)
    ]
    selected = _ask(
        questionary.checkbox(
            "Select fixtures to review (space toggles, enter confirms)", choices=choices
        ).ask()
    )
    return [pairings[index] for index in selected]


def _review_one(pairing: Pairing, contests: list[HyperliquidContest]) -> Pairing | None:
    """Review one fixture until the human accepts, skips or cancels.

    Args:
        pairing: Fixture being reviewed.
        contests: Contests offered when the human picks a triplet by hand.

    Returns:
        The accepted fixture, or ``None`` when it was skipped.

    Raises:
        ReviewError: If a prompt was cancelled.
    """
    while True:
        print_pairing(pairing)
        action = _ask(
            questionary.select(
                "What now?",
                choices=[ACCEPT, EDIT_TOKEN, CHOOSE_TRIPLET, SKIP],
            ).ask()
        )
        if action == ACCEPT:
            if pairing.match is None:
                logger.warning(
                    "{} has no Hyperliquid match; the card will be Polymarket-only",
                    pairing.fixture.slug,
                )
            return pairing
        if action == SKIP:
            logger.info("skipped {}", pairing.fixture.slug)
            return None
        if action == EDIT_TOKEN:
            pairing = _edit_token(pairing)
            continue
        try:
            pairing = _choose_triplet(pairing, contests)
        except MatchError as exc:
            logger.error("{}", exc)


def _edit_token(pairing: Pairing) -> Pairing:
    """Replace one Polymarket token id after checking it is a fresh asset id.

    Args:
        pairing: Fixture being reviewed.

    Returns:
        The fixture with one token replaced.

    Raises:
        ReviewError: If a prompt was cancelled.
    """
    choices = [
        questionary.Choice(title=f"{label} {side.upper()}", value=(key, side))
        for label, key, _polymarket, _hyperliquid in pairing.coin_rows()
        for side in SIDES
    ]
    key, side = _ask(questionary.select("Which token?", choices=choices).ask())
    current = getattr(pairing.fixture, key)
    others = set(_tokens(pairing)) - {getattr(current, side)}

    def _validate(value: str) -> bool | str:
        try:
            token = validate_asset_id(value.strip())
        except ExecutionError as exc:
            return str(exc)
        if token in others:
            return "token id already used by another slot"
        return True

    token_id = _ask(
        questionary.text(
            f"{OUTCOME_LABELS[key]} {side.upper()} token id",
            default=getattr(current, side),
            validate=_validate,
        ).ask()
    )
    updated = TokenSide(
        yes=token_id.strip() if side == "yes" else current.yes,
        no=token_id.strip() if side == "no" else current.no,
    )
    fixture = msgspec.structs.replace(pairing.fixture, **{key: updated})
    return msgspec.structs.replace(pairing, fixture=fixture)


def _choose_triplet(pairing: Pairing, contests: list[HyperliquidContest]) -> Pairing:
    """Let the human pick a Hyperliquid contest and map it onto the fixture.

    The pick is authoritative. When the participant names do not resolve, the
    human states which side is home instead of the choice being rejected by the
    same comparison that left the fixture unmatched.

    Args:
        pairing: Fixture being reviewed.
        contests: Every reconstructed contest.

    Returns:
        The fixture with the chosen triplet oriented onto its home/away slots.

    Raises:
        ReviewError: If a prompt was cancelled.
        MatchError: If no contest was loaded.
    """
    if not contests:
        raise MatchError("no Hyperliquid contests were loaded; rerun without --no-hyperliquid")
    current = pairing.match.start_id if pairing.match is not None else None
    choices = [
        questionary.Choice(
            title=f"{contest.start_id}  {contest.first} vs {contest.second}",
            value=contest.start_id,
        )
        for contest in contests
    ]
    default = next((choice for choice in choices if choice.value == current), None)
    start_id = _ask(
        questionary.select("Hyperliquid triplet", choices=choices, default=default).ask()
    )
    contest = contest_by_start_id(contests, start_id)
    home_first = resolve_orientation(contest, pairing.fixture)
    if home_first is None:
        picked = _ask(
            questionary.select(
                f"Triplet lists {contest.first} vs {contest.second}."
                f" Which side is home in {pairing.fixture.title}?",
                choices=[contest.first, contest.second],
            ).ask()
        )
        home_first = picked == contest.first
    match = match_from_contest(contest, pairing.fixture, home_first=home_first)
    return msgspec.structs.replace(
        pairing,
        status=MatchStatus.MATCHED,
        match=match,
        candidates=(),
    )
