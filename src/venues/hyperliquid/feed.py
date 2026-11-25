"""Hyperliquid HIP-4 outcome L2 websocket feed client."""

import asyncio
import base64
import time
import zlib
from collections.abc import Sequence
from contextlib import suppress
from typing import Final
from uuid import uuid4

import msgspec
from loguru import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages
from src.venues.hyperliquid.book import HEALTH_LOG_INTERVAL_MS
from src.venues.hyperliquid.models import (
    FeedEvent,
    IgnoredEnvelope,
    L2BookEvent,
    L2BookSnapshot,
    L2BookSubscribeRequest,
    L2Delta,
    L2Snapshot,
    L2SubscribeRequest,
    L2Update,
    PingRequest,
    PongEvent,
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
    SubscribeMessage,
    SubscriptionResponseEvent,
    WireEnvelope,
    WireEvent,
    WsBook,
)

WS_URL: Final = "wss://api.hyperliquid.xyz/ws"
PING_INTERVAL_S: Final = 30.0
PONG_DEADLINE_S: Final = 2 * PING_INTERVAL_S
RECONNECT_START_S: Final = 2.0
RECONNECT_MAX_S: Final = 30.0
RECONNECT_MULTIPLIER: Final = 2.0
STABLE_CONNECTION_S: Final = 60.0
DEFLATE_WBITS: Final = -15
"""Raw DEFLATE (RFC 1951) window bits: no zlib or gzip wrapper on ``data.c``."""


class FeedProtocolError(Exception):
    """Raised when the venue answers with a message the feed cannot safely accept."""


class _AckSubscription(msgspec.Struct, frozen=True):
    """Subscription body of a ``subscriptionResponse`` envelope."""

    coin: str = ""


class _AckData(msgspec.Struct, frozen=True):
    """Data body of a ``subscriptionResponse`` envelope."""

    subscription: _AckSubscription | None = None


class _AckEnvelope(msgspec.Struct, frozen=True):
    """Minimal ``subscriptionResponse`` shape used to record acknowledged coins."""

    data: _AckData | None = None


class _CompressedSnapshot(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Snapshot wrapper inside a compressed ``l2`` body: ``{"s": {...}}``."""

    s: WsBook


def _snapshot_event(book: WsBook) -> L2Snapshot:
    """Unwrap a wire book payload into the stampable snapshot event.

    Args:
        book: Wire book whose ``levels`` is the best-first ``[bids, asks]`` pair.

    Returns:
        The unwrapped snapshot event.
    """
    return L2Snapshot(coin=book.coin, time=book.time, bids=book.levels[0], asks=book.levels[1])


def _decode_compressed(payload: str) -> L2Snapshot | L2Update | None:
    """Inflate and decode a compressed ``l2`` body into an unwrapped wire event.

    Args:
        payload: The ``data.c`` value, standard-alphabet base64 over a raw
            DEFLATE (RFC 1951) stream whose JSON is a delta or a book snapshot.

    Returns:
        The snapshot or delta the body carries, or None when the base64, the
        DEFLATE stream or the JSON shape cannot be applied. The venue has not
        promised which variant it compresses, so a bare ``L2Delta``, a
        ``{"s": {...}}`` snapshot wrapper and a bare ``WsBook`` are all accepted.
    """
    try:
        raw = zlib.decompress(base64.standard_b64decode(payload), DEFLATE_WBITS)
    except (ValueError, zlib.error):
        return None
    try:
        delta = msgspec.json.decode(raw, type=L2Delta)
    except msgspec.DecodeError:
        delta = None
    if delta is not None:
        return L2Update(coin=delta.c, time=delta.t, upserts=delta.l, removals=delta.r)
    try:
        wrapper = msgspec.json.decode(raw, type=_CompressedSnapshot)
    except msgspec.DecodeError:
        wrapper = None
    if wrapper is not None:
        return _snapshot_event(wrapper.s)
    try:
        book = msgspec.json.decode(raw, type=WsBook)
    except msgspec.DecodeError:
        return None
    return _snapshot_event(book)


def _now_ms() -> int:
    """Return the local epoch time in milliseconds.

    Returns:
        Current epoch milliseconds, matching the feed arrival-stamp convention.
    """
    return time.time_ns() // 1_000_000


def normalize_coin(arg: str) -> str:
    """Normalize an outcome encoding argument to its ``#<encoding>`` coin form.

    Args:
        arg: Raw argument, either ``<encoding>`` or ``#<encoding>``, where the
            encoding is ``10 * outcome_id + side``.

    Returns:
        The normalized coin, e.g. ``19251`` or ``#19251`` -> ``#19251``.

    Raises:
        ValueError: If the argument is not a non-negative integer encoding.
    """
    raw = arg.removeprefix("#")
    try:
        encoding = int(raw)
    except ValueError:
        raise ValueError(f"outcome encoding must be an integer: {arg!r}") from None
    if encoding < 0:
        raise ValueError(f"outcome encoding must be >= 0: {arg!r}")
    return f"#{encoding}"


def _encode_text(message: object) -> str:
    """Encode a message to JSON text, not bytes.

    Args:
        message: The msgspec Struct to encode.

    Returns:
        JSON text. The Hyperliquid server rejects binary websocket frames, so
        msgspec's bytes output must be decoded to a str before sending.
    """
    return msgspec.json.encode(message).decode("utf-8")


class L2Feed(Publisher):
    """Streams raw HIP-4 l2 and l2Book channel events for the given outcome coins."""

    PUBLISHES: ServiceMessages = (
        StampedL2Snapshot,
        StampedL2Update,
        StampedL2BookSnapshot,
    )

    def __init__(self, coins: Sequence[str], bus: EventBus) -> None:
        """Store the outcome coins to subscribe to and wire the feed to the bus.

        Args:
            coins: Outcome coins in encoded form (e.g. ``#19251``) to stream books for.
            bus: Event bus to publish stamped feed events to.

        Raises:
            ValueError: If no coins are given.
        """
        if not coins:
            raise ValueError("at least one outcome coin is required")
        super().__init__(bus)
        self._coins = list(coins)
        self._conn_id = ""
        self._seq_id = 0
        self._last_message_ts_ms = 0
        self._last_pong_ts_ms = 0
        self._last_book_ts_ms = 0
        self._acked_coins: set[str] = set()
        self._malformed_messages = 0
        self._undecodable_messages = 0
        self._compressed_messages = 0
        self._reconnects = 0
        self._last_health_ms = 0
        self._last_reported_drops = 0
        self._last_drop_sample = ""

    @property
    def last_message_ts_ms(self) -> int:
        """Epoch milliseconds of the most recent websocket message, or 0 before the first.

        Returns:
            Arrival timestamp of the newest message, including pongs and errors.
        """
        return self._last_message_ts_ms

    @property
    def last_book_ts_ms(self) -> int:
        """Venue milliseconds of the most recent l2 snapshot or delta, or 0 before the first.

        Returns:
            The ``time`` field of the newest book-bearing message.
        """
        return self._last_book_ts_ms

    @property
    def acked_coins(self) -> frozenset[str]:
        """Coins the venue acknowledged with a ``subscriptionResponse`` on this connection.

        Returns:
            Coins acknowledged since the current connection opened.
        """
        return frozenset(self._acked_coins)

    async def run(self) -> None:
        """Connect, subscribe and stream events until cancelled, reconnecting with backoff.

        On any websocket, OS-level or protocol failure the feed waits out an
        exponential backoff (reset after a stable connection) and resubscribes;
        the fresh l2 snapshot on reconnect rebuilds the book state. Each
        successful connection gets a fresh ``conn_id`` and restarts the
        ``seq_id`` counter at 0, so stamped events identify the connection they
        arrived on. A subscription error is a fatal connection error, never a
        warning that leaves a silently unsubscribed feed running.
        """
        backoff = RECONNECT_START_S
        while True:
            connected_at = time.monotonic()
            try:
                async with connect(WS_URL) as ws:
                    self._conn_id = uuid4().hex[:8]
                    self._seq_id = 0
                    now_ms = _now_ms()
                    self._last_message_ts_ms = now_ms
                    self._last_pong_ts_ms = now_ms
                    self._acked_coins.clear()
                    self._last_health_ms = 0
                    self._last_reported_drops = (
                        self._undecodable_messages + self._malformed_messages
                    )
                    logger.info("connected to {} conn={}", WS_URL, self._conn_id)
                    await self._subscribe(ws)
                    pinger = asyncio.create_task(self._ping_loop(ws))
                    try:
                        await self._stream(ws)
                    finally:
                        pinger.cancel()
                        with suppress(asyncio.CancelledError):
                            await pinger
            except FeedProtocolError as exc:
                logger.warning("feed protocol error; resubscribing: {}", exc)
            except (WebSocketException, OSError) as exc:
                logger.warning("disconnected: {}", exc)
            else:
                logger.warning("connection closed cleanly")
            if time.monotonic() - connected_at >= STABLE_CONNECTION_S:
                backoff = RECONNECT_START_S
            self._reconnects += 1
            logger.warning("reconnecting in {}s", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * RECONNECT_MULTIPLIER, RECONNECT_MAX_S)

    async def _subscribe(self, ws: ClientConnection) -> None:
        """Send the l2 delta and l2Book snapshot subscriptions for every coin.

        Args:
            ws: The websocket connection to subscribe on.
        """
        for coin in self._coins:
            await ws.send(_encode_text(SubscribeMessage(subscription=L2SubscribeRequest(c=coin))))
            await ws.send(
                _encode_text(SubscribeMessage(subscription=L2BookSubscribeRequest(coin=coin)))
            )
        logger.info(
            "subscribed l2+l2Book for {} coin(s): {}", len(self._coins), ", ".join(self._coins)
        )

    async def _ping_loop(self, ws: ClientConnection) -> None:
        """Send an application-level ping and require a pong within two intervals.

        Args:
            ws: The websocket connection to ping.

        A half-open connection accepts sends but silently stops delivering
        messages. When no pong has arrived within two ping intervals the socket
        is closed so the reconnect loop replaces it instead of leaving the feed
        looking alive.
        """
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await ws.send(_encode_text(PingRequest()))
            quiet_ms = _now_ms() - self._last_pong_ts_ms
            if quiet_ms >= int(PONG_DEADLINE_S * 1000):
                logger.warning(
                    "no pong from {} for {} ms (conn={}); closing to resubscribe",
                    WS_URL,
                    quiet_ms,
                    self._conn_id,
                )
                await ws.close(code=1000, reason="pong deadline")
                return

    async def _stream(self, ws: ClientConnection) -> None:
        """Decode and log every incoming feed message.

        Args:
            ws: The websocket connection to read from.

        The arrival timestamp is captured here, as close to the websocket read
        as possible and before any decoding, so it reflects transport latency.
        """
        async for raw in ws:
            received_ts_ms = time.time_ns() // 1_000_000
            self._handle(raw, received_ts_ms)

    def _handle(self, raw: str | bytes, received_ts_ms: int) -> None:
        """Decode one feed message, stamp its events and log/publish them.

        Args:
            raw: Raw websocket payload, a single JSON object.
            received_ts_ms: Arrival timestamp in epoch milliseconds, captured at
                websocket read.

        Pongs and subscription acks consume no sequence numbers; each decoded
        event takes the next ``seq_id`` in order. Every message, including a
        pong or an undecodable payload, advances the feed liveness stamp and
        drives the once-a-minute ``feed_health`` report.
        """
        self._last_message_ts_ms = received_ts_ms
        try:
            text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
            envelope = self._decode(text)
            if envelope is None:
                self._log_undecodable(text)
                return
            if isinstance(envelope, PongEvent):
                self._last_pong_ts_ms = received_ts_ms
            if isinstance(envelope, SubscriptionResponseEvent):
                self._record_ack(text)
            event = self._unwrap(envelope, text)
            if event is None:
                return
            self._last_book_ts_ms = event.time
            stamped = self._stamp(event, self._seq_id, received_ts_ms)
            self._seq_id += 1
            self._log_event(stamped)
            self.publish(stamped)
        finally:
            self._health_log(received_ts_ms)

    def _decode(self, text: str) -> WireEnvelope | None:
        """Decode a payload into a channel-tagged envelope.

        Args:
            text: Raw JSON text.

        Returns:
            The decoded envelope, or None when the payload matches no known shape.
        """
        try:
            return msgspec.json.decode(text, type=WireEnvelope)
        except msgspec.DecodeError:
            return None

    def _record_ack(self, text: str) -> None:
        """Record the coin acknowledged by a subscription-response envelope.

        Args:
            text: Raw JSON text of the subscription response.
        """
        try:
            ack = msgspec.json.decode(text, type=_AckEnvelope)
        except msgspec.DecodeError:
            logger.debug("subscription ack without a decodable body: {}", text[:120])
            return
        subscription = ack.data.subscription if ack.data is not None else None
        coin = subscription.coin if subscription is not None else ""
        if coin:
            self._acked_coins.add(coin)
        logger.debug("subscription ack: {} coin={}", text[:120], coin or "-")

    def _unwrap(self, envelope: WireEnvelope, text: str) -> WireEvent | None:
        """Convert a decoded envelope into a stampable wire event.

        A compressed ``data.c`` body is inflated and routed exactly like the
        plain ``data.s`` snapshot and ``data.u`` delta bodies.

        Args:
            envelope: Decoded channel-tagged envelope.
            text: Raw JSON text, used for warning messages.

        Returns:
            The unwrapped wire event, or None for control messages (pong, ack)
            and malformed l2 payloads, which consume no sequence number.
        """
        if isinstance(envelope, (PongEvent, SubscriptionResponseEvent)):
            return None
        if isinstance(envelope, L2BookEvent):
            return L2BookSnapshot(
                coin=envelope.data.coin,
                time=envelope.data.time,
                bids=envelope.data.levels[0],
                asks=envelope.data.levels[1],
            )
        data = envelope.data
        if data.c is not None:
            if data.s is not None or data.u is not None:
                self._record_drop(undecodable=False, text=text)
                return None
            event = _decode_compressed(data.c)
            if event is None:
                self._record_drop(undecodable=True, text=text)
            else:
                self._compressed_messages += 1
            return event
        snapshot = data.s
        delta = data.u
        if snapshot is not None and delta is not None:
            self._record_drop(undecodable=False, text=text)
            return None
        if snapshot is not None:
            return _snapshot_event(snapshot)
        if delta is not None:
            return L2Update(coin=delta.c, time=delta.t, upserts=delta.l, removals=delta.r)
        self._record_drop(undecodable=False, text=text)
        return None

    def _stamp(self, event: WireEvent, seq_id: int, received_ts_ms: int) -> FeedEvent:
        """Copy a wire event into its stamped subclass with transport metadata.

        Args:
            event: Unwrapped wire event, a pure exchange payload.
            seq_id: Per-connection sequence number of this event.
            received_ts_ms: Arrival timestamp in epoch milliseconds.

        Returns:
            The stamped event ready for logging and downstream dispatch.
        """
        if isinstance(event, L2Snapshot):
            return StampedL2Snapshot(
                coin=event.coin,
                time=event.time,
                bids=event.bids,
                asks=event.asks,
                conn_id=self._conn_id,
                seq_id=seq_id,
                received_ts_ms=received_ts_ms,
            )
        if isinstance(event, L2Update):
            return StampedL2Update(
                coin=event.coin,
                time=event.time,
                upserts=event.upserts,
                removals=event.removals,
                conn_id=self._conn_id,
                seq_id=seq_id,
                received_ts_ms=received_ts_ms,
            )
        return StampedL2BookSnapshot(
            coin=event.coin,
            time=event.time,
            bids=event.bids,
            asks=event.asks,
            conn_id=self._conn_id,
            seq_id=seq_id,
            received_ts_ms=received_ts_ms,
        )

    def _log_undecodable(self, text: str) -> None:
        """Count a message that matched no known shape and keep it for the report.

        Out-of-scope channels (e.g. trades) are ignored at debug level. A failed
        l2/l2Book decode is counted and reported by the next ``feed_health``
        warning instead of once per message. A server error, including a
        rejected subscription, is fatal for the connection because a feed that
        is not subscribed must reconnect rather than look healthy.

        Args:
            text: Raw JSON text of the message.

        Raises:
            FeedProtocolError: If the message is an error channel envelope.
        """
        try:
            ignored = msgspec.json.decode(text, type=IgnoredEnvelope)
        except msgspec.DecodeError:
            self._record_drop(undecodable=True, text=text)
            return
        if ignored.channel == "error":
            raise FeedProtocolError(f"venue error channel: {text[:200]}")
        if ignored.channel in {"l2", "l2Book"}:
            self._record_drop(undecodable=False, text=text)
        else:
            logger.debug("ignoring {} message", ignored.channel)

    def _record_drop(self, undecodable: bool, text: str) -> None:
        """Count one dropped message and retain its head for the next health report.

        A dropped message never logs on its own: at a few thousand drops a day a
        per-message warning is noise, so ``_health_log`` emits at most one
        ``WARNING`` per connection per interval while either counter advanced.

        Args:
            undecodable: True when the body could not be decoded at all, False
                when it decoded to a shape the l2 channel cannot apply.
            text: Raw JSON text of the message, truncated for the report.
        """
        if undecodable:
            self._undecodable_messages += 1
        else:
            self._malformed_messages += 1
        self._last_drop_sample = text[:120]

    def _health_log(self, now_ms: int) -> None:
        """Report feed counters at most once per connection per interval.

        Args:
            now_ms: Arrival timestamp of the message that triggered the check.

        One ``feed_health`` INFO line per interval answers "is the feed applying
        deltas?" from the log alone. When either drop counter advanced since the
        last report the interval also emits a single WARNING, so a payload the
        venue starts sending in a new shape cannot go unnoticed for days.
        """
        last_ms = self._last_health_ms
        if last_ms and now_ms - last_ms < HEALTH_LOG_INTERVAL_MS:
            return
        self._last_health_ms = now_ms
        drops = self._undecodable_messages + self._malformed_messages
        if drops > self._last_reported_drops:
            logger.warning(
                "dropped {} l2 message(s) on conn={} since the last report:"
                " undecodable={} malformed={}; last payload: {}",
                drops - self._last_reported_drops,
                self._conn_id,
                self._undecodable_messages,
                self._malformed_messages,
                self._last_drop_sample or "-",
            )
            self._last_reported_drops = drops
        logger.info(
            "feed_health venue=hyperliquid coins={} compressed={} undecodable={} malformed={}"
            " reconnects={}",
            len(self._coins),
            self._compressed_messages,
            self._undecodable_messages,
            self._malformed_messages,
            self._reconnects,
        )

    def _log_event(self, event: FeedEvent) -> None:
        """Retain the per-event hook while its DEBUG traces are disabled.

        Args:
            event: Stamped l2 snapshot, l2 delta or l2Book snapshot.

        The per-event DEBUG lines duplicate what the parquet sink records and
        add event-loop cost at live rates. Uncomment them for a local
        diagnosis.
        """
        # Per-event trace disabled: see the _log_event docstring.
        # stamp = f"conn={event.conn_id} seq={event.seq_id} received_ts={event.received_ts_ms}"
        # if isinstance(event, StampedL2Snapshot):
        #     logger.debug(
        #         "l2_snapshot {} coin={} ts={} bids={} asks={}",
        #         stamp,
        #         event.coin,
        #         event.time,
        #         len(event.bids),
        #         len(event.asks),
        #     )
        # elif isinstance(event, StampedL2Update):
        #     upserts = ", ".join(f"{op.p}/{op.s}" for side in event.upserts for op in side)
        #     removals = ", ".join(str(index) for side in event.removals for index in side)
        #     logger.debug(
        #         "l2_update {} coin={} ts={} up_b={} up_a={} rem_b={} rem_a={} up=[{}] rem=[{}]",
        #         stamp,
        #         event.coin,
        #         event.time,
        #         len(event.upserts[0]),
        #         len(event.upserts[1]),
        #         len(event.removals[0]),
        #         len(event.removals[1]),
        #         upserts,
        #         removals,
        #     )
        # else:
        #     logger.debug(
        #         "l2_book {} coin={} ts={} bids={} asks={}",
        #         stamp,
        #         event.coin,
        #         event.time,
        #         len(event.bids),
        #         len(event.asks),
        #     )
