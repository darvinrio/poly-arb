"""CLI entry point for the interactive arb config generator.

``discover`` fetches upcoming three-way soccer fixtures from Polymarket Gamma
and matches each to a Hyperliquid three-way contest reconstructed from
consecutive ``outcomeMeta`` ids. ``--list`` prints every fixture with its six
labelled Polymarket tokens, CLOB metadata URLs and the matching Hyperliquid
coins without writing anything; a bare run selects fixtures with arrow keys,
reviews them one at a time and writes one match card per accepted fixture under
``script/arb_config/matches/``. ``--yes`` accepts every matched fixture without
prompting, which is the only non-interactive way to write cards.

The offline ``build`` command is added in a later task of spec 016.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import httpx
import typer
from loguru import logger
from rich.console import Console

from script.arb_config import review
from script.arb_config.gamma import (
    DiscoveryError,
    collect_fixtures,
    fetch_events,
    make_client,
)
from script.arb_config.models import Fixture, HyperliquidContest, SkippedEvent
from script.arb_config.outcomes import (
    HyperliquidError,
    build_contests,
    fetch_outcome_meta,
    pair_fixtures,
)
from script.arb_config.outcomes import make_client as make_info_client
from src.common.logs import setup_logging

USAGE_HINT: Final[str] = (
    "uv run arb-config discover [--list] [--days 7] [--tag soccer] [--limit N]"
    " [--show-skipped] [--no-hyperliquid] [--yes] [--force] [--matches-dir DIR]"
)
"""The full discovery surface, printed when a run cannot proceed."""

_SKIPPED_PREVIEW: Final[int] = 3
"""Skipped reasons shown inline even without ``--show-skipped``."""

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Discover soccer fixtures and generate script.arb_exec configs.",
)
"""Typer application hosting the ``discover`` and ``build`` commands."""

console = Console()
"""Shared rich console for the human-readable run summary."""


@app.callback()
def _root() -> None:
    """Manage Polymarket/Hyperliquid match cards and arb_exec configs."""


def _print_skipped(skipped: list[SkippedEvent], *, show_all: bool) -> None:
    """Print why soccer events were not classified as three-way fixtures.

    Args:
        skipped: Events rejected by :func:`collect_fixtures`.
        show_all: When true, list every skipped event; otherwise only a short
            preview and the total count.
    """
    if not skipped:
        return
    console.print()
    console.print(f"[yellow]{len(skipped)} soccer event(s) skipped[/yellow]")
    shown = skipped if show_all else skipped[:_SKIPPED_PREVIEW]
    for event in shown:
        console.print(f"  [dim]{event.slug}[/dim]: {event.reason}")
    if not show_all and len(skipped) > len(shown):
        console.print(f"  … {len(skipped) - len(shown)} more (--show-skipped to list all)")


def _discover_fixtures(*, tag: str, days: int) -> tuple[list[Fixture], list[SkippedEvent]]:
    """Fetch the Gamma window and classify every event.

    Args:
        tag: Gamma tag slug.
        days: Days ahead to include.

    Returns:
        Fixtures sorted by kickoff and skipped events in page order.

    Raises:
        typer.Exit: Exit 1 when Gamma cannot be read or the window is empty.
    """
    try:
        with make_client() as client:
            events = fetch_events(client, tag=tag, days=days, now=datetime.now(UTC))
    except (DiscoveryError, httpx.HTTPError) as exc:
        logger.error("{}", exc)
        raise typer.Exit(1) from None
    fixtures, skipped = collect_fixtures(events)
    if not fixtures:
        logger.error("no three-way moneyline fixtures found in the next {} day(s)", days)
        raise typer.Exit(1)
    return fixtures, skipped


def _hyperliquid_contests(*, enabled: bool) -> list[HyperliquidContest]:
    """Fetch and reconstruct the Hyperliquid three-way contests.

    Args:
        enabled: When false, skip the network call and return no contests.

    Returns:
        Contests in outcome-id order, empty when disabled.

    Raises:
        typer.Exit: Exit 1 when the catalogue cannot be read.
    """
    if not enabled:
        return []
    try:
        with make_info_client() as client:
            outcomes = fetch_outcome_meta(client)
    except HyperliquidError as exc:
        logger.error("{}; rerun with --no-hyperliquid to list without matching", exc)
        raise typer.Exit(1) from None
    contests = build_contests(outcomes)
    logger.info("reconstructed {} Hyperliquid three-way contest(s)", len(contests))
    return contests


@app.command()
def discover(
    days: int = typer.Option(7, "--days", "-d", min=1, max=60, help="Days ahead to include"),
    tag: str = typer.Option("soccer", "--tag", help="Gamma tag slug"),
    limit: int = typer.Option(0, "--limit", min=0, help="Print at most N fixtures (0 = all)"),
    show_skipped: bool = typer.Option(False, "--show-skipped", help="List every skipped event"),
    no_hyperliquid: bool = typer.Option(
        False,
        "--no-hyperliquid",
        help="Skip the Hyperliquid outcomeMeta fetch and matching",
    ),
    list_only: bool = typer.Option(
        False,
        "--list",
        help="Print discovered fixtures without reviewing or writing cards",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite existing match cards"),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Accept every matched fixture without prompting (writes cards)",
    ),
    matches_dir: str = typer.Option(
        "script/arb_config/matches",
        "--matches-dir",
        help="Directory for one match card per reviewed fixture",
    ),
) -> None:
    """Fetch upcoming soccer fixtures, then list or review them."""
    setup_logging("arb_config")
    fixtures, skipped = _discover_fixtures(tag=tag, days=days)
    contests = _hyperliquid_contests(enabled=not no_hyperliquid)
    pairings = pair_fixtures(fixtures, contests)
    card_dir = Path(matches_dir)

    if list_only:
        shown = pairings if limit == 0 else pairings[:limit]
        for pairing in shown:
            review.print_pairing(pairing)
        _print_skipped(skipped, show_all=show_skipped)
        matched = sum(1 for pairing in pairings if pairing.match is not None)
        console.print()
        console.print(
            f"[green]{len(pairings)} three-way fixture(s) in the next {days} day(s)[/green]"
            + (
                f", {matched} matched to Hyperliquid"
                if not no_hyperliquid
                else ", Hyperliquid matching skipped"
            )
            + (f"; showing {len(shown)}" if len(shown) != len(pairings) else "")
        )
        return

    try:
        outcome = review.review_pairings(
            pairings,
            contests=contests,
            matches_dir=card_dir,
            force=force,
            accept_all=yes,
        )
    except review.ReviewError as exc:
        logger.error("{}", exc)
        raise typer.Exit(1) from None
    _print_skipped(skipped, show_all=show_skipped)
    console.print()
    console.print(
        f"[green]{outcome.accepted} match card(s) written[/green]"
        f" to {card_dir}; {outcome.skipped} skipped, {outcome.failed} failed"
    )
    for path in outcome.written:
        console.print(f"  {path}")
    if outcome.failed:
        raise typer.Exit(1)


def main() -> None:
    """Run the typer application."""
    app()


if __name__ == "__main__":
    main()
