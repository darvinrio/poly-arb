"""Venue-agnostic models shared across feed, book and strategy layers."""

from decimal import Decimal
from typing import Literal

from msgspec import Struct

Venue = Literal["polymarket", "hyperliquid"]
"""Venues whose order books we ingest."""

POLYMARKET: Literal["polymarket"] = "polymarket"
"""Venue constant for Polymarket; use instead of a raw string literal."""

HYPERLIQUID: Literal["hyperliquid"] = "hyperliquid"
"""Venue constant for Hyperliquid; use instead of a raw string literal."""


class BookLevel(Struct, frozen=True):
    """A single order book price level in the standardized book."""

    price: Decimal
    size: Decimal


class Book(Struct):
    """Full order book state for one asset on one venue, published on the event bus.

    Bids are sorted by price descending, asks ascending, so index 0 is the
    top of book on each side. The transport stamps are copied from the
    triggering feed event. ``asset_id`` is the venue's native instrument
    identifier (Polymarket ERC-1155 token id, Hyperliquid outcome coin).
    """

    venue: Venue
    asset_id: str
    bids: list[BookLevel]
    asks: list[BookLevel]
    timestamp_ms: int
    conn_id: str
    seq_id: int
    received_ts_ms: int


class IntMessage(Struct):
    """Int Message."""

    value: int


class StringMessage(Struct):
    """String Message."""

    value: str
