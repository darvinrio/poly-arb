"""CLI entry point for the interactive arb config generator.

``discover`` fetches upcoming three-way soccer fixtures from Polymarket Gamma
and, in this stage, prints every fixture with its six labelled tokens and the
CLOB metadata URL for each. The Hyperliquid match and the interactive review are
added in later tasks of spec 016; until then a run without ``--list`` refuses
instead of pretending to review anything.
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
from script.arb_config.models import Fixture, SkippedEvent
from src.common.logs import setup_logging

USAGE_HINT: Final[str] = (
    "uv run arb-config discover --list [--days 7] [--tag soccer] [--limit N] [--show-skipped]"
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


def _print_fixture_listing(fixture: Fixture) -> None:
    """Print one fixture's six labelled Polymarket tokens and metadata URLs.

    Args:
        fixture: Classified three-way fixture.
    """
    console.print()
    console.print(f"[bold]{fixture.title}[/bold]  [cyan]{fixture.kickoff}[/cyan]")
    console.print(f"  slug: {fixture.slug}  neg_risk: {fixture.neg_risk}")
    console.print(f"  event: {event_url(fixture.slug)}")
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("Outcome", style="bold", no_wrap=True)
    table.add_column("Side", no_wrap=True)
    table.add_column("Polymarket token")
    table.add_column("Metadata API", overflow="fold")
    for label, _key, tokens in fixture.outcome_rows():
        table.add_row(label, "YES", tokens.yes, metadata_url(tokens.yes))
        table.add_row(label, "NO", tokens.no, metadata_url(tokens.no))
    console.print(table)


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


@app.command()
def discover(
    days: int = typer.Option(7, "--days", "-d", min=1, max=60, help="Days ahead to include"),
    tag: str = typer.Option("soccer", "--tag", help="Gamma tag slug"),
    limit: int = typer.Option(0, "--limit", min=0, help="Print at most N fixtures (0 = all)"),
    show_skipped: bool = typer.Option(False, "--show-skipped", help="List every skipped event"),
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
    shown = fixtures if limit == 0 else fixtures[:limit]
    for fixture in shown:
        _print_fixture_listing(fixture)
    _print_skipped(skipped, show_all=show_skipped)
    console.print()
    console.print(
        f"[green]{len(fixtures)} three-way fixture(s) in the next {days} day(s)[/green]"
        + (f"; showing {len(shown)}" if len(shown) != len(fixtures) else "")
    )


def main() -> None:
    """Run the typer application."""
    app()


if __name__ == "__main__":
    main()
