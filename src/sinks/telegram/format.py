"""Pure Telegram text rendering shared by the arb alert formatters.

The helpers here know nothing about configs, credentials or the Bot API: they
take resolved leg values, render fixed-width columns and escape the result for
Telegram's ``parse_mode=HTML``. Callers put the returned ``<pre>`` block under
their own escaped header line.
"""

import html
from collections.abc import Sequence
from decimal import Decimal
from typing import Final, NamedTuple

NAME_WIDTH: Final[int] = 18
"""Width of the outcome-name column; longer names get an ellipsis."""

VENUE_LABELS: Final[dict[str, str]] = {"polymarket": "PM", "hyperliquid": "HL"}
"""Short venue labels used in the table's ``v`` column."""

NO_VALUE: Final[str] = "-"
"""Placeholder for a value the event does not carry."""

PRICE_DECIMALS: Final[int] = 4
"""Fixed decimal places for quoted prices."""

AMOUNT_DECIMALS: Final[int] = 2
"""Fixed decimal places for shares and USD notionals."""

_HEADER: Final[str] = "name               v    price   shares      usd book_lat"
_TOTAL_NAME: Final[str] = "TOTAL"
_ELLIPSIS: Final[str] = "…"


class LegRow(NamedTuple):
    """One table leg, with numeric values left unformatted until rendering."""

    name: str
    venue: str
    price: Decimal | None
    shares: Decimal | None
    usd: Decimal | None
    book_latency_ms: int | None
    blank_price: bool = False


def escape_text(text: str) -> str:
    """Escape dynamic text for a Telegram HTML message.

    Args:
        text: Plain text that may contain ``&``, ``<`` or ``>``.

    Returns:
        The same text with HTML-significant characters escaped.
    """
    return html.escape(text, quote=False)


def venue_label(venue: str) -> str:
    """Map a venue to its two-letter table label.

    Args:
        venue: Venue name from an event or a resolved config.

    Returns:
        ``PM``/``HL`` for known venues, or an uppercase prefix for anything else.
    """
    return VENUE_LABELS.get(venue, venue.upper()[:2])


def _amount(value: Decimal | None, decimals: int) -> str:
    """Format one optional decimal at a fixed precision.

    Args:
        value: Value to format, or None when unknown.
        decimals: Number of decimal places.

    Returns:
        The fixed-precision text, or ``-`` for an unknown value.
    """
    return NO_VALUE if value is None else f"{value:.{decimals}f}"


def _row_text(row: LegRow) -> str:
    """Render one padded, unescaped table row.

    Args:
        row: Leg values to render.

    Returns:
        A fixed-width row with all six columns populated.
    """
    name = row.name
    if len(name) > NAME_WIDTH:
        name = f"{name[: NAME_WIDTH - len(_ELLIPSIS)]}{_ELLIPSIS}"
    latency = NO_VALUE if row.book_latency_ms is None else f"{row.book_latency_ms}ms"
    price = "" if row.blank_price else _amount(row.price, PRICE_DECIMALS)
    return (
        f"{name:<{NAME_WIDTH}} {row.venue:>2} "
        f"{price:>8} "
        f"{_amount(row.shares, AMOUNT_DECIMALS):>9} "
        f"{_amount(row.usd, AMOUNT_DECIMALS):>8} "
        f"{latency:>9}"
    )


def render_leg_table(
    rows: Sequence[LegRow],
    *,
    total_shares: Decimal | None,
    total_usd: Decimal | None,
    total_latency_ms: int | None = None,
) -> str:
    """Render one row per leg plus a ``TOTAL`` row inside a ``<pre>`` block.

    Args:
        rows: Legs in display order, already named and venue-labelled.
        total_shares: Pair size used on every unit-weight leg.
        total_usd: Sum of the legs' notionals.
        total_latency_ms: Slowest book latency, or None when legs carry none.

    Returns:
        The escaped table, ready to append to a Telegram HTML message.
    """
    total = LegRow(
        name=_TOTAL_NAME,
        venue="",
        price=None,
        shares=total_shares,
        usd=total_usd,
        book_latency_ms=total_latency_ms,
        blank_price=True,
    )
    lines = (_HEADER, *(_row_text(row) for row in rows), _row_text(total))
    return "\n".join(("<pre>", *(escape_text(line) for line in lines), "</pre>"))
