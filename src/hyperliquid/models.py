"""Wire and stamped models for the Hyperliquid HIP-4 outcome L2 channels."""

from decimal import Decimal

from msgspec import Struct


class L2SubscribeRequest(Struct):
    """Subscription request for the HIP-4 l2 channel (snapshot + deltas).

    ``c`` is the outcome coin in encoded form, e.g. ``#19251``.
    """

    c: str
    type: str = "l2"


class L2BookSubscribeRequest(Struct):
    """Subscription request for the HIP-4 l2Book channel (periodic full snapshots).

    ``coin`` is the outcome coin in encoded form, e.g. ``#19251``.
    """

    coin: str
    type: str = "l2Book"


class SubscribeMessage(Struct):
    """Top-level subscribe message wrapping a subscription request.

    Hyperliquid requires subscriptions to be wrapped in a method envelope,
    unlike Polymarket's bare payload form.
    """

    subscription: L2SubscribeRequest | L2BookSubscribeRequest
    method: str = "subscribe"


class PingRequest(Struct):
    """Application-level keepalive ping; the server replies with a pong."""

    method: str = "ping"


class WsLevel(Struct, frozen=True):
    """A single price level as sent in l2 snapshot and l2Book payloads."""

    px: Decimal
    sz: Decimal
    n: int | None = None


class WsBook(Struct):
    """Full order book snapshot payload (l2 ``data.s`` and l2Book ``data``).

    ``levels`` is the two-element array ``[bids, asks]``, each side sorted
    best-first by the exchange.
    """

    coin: str
    time: int
    levels: tuple[list[WsLevel], list[WsLevel]]


class DeltaLevel(Struct, frozen=True):
    """A single upsert operation in an l2 delta payload.

    ``s`` is the new aggregate size; zero removes the level.
    """

    p: Decimal
    s: Decimal


class L2Delta(Struct):
    """Incremental book update payload (l2 ``data.u``).

    ``l`` is the two-element array of upserts ``[bids, asks]``, each ``{p, s}``.
    ``r`` is the two-element array of removal indices ``[bids, asks]``, positions
    in the pre-update sorted side (bids desc / asks asc, 0-based).
    """

    c: str
    t: int
    l: tuple[list[DeltaLevel], list[DeltaLevel]]  # noqa: E741 -- wire field name
    r: tuple[list[int], list[int]]


class L2Data(Struct):
    """Data payload of an l2 channel message: full snapshot under ``s`` or delta under ``u``."""

    s: WsBook | None = None
    u: L2Delta | None = None


class L2Event(Struct, tag_field="channel", tag="l2"):
    """Envelope of an l2 channel message carrying a snapshot or a delta."""

    data: L2Data


class L2BookEvent(Struct, tag_field="channel", tag="l2Book"):
    """Envelope of an l2Book channel message carrying a full book snapshot."""

    data: WsBook


class PongEvent(Struct, tag_field="channel", tag="pong"):
    """Keepalive reply to our ping; control message that consumes no sequence number."""


class SubscriptionResponseEvent(Struct, tag_field="channel", tag="subscriptionResponse"):
    """Subscription ack; control message that consumes no sequence number."""


class IgnoredEnvelope(Struct):
    """Envelope matching any out-of-scope channel we intentionally ignore."""

    channel: str


WireEnvelope = L2Event | L2BookEvent | PongEvent | SubscriptionResponseEvent


class L2Snapshot(Struct):
    """Full book snapshot from the l2 channel, unwrapped from the envelope's ``data.s``."""

    coin: str
    time: int
    bids: list[WsLevel]
    asks: list[WsLevel]


class L2Update(Struct):
    """Incremental book update from the l2 channel, unwrapped from the envelope's ``data.u``.

    ``upserts`` is the two-element array ``[bids, asks]`` of price-level upserts.
    ``removals`` is the two-element array ``[bids, asks]`` of removal indices into
    the pre-update sorted side (bids desc / asks asc, 0-based).
    """

    coin: str
    time: int
    upserts: tuple[list[DeltaLevel], list[DeltaLevel]]
    removals: tuple[list[int], list[int]]


class L2BookSnapshot(Struct):
    """Full book snapshot from the l2Book channel, unwrapped from the envelope's ``data``."""

    coin: str
    time: int
    bids: list[WsLevel]
    asks: list[WsLevel]


class StampedL2Snapshot(L2Snapshot, kw_only=True):
    """L2 snapshot stamped with transport metadata for replay and latency analysis.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedL2Update(L2Update, kw_only=True):
    """L2 delta stamped with transport metadata for replay and latency analysis.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedL2BookSnapshot(L2BookSnapshot, kw_only=True):
    """L2Book snapshot stamped with transport metadata for replay and latency analysis.

    The exchange never sends these fields; the feed attaches them on arrival,
    so wire decode targets stay pure exchange payloads.
    """

    conn_id: str
    seq_id: int
    received_ts_ms: int


class Level(Struct, frozen=True):
    """A single order book price level."""

    price: Decimal
    size: Decimal


class OutcomeBook(Struct):
    """Full order book state for one outcome coin, published on the event bus after every update.

    Bids are sorted by price descending, asks ascending, so index 0 is the
    top of book on each side. The transport stamps are copied from the
    triggering feed event.
    """

    coin: str
    bids: list[Level]
    asks: list[Level]
    timestamp_ms: int
    conn_id: str
    seq_id: int
    received_ts_ms: int


WireEvent = L2Snapshot | L2Update | L2BookSnapshot
FeedEvent = StampedL2Snapshot | StampedL2Update | StampedL2BookSnapshot
