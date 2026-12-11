"""Polymarket CLOB market websocket feed client."""

import asyncio
import time
from collections.abc import Sequence
from contextlib import suppress
from typing import Final
from uuid import uuid4

import msgspec
from loguru import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.venues.polymarket.book import ClobBookResync
from src.venues.polymarket.models import (
    BookEvent,
    PublishedFeedEvent,
    StampedBookEvent,
    StampedPriceChangeEvent,
    StampedTickSizeChangeEvent,
    SubscribeRequest,
    TickSizeChangeEvent,
    WireEvent,
)

WS_URL: Final = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PING_INTERVAL_S: Final = 10.0
PONG_DEADLINE_S: Final = 2 * PING_INTERVAL_S
RECONNECT_START_S: Final = 1.0
RECONNECT_MAX_S: Final = 30.0
RECONNECT_MULTIPLIER: Final = 2.0
STABLE_CONNECTION_S: Final = 60.0


class FeedProtocolError(Exception):
    """Raised when the venue sends a message the feed cannot safely accept."""


class _EventTag(msgspec.Struct, frozen=True):
    """Minimal envelope shape used to classify one raw feed item."""

    event_type: str = ""
    channel: str = ""
    message: str = ""
    asset_id: str = ""


def _now_ms() -> int:
    """Return the local epoch time in milliseconds."""
    return time.time_ns() // 1_000_000


class ClobMarketFeed(Publisher, Subscriber):
    """Streams raw CLOB market channel events for the given assets."""

    SUBSCRIBES_TO: ServiceMessages = (ClobBookResync,)

    PUBLISHES: ServiceMessages = (
        StampedBookEvent,
        StampedPriceChangeEvent,
        StampedTickSizeChangeEvent,
        ClobBookResync,
    )

    def __init__(self, asset_ids: Sequence[str], bus: EventBus) -> None:
        """Store the asset ids to subscribe to and wire the feed to the bus."""
        if not asset_ids:
            raise ValueError("at least one asset id is required")
        super().__init__(bus)
        self._asset_ids = list(asset_ids)
        self._conn_id = ""
        self._seq_id = 0
        self._last_message_ts_ms = 0
        self._last_pong_ts_ms = 0
        self._last_book_ts_ms = 0
        self._acked_assets: set[str] = set()
        self._resync: asyncio.Queue[ClobBookResync] = self.subscribe({ClobBookResync})

    @property
    def last_message_ts_ms(self) -> int:
        """Epoch milliseconds of the most recent websocket message, or 0 before the first."""
        return self._last_message_ts_ms

    @property
    def last_book_ts_ms(self) -> int:
        """Venue milliseconds of the most recent ``book`` event, or 0 before the first."""
        return self._last_book_ts_ms

    @property
    def acked_assets(self) -> frozenset[str]:
        """Assets that delivered data on the current connection."""
        return frozenset(self._acked_assets)

    async def run(self) -> None:
        """Connect, subscribe and stream events until cancelled, reconnecting with backoff."""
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
                    self._acked_assets.clear()
                    self._drain_resync()
                    logger.info("connected to {} conn={}", WS_URL, self._conn_id)
                    await self._subscribe(ws)
                    pinger = asyncio.create_task(self._ping_loop(ws))
                    resyncer = asyncio.create_task(self._resync_loop(ws))
                    try:
                        await self._stream(ws)
                    finally:
                        pinger.cancel()
                        resyncer.cancel()
                        with suppress(asyncio.CancelledError):
                            await pinger
                        with suppress(asyncio.CancelledError):
                            await resyncer
            except FeedProtocolError as exc:
                logger.warning("feed protocol error; resubscribing: {}", exc)
            except (WebSocketException, OSError) as exc:
                logger.warning("disconnected: {}", exc)
            else:
                logger.warning("connection closed cleanly")
            if time.monotonic() - connected_at >= STABLE_CONNECTION_S:
                backoff = RECONNECT_START_S
            logger.warning("reconnecting in {}s", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * RECONNECT_MULTIPLIER, RECONNECT_MAX_S)

    def _drain_resync(self) -> None:
        """Discard resync requests left over from the previous connection."""
        while not self._resync.empty():
            self._resync.get_nowait()

    async def _subscribe(self, ws: ClientConnection) -> None:
        """Send the market-channel subscription request."""
        await ws.send(msgspec.json.encode(SubscribeRequest(assets_ids=self._asset_ids)))
        logger.info(
            "subscribed to {} asset(s): {}", len(self._asset_ids), ", ".join(self._asset_ids)
        )

    async def _ping_loop(self, ws: ClientConnection) -> None:
        """Send a text PING every interval and enforce the PONG deadline."""
        deadline_ms = int(PONG_DEADLINE_S * 1000)
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await ws.send("PING")
            now_ms = _now_ms()
            pong_quiet_ms = now_ms - self._last_pong_ts_ms
            message_quiet_ms = now_ms - self._last_message_ts_ms
            if pong_quiet_ms >= deadline_ms or message_quiet_ms >= deadline_ms:
                logger.warning(
                    "no pong/message from {} for {} ms (conn={}); closing to resubscribe",
                    WS_URL,
                    max(pong_quiet_ms, message_quiet_ms),
                    self._conn_id,
                )
                await ws.close(code=1000, reason="pong deadline")
                return

    async def _resync_loop(self, ws: ClientConnection) -> None:
        """Close the socket when the book service loses a verifiable baseline."""
        event = await self._resync.get()
        logger.warning("book resync requested ({}); closing to resubscribe", event.reason)
        await ws.close(code=1000, reason="book resync")

    async def _stream(self, ws: ClientConnection) -> None:
        """Decode and log every incoming feed message."""
        async for raw in ws:
            received_ts_ms = time.time_ns() // 1_000_000
            self._handle(raw, received_ts_ms)

    def _handle(self, raw: str | bytes, received_ts_ms: int) -> None:
        """Decode one feed message, stamp its events and log/publish them."""
        self._last_message_ts_ms = received_ts_ms
        text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
        if text == "PONG":
            self._last_pong_ts_ms = received_ts_ms
            logger.debug("pong")
            return
        try:
            events = self._decode_events(text)
        except FeedProtocolError as exc:
            self._request_resync(str(exc))
            raise
        for event in events:
            stamped = self._stamp(event, self._seq_id, received_ts_ms)
            self._seq_id += 1
            self._log_event(stamped)
            self.publish(stamped)

    def _request_resync(self, reason: str) -> None:
        """Publish a resync request covering every subscribed asset."""
        logger.warning(
            "requesting clob resubscribe for {} asset(s): {}", len(self._asset_ids), reason
        )
        self.publish(ClobBookResync(assets=tuple(self._asset_ids), reason=reason))

    def _stamp(self, event: WireEvent, seq_id: int, received_ts_ms: int) -> PublishedFeedEvent:
        """Copy a wire event into its stamped subclass with transport metadata."""
        if isinstance(event, BookEvent):
            self._acked_assets.add(event.asset_id)
            self._last_book_ts_ms = _parse_ms(event.timestamp)
            return StampedBookEvent(
                asset_id=event.asset_id,
                timestamp=event.timestamp,
                bids=event.bids,
                asks=event.asks,
                market=event.market,
                hash=event.hash,
                best_bid=event.best_bid,
                best_ask=event.best_ask,
                conn_id=self._conn_id,
                seq_id=seq_id,
                received_ts_ms=received_ts_ms,
            )
        if isinstance(event, TickSizeChangeEvent):
            self._acked_assets.add(event.asset_id)
            return StampedTickSizeChangeEvent(
                asset_id=event.asset_id,
                market=event.market,
                old_tick_size=event.old_tick_size,
                new_tick_size=event.new_tick_size,
                timestamp=event.timestamp,
                conn_id=self._conn_id,
                seq_id=seq_id,
                received_ts_ms=received_ts_ms,
            )
        for change in event.price_changes:
            if change.asset_id in self._asset_ids:
                self._acked_assets.add(change.asset_id)
        return StampedPriceChangeEvent(
            market=event.market,
            timestamp=event.timestamp,
            price_changes=event.price_changes,
            conn_id=self._conn_id,
            seq_id=seq_id,
            received_ts_ms=received_ts_ms,
        )

    def _decode_events(self, text: str) -> list[WireEvent]:
        """Decode a payload into wire events, accepting single-object or array-wrapped form."""
        if text.lstrip().startswith("["):
            try:
                raws = msgspec.json.decode(text, type=list[msgspec.Raw])
            except msgspec.DecodeError:
                raise FeedProtocolError(f"malformed batch: {text[:200]}") from None
        else:
            raws = [msgspec.Raw(text.encode("utf-8"))]
        events: list[WireEvent] = []
        for raw in raws:
            events.extend(self._decode_item(raw))
        return events

    def _decode_item(self, raw: msgspec.Raw) -> list[WireEvent]:
        """Classify and decode one raw feed item."""
        try:
            tag = msgspec.json.decode(raw, type=_EventTag)
        except msgspec.DecodeError:
            raise FeedProtocolError(f"malformed feed item: {raw!r:.200}") from None
        if tag.channel == "error" or tag.event_type == "error":
            scope = f" asset={tag.asset_id[:16]}" if tag.asset_id else ""
            raise FeedProtocolError(f"venue error{scope}: {tag.message[:200]}")
        if tag.event_type in {"book", "price_change", "tick_size_change"}:
            try:
                return [msgspec.json.decode(raw, type=WireEvent)]
            except msgspec.DecodeError:
                raise FeedProtocolError(f"malformed {tag.event_type} item") from None
        logger.debug("ignoring {} event", tag.event_type or tag.channel or "unknown")
        return []

    def _log_event(self, event: PublishedFeedEvent) -> None:
        """Emit the rare per-event warning a decoded feed event can require."""
        stamp = f"conn={event.conn_id} seq={event.seq_id} received_ts={event.received_ts_ms}"
        # Per-event trace disabled: see the _log_event docstring.
        # Re-add PriceChangeEvent to the imports when uncommenting.
        # if isinstance(event, BookEvent):
        #     logger.debug(
        #         "book {} asset={} ts={} bids={} asks={}",
        #         stamp,
        #         event.asset_id,
        #         event.timestamp,
        #         len(event.bids),
        #         len(event.asks),
        #     )
        # elif isinstance(event, PriceChangeEvent):
        #     changes = "; ".join(
        #         f"{change.asset_id[:8]} {change.side} {change.price} {change.size}"
        #         for change in event.price_changes
        #     )
        #     logger.debug("price_change {} ts={} {}", stamp, event.timestamp, changes)
        if isinstance(event, TickSizeChangeEvent):
            logger.warning(
                "tick_size_change {} asset={} ts={} {} -> {}",
                stamp,
                event.asset_id,
                event.timestamp,
                event.old_tick_size,
                event.new_tick_size,
            )


def _parse_ms(raw: str) -> int:
    """Parse a feed timestamp into epoch milliseconds."""
    try:
        return int(raw)
    except ValueError:
        return 0
