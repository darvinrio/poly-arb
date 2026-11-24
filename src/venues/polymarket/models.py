"""Wire models for the Polymarket CLOB market channel."""

from decimal import Decimal
from typing import Literal

from msgspec import Struct


class SubscribeRequest(Struct):
    """Subscription request for the CLOB market channel."""

    assets_ids: list[str]
    type: str = "market"


class Level(Struct, frozen=True):
    """A single order book price level."""

    price: Decimal
    size: Decimal


class BookEvent(Struct, tag_field="event_type", tag="book"):
    """Full order book snapshot for one asset."""

    asset_id: str
    timestamp: str
    bids: list[Level]
    asks: list[Level]
    market: str | None = None
    hash: str | None = None
    best_bid: str | None = None
    best_ask: str | None = None


class PriceChange(Struct, frozen=True):
    """A single aggregate size change at one price level of one asset."""

    asset_id: str
    price: Decimal
    side: Literal["BUY", "SELL"]
    size: Decimal
    hash: str | None = None
    best_bid: str | None = None
    best_ask: str | None = None


class PriceChangeEvent(Struct, tag_field="event_type", tag="price_change"):
    """Aggregate size changes across one or more assets' order books."""

    market: str
    timestamp: str
    price_changes: list[PriceChange]


class TickSizeChangeEvent(Struct, tag_field="event_type", tag="tick_size_change"):
    """A market's minimum price increment moved to a new value."""

    asset_id: str
    market: str
    old_tick_size: str
    new_tick_size: str
    timestamp: str


class StampedBookEvent(BookEvent, kw_only=True):
    """Book snapshot stamped with transport metadata for replay and latency analysis.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedPriceChangeEvent(PriceChangeEvent, kw_only=True):
    """Price change event stamped with transport metadata for replay and latency analysis.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedTickSizeChangeEvent(TickSizeChangeEvent, kw_only=True):
    """Tick size change event stamped with transport metadata for replay and latency.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class IgnoredEvent(Struct):
    """Envelope matching any out-of-scope event type we intentionally ignore."""

    event_type: str


FeedEvent = StampedBookEvent | StampedPriceChangeEvent
"""Book-state events the per-asset book service consumes."""

PublishedFeedEvent = FeedEvent | StampedTickSizeChangeEvent
"""Every stamped event the feed publishes, including tick size changes."""

WireEvent = BookEvent | PriceChangeEvent | TickSizeChangeEvent
