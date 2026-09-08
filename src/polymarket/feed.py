"""Polymarket CLOB market websocket feed client."""

import asyncio
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Final

import msgspec
from loguru import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from src.polymarket.models import (
    BookEvent,
    FeedEvent,
    IgnoredEvent,
    PriceChangeEvent,
    SubscribeRequest,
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

    async def run(self) -> None:
        """Connect, subscribe and stream events until cancelled, reconnecting with backoff.

        On any websocket or OS-level failure the feed waits out an exponential
        backoff (reset after a stable connection) and resubscribes; the fresh
        book snapshots on reconnect rebuild the book state.
        """
        backoff = RECONNECT_START_S
        while True:
            connected_at = time.monotonic()
            try:
                async with connect(WS_URL) as ws:
                    logger.info("connected to {}", WS_URL)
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
        """Decode and log every incoming feed message."""
        async for raw in ws:
            self._handle(raw)

    def _handle(self, raw: str | bytes) -> None:
        """Decode one feed message and log its events.

        Args:
            raw: Raw websocket payload, a single event object or an array of them.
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
            self._log_event(event)
            if self._on_event is not None:
                self._on_event(event)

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

    def _decode_events(self, text: str) -> list[FeedEvent] | None:
        """Decode a payload into events, accepting single-object or array-wrapped form.

        Args:
            text: Raw JSON text.

        Returns:
            Decoded events, or None when the payload matches no known shape.
        """
        try:
            return [msgspec.json.decode(text, type=FeedEvent)]
        except msgspec.DecodeError:
            pass
        try:
            return msgspec.json.decode(text, type=list[FeedEvent])
        except msgspec.DecodeError:
            return None

    def _log_event(self, event: FeedEvent) -> None:
        """Log a decoded feed event.

        Args:
            event: Decoded book snapshot or price change event.
        """
        if isinstance(event, BookEvent):
            logger.info(
                "book asset={} ts={} bids={} asks={}",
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
            logger.info("price_change ts={} {}", event.timestamp, changes)
