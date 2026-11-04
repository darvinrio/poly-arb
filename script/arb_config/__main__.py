"""CLI entry point for the interactive arb config generator.

``discover`` fetches upcoming three-way soccer fixtures from Polymarket Gamma
and matches each to a Hyperliquid three-way contest reconstructed from
consecutive ``outcomeMeta`` ids. ``--list`` then prints every fixture with its
six labelled Polymarket tokens, CLOB metadata URLs and the matching Hyperliquid
coins. The interactive review is added in a later task of spec 016; until then a
run without ``--list`` refuses instead of pretending to review anything.
"""

from datetime import UTC, datetime
from typing import Final

import httpx
import typer
from loguru import logger
from rich import box
from rich.console import Console
from rich.table import Table

from script.arb_config.gamma import (
    DiscoveryError,
    collect_fixtures,
    event_url,
    fetch_events,
    make_client,
    metadata_url,
)
from script.arb_config.models import (
    Fixture,
    HyperliquidContest,
    MatchStatus,
    Pairing,
    SkippedEvent,
)
from script.arb_config.outcomes import (
    HyperliquidError,
    build_contests,
    fetch_outcome_meta,
    pair_fixtures,
)
from script.arb_config.outcomes import make_client as make_info_client
from src.common.logs import setup_logging

USAGE_HINT: Final[str] = (
    "uv run arb-config discover --list [--days 7] [--tag soccer] [--limit N]"
    " [--show-skipped] [--no-hyperliquid]"
)
"""The only action implemented in the discovery stage."""

_MAX_SKIPPED_ROWS: Final[int] = 30
"""Skipped events shown before the remainder is summarised as a count."""

_SKIPPED_PREVIEW: Final[int] = 3
"""Skipped reasons shown inline even without ``--show-skipped``."""

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Discover soccer fixtures and generate script.arb_exec configs.",
)
"""Typer application hosting the ``discover`` and ``build`` commands."""

console = Console()
"""Shared rich console for the human-readable fixture listing."""


@app.callback()
def _root() -> None:
    """Manage Polymarket/Hyperliquid match cards and arb_exec configs."""


def _print_fixture_listing(pairing: Pairing) -> None:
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
        if hyperliquid is None:
            table.add_row(
                label, "YES", polymarket.yes, "[dim]—[/dim]", metadata_url(polymarket.yes)
            )
            table.add_row(label, "NO", polymarket.no, "[dim]—[/dim]", metadata_url(polymarket.no))
            continue
        table.add_row(
            label,
            "YES",
            polymarket.yes,
            hyperliquid.yes,
            metadata_url(polymarket.yes),
        )
        table.add_row(
            label,
            "NO",
            polymarket.no,
            hyperliquid.no,
            metadata_url(polymarket.no),
        )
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
        help="Print discovered fixtures with labelled tokens and metadata URLs",
    ),
) -> None:
    """Fetch upcoming soccer fixtures and print their six labelled tokens."""
    setup_logging("arb_config")
    if not list_only:
        logger.error("interactive review is not implemented yet; run: {}", USAGE_HINT)
        raise typer.Exit(1)
    fixtures, skipped = _discover_fixtures(tag=tag, days=days)
    contests = _hyperliquid_contests(enabled=not no_hyperliquid)
    pairings = pair_fixtures(fixtures, contests)
    shown = pairings if limit == 0 else pairings[:limit]
    for pairing in shown:
        _print_fixture_listing(pairing)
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


def main() -> None:
    """Run the typer application."""
    app()


if __name__ == "__main__":
    main()
