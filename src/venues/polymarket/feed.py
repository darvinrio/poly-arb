"""Polymarket CLOB market websocket feed client."""

import asyncio
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Final
from uuid import uuid4

import msgspec
from loguru import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from src.venues.polymarket.models import (
    BookEvent,
    FeedEvent,
    IgnoredEvent,
    PriceChangeEvent,
    StampedBookEvent,
    StampedPriceChangeEvent,
    SubscribeRequest,
    WireEvent,
)

WS_URL: Final = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PING_INTERVAL_S: Final = 10.0
RECONNECT_START_S: Final = 1.0
RECONNECT_MAX_S: Final = 30.0
RECONNECT_MULTIPLIER: Final = 2.0
STABLE_CONNECTION_S: Final = 60.0


class ClobMarketFeed:
    """Streams raw CLOB market channel events for the given assets."""

    def __init__(
        self, asset_ids: Sequence[str], on_event: Callable[[FeedEvent], None] | None = None
    ) -> None:
        """Store the asset ids to subscribe to and the optional event sink.

        Args:
            asset_ids: ERC-1155 token ids to stream order books for.
            on_event: Callback invoked with each decoded feed event, or None
                to only log raw events.

        Raises:
            ValueError: If no asset ids are given.
        """
        if not asset_ids:
            raise ValueError("at least one asset id is required")
        self._asset_ids = list(asset_ids)
        self._on_event = on_event
        self._conn_id = ""
        self._seq_id = 0

    async def run(self) -> None:
        """Connect, subscribe and stream events until cancelled, reconnecting with backoff.

        On any websocket or OS-level failure the feed waits out an exponential
        backoff (reset after a stable connection) and resubscribes; the fresh
        book snapshots on reconnect rebuild the book state. Each successful
        connection gets a fresh ``conn_id`` and restarts the ``seq_id`` counter
        at 0, so stamped events identify the connection they arrived on.
        """
        backoff = RECONNECT_START_S
        while True:
            connected_at = time.monotonic()
            try:
                async with connect(WS_URL) as ws:
                    self._conn_id = uuid4().hex[:8]
                    self._seq_id = 0
                    logger.info("connected to {} conn={}", WS_URL, self._conn_id)
                    await self._subscribe(ws)
                    pinger = asyncio.create_task(self._ping_loop(ws))
                    try:
                        await self._stream(ws)
                    finally:
                        pinger.cancel()
                        with suppress(asyncio.CancelledError):
                            await pinger
            except (WebSocketException, OSError) as exc:
                logger.warning("disconnected: {}", exc)
            if time.monotonic() - connected_at >= STABLE_CONNECTION_S:
                backoff = RECONNECT_START_S
            logger.warning("reconnecting in {}s", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * RECONNECT_MULTIPLIER, RECONNECT_MAX_S)

    async def shutdown(self) -> None:
        """No-op: the websocket closes when the run task is cancelled."""

    async def _subscribe(self, ws: ClientConnection) -> None:
        """Send the market-channel subscription request."""
        await ws.send(msgspec.json.encode(SubscribeRequest(assets_ids=self._asset_ids)))
        logger.info(
            "subscribed to {} asset(s): {}", len(self._asset_ids), ", ".join(self._asset_ids)
        )

    async def _ping_loop(self, ws: ClientConnection) -> None:
        """Send a text PING every interval to keep the connection alive."""
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await ws.send("PING")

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
        """Decode one feed message, stamp its events and log/dispatch them.

        Args:
            raw: Raw websocket payload, a single event object or an array of them.
            received_ts_ms: Arrival timestamp in epoch milliseconds, captured at
                websocket read.

        Text PONGs and undecodable messages consume no sequence numbers; each
        decoded event takes the next ``seq_id`` in order.
        """
        text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
        if text == "PONG":
            logger.debug("pong")
            return
        events = self._decode_events(text)
        if events is None:
            self._log_undecodable(text)
            return
        for event in events:
            stamped = self._stamp(event, self._seq_id, received_ts_ms)
            self._seq_id += 1
            self._log_event(stamped)
            if self._on_event is not None:
                self._on_event(stamped)

    def _stamp(self, event: WireEvent, seq_id: int, received_ts_ms: int) -> FeedEvent:
        """Copy a wire event into its stamped subclass with transport metadata.

        Args:
            event: Decoded wire event, a pure exchange payload.
            seq_id: Per-connection sequence number of this event.
            received_ts_ms: Arrival timestamp in epoch milliseconds.

        Returns:
            The stamped event ready for logging and downstream dispatch.
        """
        if isinstance(event, BookEvent):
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
        return StampedPriceChangeEvent(
            market=event.market,
            timestamp=event.timestamp,
            price_changes=event.price_changes,
            conn_id=self._conn_id,
            seq_id=seq_id,
            received_ts_ms=received_ts_ms,
        )

    def _log_undecodable(self, text: str) -> None:
        """Log a message that matched no known shape.

        Out-of-scope event types (e.g. last_trade_price) are ignored at debug
        level; a failed book/price_change decode is a real problem and warns.

        Args:
            text: Raw JSON text of the message.
        """
        try:
            ignored = msgspec.json.decode(text, type=IgnoredEvent)
        except msgspec.DecodeError:
            logger.warning("undecodable message: {}", text[:200])
            return
        if ignored.event_type in {"book", "price_change"}:
            logger.warning("failed to decode {} event: {}", ignored.event_type, text[:200])
        else:
            logger.debug("ignoring {} event", ignored.event_type)

    def _decode_events(self, text: str) -> list[WireEvent] | None:
        """Decode a payload into wire events, accepting single-object or array-wrapped form.

        Args:
            text: Raw JSON text.

        Returns:
            Decoded wire events, or None when the payload matches no known shape.
        """
        try:
            return [msgspec.json.decode(text, type=WireEvent)]
        except msgspec.DecodeError:
            pass
        try:
            return msgspec.json.decode(text, type=list[WireEvent])
        except msgspec.DecodeError:
            return None

    def _log_event(self, event: FeedEvent) -> None:
        """Log a decoded feed event with its transport stamps.

        Args:
            event: Stamped book snapshot or price change event.
        """
        stamp = f"conn={event.conn_id} seq={event.seq_id} received_ts={event.received_ts_ms}"
        if isinstance(event, BookEvent):
            logger.info(
                "book {} asset={} ts={} bids={} asks={}",
                stamp,
                event.asset_id,
                event.timestamp,
                len(event.bids),
                len(event.asks),
            )
        elif isinstance(event, PriceChangeEvent):
            changes = "; ".join(
                f"{change.asset_id[:8]} {change.side} {change.price} {change.size}"
                for change in event.price_changes
            )
            logger.info("price_change {} ts={} {}", stamp, event.timestamp, changes)
