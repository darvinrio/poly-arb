"""Order book state maintenance, drift prevention and Book publishing for the HIP-4 feed."""

import asyncio
from decimal import Decimal

from loguru import logger

from src.common.models import HYPERLIQUID, Book, BookLevel
from src.core.bus import EventBus
from src.core.service import Publisher, Subscriber
from src.venues.hyperliquid.models import (
    FeedEvent,
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
    WsLevel,
)


def _sorted_prices(levels: dict[Decimal, Decimal], descending: bool) -> list[Decimal]:
    """List the prices of one book side in exchange order.

    Args:
        levels: Current size per price for one side of the book.
        descending: Sort bids descending (True) or asks ascending (False).

    Returns:
        Prices sorted best-first, matching the order removal indices refer to.
    """
    return [price for price, _ in sorted(levels.items(), key=lambda i: i[0], reverse=descending)]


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


def _side_drift(maintained: dict[Decimal, Decimal], snapshot: list[WsLevel], side: str) -> str:
    """Compare one maintained side against an exchange snapshot.

    Args:
        maintained: Currently maintained size per price for the side.
        snapshot: Exchange-sent full levels for the side.
        side: Side name for the drift message, ``bids`` or ``asks``.

    Returns:
        A human-readable drift summary, or an empty string when the sides agree.
    """
    candidate = {level.px: level.sz for level in snapshot}
    if candidate == maintained:
        return ""
    wrong = [
        price
        for price in set(maintained) | set(candidate)
        if maintained.get(price) != candidate.get(price)
    ]
    sample = ", ".join(
        f"{price} {maintained.get(price)}->{candidate.get(price)}"
        for price in sorted(wrong, reverse=True)[:3]
    )
    return f"{side}: {len(wrong)} level(s) differ ({sample})"


class OutcomeBookService(Publisher, Subscriber):
    """Maintains per-coin book state from feed events and publishes full books to the bus."""

    SUBSCRIBES_TO: tuple[type[object], ...] = (
        StampedL2Snapshot,
        StampedL2Update,
        StampedL2BookSnapshot,
    )

    PUBLISHES: tuple[type[object], ...] = (Book,)

    def __init__(self, coins: list[str], bus: EventBus) -> None:
        """Store subscribed coins, subscribe to stamped feed events and start with empty books.

        Args:
            coins: Outcome coins in encoded form (e.g. ``#19251``) whose books
                we maintain.
            bus: Event bus carrying stamped feed events; this service subscribes
                to its own feed-event queue and publishes full Book updates back.
        """
        self._coins = frozenset(coins)
        super().__init__(bus)
        self._queue: asyncio.Queue[FeedEvent] = self.subscribe(
            {StampedL2Snapshot, StampedL2Update, StampedL2BookSnapshot}
        )
        self._bids: dict[str, dict[Decimal, Decimal]] = {coin: {} for coin in coins}
        self._asks: dict[str, dict[Decimal, Decimal]] = {coin: {} for coin in coins}
        self._primed: set[str] = set()
        self._conn_ids: dict[str, str] = {}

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
            event: Stamped l2 snapshot, l2 delta or l2Book snapshot.

        The first event for a coin on a new connection (startup or reconnect)
        unprimes the coin: its state still reflects the previous connection,
        so the fresh snapshot that follows only primes instead of being
        drift-compared against stale levels.
        """
        if self._conn_ids.get(event.coin) != event.conn_id:
            self._conn_ids[event.coin] = event.conn_id
            self._primed.discard(event.coin)
        if isinstance(event, StampedL2Update):
            self._apply_delta(event)
        else:
            self._apply_snapshot(event)

    def _apply_snapshot(self, event: StampedL2Snapshot | StampedL2BookSnapshot) -> None:
        """Diff, replace and publish the book for a full snapshot.

        Args:
            event: Stamped snapshot from the l2 or l2Book channel.

        The l2Book channel is our drift prevention: a mismatch between the
        exchange snapshot and the state we maintain from deltas means our
        parser drifted, so we warn with the differing levels and replace.
        The first snapshot for a coin (startup, or a rebuild after reconnect)
        only primes the state, so it is never compared.
        """
        coin = event.coin
        if coin not in self._coins:
            logger.debug("snapshot for unsubscribed coin {}", coin)
            return
        if coin in self._primed:
            drift = [
                part
                for part in (
                    _side_drift(self._bids[coin], event.bids, "bids"),
                    _side_drift(self._asks[coin], event.asks, "asks"),
                )
                if part
            ]
            if drift:
                logger.warning(
                    "drift detected for {} (conn={} seq={}): {}",
                    coin,
                    event.conn_id,
                    event.seq_id,
                    "; ".join(drift),
                )
        else:
            self._primed.add(coin)
        self._bids[coin] = {level.px: level.sz for level in event.bids}
        self._asks[coin] = {level.px: level.sz for level in event.asks}
        self._publish(coin, event)

    def _apply_delta(self, event: StampedL2Update) -> None:
        """Apply removals then upserts for one coin and publish the changed book.

        Args:
            event: Stamped l2 delta whose ``removals`` index the pre-update
                sorted sides (bids desc / asks asc, 0-based) and whose
                ``upserts`` set or clear (size 0) price levels.

        An all-empty delta is a heartbeat: the book is unchanged, so nothing
        is applied or published.
        """
        coin = event.coin
        if coin not in self._coins:
            logger.debug("delta for unsubscribed coin {}", coin)
            return
        if not any(event.upserts) and not any(event.removals):
            logger.debug("heartbeat delta for {} conn={} seq={}", coin, event.conn_id, event.seq_id)
            return
        for indices, levels, descending in (
            (event.removals[0], self._bids[coin], True),
            (event.removals[1], self._asks[coin], False),
        ):
            if not indices:
                continue
            ordered = _sorted_prices(levels, descending)
            for index in set(indices):
                if 0 <= index < len(ordered):
                    del levels[ordered[index]]
                else:
                    logger.warning(
                        "out-of-range removal index {} for {} side with {} levels (conn={} seq={})",
                        index,
                        coin,
                        len(ordered),
                        event.conn_id,
                        event.seq_id,
                    )
        for upserts, levels in (
            (event.upserts[0], self._bids[coin]),
            (event.upserts[1], self._asks[coin]),
        ):
            for op in upserts:
                if op.s == 0:
                    levels.pop(op.p, None)
                else:
                    levels[op.p] = op.s
        self._publish(coin, event)

    def _publish(self, coin: str, event: FeedEvent) -> None:
        """Build, publish and log the full book for one coin.

        Args:
            coin: Coin whose book was just updated.
            event: Triggering stamped event, whose transport stamps propagate
                into the published book and its log line.
        """
        book = Book(
            venue=HYPERLIQUID,
            asset_id=coin,
            bids=_snapshot(self._bids[coin], descending=True),
            asks=_snapshot(self._asks[coin], descending=False),
            timestamp_ms=event.time,
            conn_id=event.conn_id,
            seq_id=event.seq_id,
            received_ts_ms=event.received_ts_ms,
        )
        self.publish(book)
        best_bid = book.bids[0] if book.bids else None
        best_ask = book.asks[0] if book.asks else None
        logger.info(
            "outcome_book conn={} seq={} received_ts={} coin={} bids={} asks={} "
            "best_bid={} best_ask={}",
            event.conn_id,
            event.seq_id,
            event.received_ts_ms,
            coin,
            len(book.bids),
            len(book.asks),
            f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
            f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
        )
