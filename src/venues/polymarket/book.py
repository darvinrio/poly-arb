"""Order book state maintenance and Book publishing for the Polymarket CLOB feed."""

import asyncio
from decimal import Decimal

from loguru import logger

from src.common.models import POLYMARKET, Book, BookLevel
from src.core.bus import EventBus
from src.core.service import Publisher, Subscriber
from src.venues.polymarket.models import (
    FeedEvent,
    StampedBookEvent,
    StampedPriceChangeEvent,
)


def _timestamp_ms(raw: str) -> int:
    """Convert a feed timestamp string to epoch milliseconds.

    Args:
        raw: Feed timestamp, expected to be an integer string.

    Returns:
        Parsed epoch milliseconds, or 0 when the value is unparsable.
    """
    try:
        return int(raw)
    except ValueError:
        logger.warning("unparsable timestamp: {}", raw[:50])
        return 0


def _snapshot(levels: dict[Decimal, Decimal], descending: bool) -> list[BookLevel]:
    """Render a level map as a sorted list of price/size pairs.

    Args:
        levels: Current size per price for one side of the book.
        descending: Sort bids descending (True) or asks ascending (False).

    Returns:
        Sorted non-zero levels, best price first.
    """
    return [
        BookLevel(price=price, size=size)
        for price, size in sorted(levels.items(), key=lambda item: item[0], reverse=descending)
    ]


class ClobBookService(Publisher, Subscriber):
    """Maintains per-asset book state from feed events and publishes full books to the bus."""

    SUBSCRIBES_TO: tuple[type[object], ...] = (StampedBookEvent, StampedPriceChangeEvent)

    PUBLISHES: tuple[type[object], ...] = (Book,)

    def __init__(self, asset_ids: list[str], bus: EventBus) -> None:
        """Store subscribed assets, subscribe to stamped feed events and start with empty books.

        Args:
            asset_ids: ERC-1155 token ids whose books we maintain.
            bus: Event bus carrying stamped feed events; this service subscribes
                to its own feed-event queue and publishes full Book updates back.
        """
        self._asset_ids = frozenset(asset_ids)
        super().__init__(bus)
        self._queue: asyncio.Queue[FeedEvent] = self.subscribe(
            {StampedBookEvent, StampedPriceChangeEvent}
        )
        self._bids: dict[str, dict[Decimal, Decimal]] = {asset: {} for asset in asset_ids}
        self._asks: dict[str, dict[Decimal, Decimal]] = {asset: {} for asset in asset_ids}

    async def run(self) -> None:
        """Pump stamped feed events from the bus into book state until cancelled.

        The queue is type-filtered to stamped feed events, so no other bus
        traffic reaches book state.
        """
        while True:
            self.handle_event(await self._queue.get())

    def handle_event(self, event: FeedEvent) -> None:
        """Apply a stamped feed event to the book state.

        Args:
            event: Stamped book snapshot or price change event.
        """
        if isinstance(event, StampedBookEvent):
            self._apply_book(event)
        else:
            self._apply_price_change(event)

    def _apply_book(self, event: StampedBookEvent) -> None:
        """Replace the book for the snapshot's asset and publish it.

        Args:
            event: Stamped full order book snapshot for one asset.
        """
        asset_id = event.asset_id
        if asset_id not in self._asset_ids:
            logger.debug("book snapshot for unsubscribed asset {}", asset_id[:16])
            return
        self._bids[asset_id] = {level.price: level.size for level in event.bids}
        self._asks[asset_id] = {level.price: level.size for level in event.asks}
        self._publish(asset_id, event.timestamp, event)

    def _apply_price_change(self, event: StampedPriceChangeEvent) -> None:
        """Apply size changes to the affected assets' books and publish each once.

        Args:
            event: Stamped price change event whose entries each set or remove one level.
        """
        touched: set[str] = set()
        for change in event.price_changes:
            asset_id = change.asset_id
            if asset_id not in self._asset_ids:
                continue
            side = self._bids[asset_id] if change.side == "BUY" else self._asks[asset_id]
            if change.size == 0:
                side.pop(change.price, None)
            else:
                side[change.price] = change.size
            touched.add(asset_id)
        for asset_id in touched:
            self._publish(asset_id, event.timestamp, event)

    def _publish(self, asset_id: str, timestamp: str, event: FeedEvent) -> None:
        """Build, publish and log the full book for one asset.

        Args:
            asset_id: Asset whose book was just updated.
            timestamp: Raw feed timestamp of the triggering event.
            event: Triggering stamped event, whose transport stamps propagate
                into the published book and its log line.
        """
        book = Book(
            venue=POLYMARKET,
            asset_id=asset_id,
            bids=_snapshot(self._bids[asset_id], descending=True),
            asks=_snapshot(self._asks[asset_id], descending=False),
            timestamp_ms=_timestamp_ms(timestamp),
            conn_id=event.conn_id,
            seq_id=event.seq_id,
            received_ts_ms=event.received_ts_ms,
        )
        self.publish(book)
        best_bid = book.bids[0] if book.bids else None
        best_ask = book.asks[0] if book.asks else None
        logger.info(
            "clob_book conn={} seq={} received_ts={} asset={} bids={} asks={} "
            "best_bid={} best_ask={}",
            event.conn_id,
            event.seq_id,
            event.received_ts_ms,
            asset_id[:16],
            len(book.bids),
            len(book.asks),
            f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
            f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
        )
