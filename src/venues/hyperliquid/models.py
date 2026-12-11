"""Wire and stamped models for the Hyperliquid HIP-4 outcome L2 channels."""

from decimal import Decimal

from msgspec import Struct


class L2SubscribeRequest(Struct):
    """Subscription request for the HIP-4 l2 channel (snapshot + deltas)."""

    c: str
    type: str = "l2"


class L2BookSubscribeRequest(Struct):
    """Subscription request for the HIP-4 l2Book channel (periodic full snapshots)."""

    coin: str
    type: str = "l2Book"


class SubscribeMessage(Struct):
    """Top-level subscribe message wrapping a subscription request."""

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
    """Full order book snapshot payload (l2 ``data.s`` and l2Book ``data``)."""

    coin: str
    time: int
    levels: tuple[list[WsLevel], list[WsLevel]]


class DeltaLevel(Struct, frozen=True):
    """A single upsert operation in an l2 delta payload."""

    p: Decimal
    s: Decimal


class L2Delta(Struct):
    """Incremental book update payload (l2 ``data.u``)."""

    c: str
    t: int
    l: tuple[list[DeltaLevel], list[DeltaLevel]]  # noqa: E741 -- wire field name
    r: tuple[list[int], list[int]]


class L2Data(Struct):
    """Data payload of an l2 channel message."""

    s: WsBook | None = None
    u: L2Delta | None = None
    c: str | None = None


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
    """Incremental book update from the l2 channel, unwrapped from the envelope's ``data.u``."""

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
    """L2 snapshot stamped with transport metadata for replay and latency analysis."""

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedL2Update(L2Update, kw_only=True):
    """L2 delta stamped with transport metadata for replay and latency analysis."""

    conn_id: str
    seq_id: int
    received_ts_ms: int


class StampedL2BookSnapshot(L2BookSnapshot, kw_only=True):
    """L2Book snapshot stamped with transport metadata for replay and latency analysis."""

    conn_id: str
    seq_id: int
    received_ts_ms: int


WireEvent = L2Snapshot | L2Update | L2BookSnapshot
FeedEvent = StampedL2Snapshot | StampedL2Update | StampedL2BookSnapshot
