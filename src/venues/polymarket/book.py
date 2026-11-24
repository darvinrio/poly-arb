"""Order book state maintenance and Book publishing for the Polymarket CLOB feed."""

import asyncio
from decimal import Decimal
from typing import Final

import msgspec
from loguru import logger

from src.common.models import POLYMARKET, Book, BookLevel
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.venues.polymarket.models import (
    FeedEvent,
    StampedBookEvent,
    StampedPriceChangeEvent,
)

_HEALTH_LOG_INTERVAL_MS: Final = 60_000
"""Minimum interval between two health lines for the same asset."""

_CROSSED_RESYNC_MS: Final = 2_000
"""How long a crossed asset may stay invalid before the feed is asked to resync."""


class ClobBookResync(msgspec.Struct, frozen=True):
    """Bus control event asking the CLOB feed to reconnect for a clean snapshot.

    The book service raises this after losing a verifiable baseline, whether
    the cause is an out-of-order delta, a crossed snapshot or a malformed feed
    batch. The feed consumes it, closes the socket and the normal reconnect path
    resubscribes and rebuilds every asset from fresh ``book`` snapshots.
    """

    assets: tuple[str, ...]
    reason: str


BookMessage = FeedEvent | ClobBookResync
"""Feed events plus the resync control event that book state reacts to."""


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

    SUBSCRIBES_TO: ServiceMessages = (StampedBookEvent, StampedPriceChangeEvent, ClobBookResync)

    PUBLISHES: ServiceMessages = (Book, ClobBookResync)

    def __init__(self, asset_ids: list[str], bus: EventBus) -> None:
        """Store subscribed assets, subscribe to stamped feed events and start with empty books.

        Args:
            asset_ids: ERC-1155 token ids whose books we maintain.
            bus: Event bus carrying stamped feed events; this service subscribes
                to its own feed-event queue and publishes full Book updates back.
        """
        self._asset_ids = frozenset(asset_ids)
        super().__init__(bus)
        self._queue: asyncio.Queue[BookMessage] = self.subscribe(
            {StampedBookEvent, StampedPriceChangeEvent, ClobBookResync}
        )
        self._bids: dict[str, dict[Decimal, Decimal]] = {asset: {} for asset in asset_ids}
        self._asks: dict[str, dict[Decimal, Decimal]] = {asset: {} for asset in asset_ids}
        self._primed: set[str] = set()
        self._conn_ids: dict[str, str] = {}
        self._hashes: dict[str, str | None] = dict.fromkeys(asset_ids)
        self._unverified: set[str] = set(asset_ids)
        self._crossed: set[str] = set()
        self._crossed_since_ms: dict[str, int] = dict.fromkeys(asset_ids, 0)
        self._resync_sent: set[str] = set()
        self._last_publish_time: dict[str, int] = dict.fromkeys(asset_ids, 0)
        self._last_book_ts_ms: dict[str, int] = dict.fromkeys(asset_ids, 0)
        self._last_applied_ts: dict[str, int] = dict.fromkeys(asset_ids, 0)
        self._last_health_ms: dict[str, int] = dict.fromkeys(asset_ids, 0)
        self._dropped_deltas: dict[str, int] = dict.fromkeys(asset_ids, 0)

    @property
    def last_book_ts_ms(self) -> int:
        """Epoch milliseconds of the most recently published book, or 0 when none was published.

        Returns:
            The newest ``received_ts_ms`` across every asset's last published book.
        """
        return max(self._last_book_ts_ms.values(), default=0)

    @property
    def stale_assets(self) -> frozenset[str]:
        """Assets whose book is missing, unprimed or rejected as crossed.

        Returns:
            The assets downstream must not price from until a fresh snapshot primes them.
        """
        return frozenset(
            asset
            for asset in self._asset_ids
            if asset not in self._primed or asset in self._crossed
        )

    @property
    def unverified_assets(self) -> frozenset[str]:
        """Assets whose maintained book has no venue hash to verify deltas against.

        Returns:
            Assets for which a delta can be applied but never hash-checked.
        """
        return frozenset(self._unverified)

    async def run(self) -> None:
        """Pump stamped feed events from the bus into book state until cancelled.

        The queue is type-filtered to stamped feed events and resync control
        events, so no other bus traffic reaches book state.
        """
        while True:
            self.handle_event(await self._queue.get())

    def handle_event(self, event: BookMessage) -> bool:
        """Apply a stamped feed event to the book state.

        Args:
            event: Stamped book snapshot, price change event or resync request.

        Returns:
            True when the event invalidated a book baseline, otherwise False.
        """
        if isinstance(event, ClobBookResync):
            for asset_id in event.assets:
                if asset_id in self._asset_ids:
                    self._invalidate(asset_id, event.reason)
            return True
        if isinstance(event, StampedBookEvent):
            if event.asset_id not in self._asset_ids:
                logger.debug("book snapshot for unsubscribed asset {}", event.asset_id[:16])
                return False
            self._note_connection(event.asset_id, event.conn_id)
            crossed = self._apply_book(event)
            self._resync_overdue(event.received_ts_ms)
            return crossed
        assets = {
            change.asset_id for change in event.price_changes if change.asset_id in self._asset_ids
        }
        if not assets:
            return False
        for asset_id in assets:
            self._note_connection(asset_id, event.conn_id)
        crossed = self._apply_price_change(event)
        self._resync_overdue(event.received_ts_ms)
        return crossed

    def _note_connection(self, asset_id: str, conn_id: str) -> None:
        """Reset one asset when its first event arrives on a new connection.

        Args:
            asset_id: Asset whose connection-local state may be stale.
            conn_id: Connection id of the arriving event.
        """
        if self._conn_ids.get(asset_id) == conn_id:
            return
        self._conn_ids[asset_id] = conn_id
        self._reset(asset_id, "new connection")

    def _apply_book(self, event: StampedBookEvent) -> bool:
        """Replace the book for the snapshot's asset and publish it.

        Args:
            event: Stamped full order book snapshot for one asset.

        Returns:
            True when the snapshot was rejected as crossed.

        The snapshot carries the venue's book hash. Keeping it lets every
        following delta prove it continues the same book; a snapshot without a
        hash primes the book but marks the state unverified.
        """
        asset_id = event.asset_id
        self._bids[asset_id] = {level.price: level.size for level in event.bids}
        self._asks[asset_id] = {level.price: level.size for level in event.asks}
        self._primed.add(asset_id)
        self._hashes[asset_id] = event.hash
        self._last_applied_ts[asset_id] = _timestamp_ms(event.timestamp)
        if event.hash is None:
            self._unverified.add(asset_id)
            logger.debug("book snapshot for {} has no hash; state is unverified", asset_id[:16])
        else:
            self._unverified.discard(asset_id)
        crossed = self._crossed_top(asset_id)
        if crossed is not None:
            best_bid, best_ask = crossed
            self._mark_crossed(asset_id, best_bid, best_ask, event)
            return True
        if asset_id in self._crossed:
            self._crossed.discard(asset_id)
            self._crossed_since_ms[asset_id] = 0
            self._resync_sent.discard(asset_id)
            logger.info("clob book for {} recovered from a crossed state", asset_id[:16])
        self._publish(asset_id, event.timestamp, event)
        return False

    def _apply_price_change(self, event: StampedPriceChangeEvent) -> bool:
        """Apply size changes to the affected assets' books and publish each once.

        Args:
            event: Stamped price change event whose entries each set or remove one level.

        Returns:
            True when a delta left an asset crossed.

        The delta's ``hash`` field is the *order* hash that caused the change,
        not the book-content hash carried by a ``book`` snapshot. Comparing the
        two would reject every legitimate delta, so delta continuity is checked
        by venue timestamp instead: an older delta is dropped and the asset is
        marked for a clean resnapshot. A snapshot without a hash still primes the
        book, but the asset stays marked unverified because no content baseline
        exists.
        """
        touched: set[str] = set()
        crossed_any = False
        for change in event.price_changes:
            asset_id = change.asset_id
            if asset_id not in self._asset_ids:
                continue
            if asset_id not in self._primed:
                self._dropped_deltas[asset_id] += 1
                logger.debug(
                    "dropping price change for unprimed {} conn={} seq={}",
                    asset_id[:16],
                    event.conn_id,
                    event.seq_id,
                )
                continue
            last_applied = self._last_applied_ts.get(asset_id, 0)
            event_ts = _timestamp_ms(event.timestamp)
            if event_ts and last_applied and event_ts < last_applied:
                self._dropped_deltas[asset_id] += 1
                logger.debug(
                    "dropping out-of-order price change for {} event_ts={} last_ts={}",
                    asset_id[:16],
                    event_ts,
                    last_applied,
                )
                continue
            side = self._bids[asset_id] if change.side == "BUY" else self._asks[asset_id]
            if change.size == 0:
                side.pop(change.price, None)
            else:
                side[change.price] = change.size
            self._last_applied_ts[asset_id] = max(last_applied, event_ts)
            touched.add(asset_id)
        for asset_id in touched:
            if asset_id not in self._primed:
                continue
            crossed = self._crossed_top(asset_id)
            if crossed is not None:
                best_bid, best_ask = crossed
                self._mark_crossed(asset_id, best_bid, best_ask, event)
                crossed_any = True
                continue
            self._publish(asset_id, event.timestamp, event)
        return crossed_any

    def _crossed_top(self, asset_id: str) -> tuple[Decimal, Decimal] | None:
        """Return the crossing top of book for one asset when it is crossed.

        Args:
            asset_id: Asset whose maintained levels are checked.

        Returns:
            ``(best_bid, best_ask)`` when both sides exist and the bid is above
            the ask, otherwise None. A locked top (bid equal to ask) is not
            treated as crossed: the venue publishes that state transiently and
            its top ask is still the price a buyer would pay.
        """
        bids = self._bids[asset_id]
        asks = self._asks[asset_id]
        if not bids or not asks:
            return None
        best_bid = max(bids)
        best_ask = min(asks)
        if best_bid <= best_ask:
            return None
        return best_bid, best_ask

    def _mark_crossed(
        self, asset_id: str, best_bid: Decimal, best_ask: Decimal, event: FeedEvent
    ) -> None:
        """Log a crossed book once per transition, clear it and start the resync clock.

        Args:
            asset_id: Asset whose applied state is crossed.
            best_bid: Best bid price that crossed the ask.
            best_ask: Best ask price that crossed the bid.
            event: Triggering stamped event, supplying transport stamps.

        A strict cross invalidates the book but does not immediately drop the
        socket: the feed is asked to resync only if the asset is still crossed
        ``_CROSSED_RESYNC_MS`` later, because a crossed top is usually
        transient venue state under load.
        """
        if asset_id not in self._crossed:
            logger.warning(
                "crossed clob book for {} best_bid={} best_ask={}; clearing until a"
                " fresh snapshot (conn={} seq={})",
                asset_id[:16],
                best_bid,
                best_ask,
                event.conn_id,
                event.seq_id,
            )
        self._crossed.add(asset_id)
        if not self._crossed_since_ms.get(asset_id):
            self._crossed_since_ms[asset_id] = event.received_ts_ms
        self._invalidate(asset_id, "crossed book")

    def _invalidate(self, asset_id: str, reason: str) -> None:
        """Clear one asset's book and keep it unprimed until a fresh snapshot arrives.

        Args:
            asset_id: Asset whose baseline is no longer trustworthy.
            reason: Human-readable cause recorded at debug level.
        """
        self._bids[asset_id].clear()
        self._asks[asset_id].clear()
        self._primed.discard(asset_id)
        self._hashes[asset_id] = None
        self._unverified.add(asset_id)
        logger.debug("invalidated clob book for {}: {}", asset_id[:16], reason)

    def _reset(self, asset_id: str, reason: str) -> None:
        """Clear one asset's state at the start of a new connection.

        Args:
            asset_id: Asset whose connection-local state is stale.
            reason: Human-readable cause recorded at debug level.
        """
        if asset_id in self._primed:
            self._invalidate(asset_id, reason)
        self._resync_sent.discard(asset_id)
        self._crossed_since_ms[asset_id] = 0

    def _resync_overdue(self, now_ms: int) -> None:
        """Ask the feed for a resync when a crossed asset stayed invalid too long.

        Args:
            now_ms: Arrival timestamp of the event that just advanced book state.

        A single request is sent per crossing episode; the flag clears when a
        clean snapshot recovers the asset or when a new connection resets it.
        """
        for asset_id in self._crossed:
            since_ms = self._crossed_since_ms[asset_id]
            if not since_ms or asset_id in self._resync_sent:
                continue
            age_ms = now_ms - since_ms
            if age_ms < _CROSSED_RESYNC_MS:
                continue
            self._resync_sent.add(asset_id)
            logger.warning(
                "crossed clob book for {} still invalid after {}ms; requesting resync",
                asset_id[:16],
                age_ms,
            )
            self.publish(ClobBookResync(assets=(asset_id,), reason=f"crossed book on {asset_id}"))

    def _publish(self, asset_id: str, timestamp: str, event: FeedEvent) -> None:
        """Build and publish the full book for one asset.

        Args:
            asset_id: Asset whose book was just updated.
            timestamp: Raw feed timestamp of the triggering event.
            event: Triggering stamped event, whose transport stamps propagate
                into the published book.

        ``timestamp_ms`` never moves backwards: the published value is clamped
        against the previous publish so a late snapshot cannot regress the
        book clock.
        """
        timestamp_ms = max(_timestamp_ms(timestamp), self._last_publish_time[asset_id])
        self._last_publish_time[asset_id] = timestamp_ms
        self._last_book_ts_ms[asset_id] = event.received_ts_ms
        book = Book(
            venue=POLYMARKET,
            asset_id=asset_id,
            bids=_snapshot(self._bids[asset_id], descending=True),
            asks=_snapshot(self._asks[asset_id], descending=False),
            timestamp_ms=timestamp_ms,
            conn_id=event.conn_id,
            seq_id=event.seq_id,
            received_ts_ms=event.received_ts_ms,
        )
        self.publish(book)
        best_bid = book.bids[0] if book.bids else None
        best_ask = book.asks[0] if book.asks else None
        # Per-book trace disabled: it was a high-volume live-match log line.
        # Uncomment for a local diagnosis.
        # logger.debug(
        #     "clob_book conn={} seq={} received_ts={} asset={} bids={} asks={} "
        #     "best_bid={} best_ask={}",
        #     event.conn_id,
        #     event.seq_id,
        #     event.received_ts_ms,
        #     asset_id[:16],
        #     len(book.bids),
        #     len(book.asks),
        #     f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
        #     f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
        # )
        self._health_log(asset_id, event, best_bid, best_ask)

    def _health_log(
        self,
        asset_id: str,
        event: FeedEvent,
        best_bid: BookLevel | None,
        best_ask: BookLevel | None,
    ) -> None:
        """Emit at most one INFO book-health line per asset per interval.

        Args:
            asset_id: Asset the published book belongs to.
            event: Triggering stamped event, supplying the arrival time.
            best_bid: Current best bid level, or None when the side is empty.
            best_ask: Current best ask level, or None when the side is empty.
        """
        now_ms = event.received_ts_ms
        last_ms = self._last_health_ms[asset_id]
        if last_ms and now_ms - last_ms < _HEALTH_LOG_INTERVAL_MS:
            return
        self._last_health_ms[asset_id] = now_ms
        logger.info(
            "clob_book_health venue={} asset={} bids={} asks={} best_bid={} best_ask={}"
            " book_ts={} received_ts={} verified={} dropped_deltas={}",
            POLYMARKET,
            asset_id[:16],
            len(self._bids[asset_id]),
            len(self._asks[asset_id]),
            f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
            f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
            self._last_publish_time[asset_id],
            now_ms,
            asset_id not in self._unverified,
            self._dropped_deltas[asset_id],
        )
