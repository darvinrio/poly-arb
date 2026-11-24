"""Order book state maintenance, drift prevention and Book publishing for the HIP-4 feed."""

import asyncio
from decimal import Decimal
from typing import Final

from loguru import logger

from src.common.models import HYPERLIQUID, Book, BookLevel
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.venues.hyperliquid.models import (
    FeedEvent,
    StampedL2BookSnapshot,
    StampedL2Snapshot,
    StampedL2Update,
    WsLevel,
)

HEALTH_LOG_INTERVAL_MS: Final = 60_000
"""Minimum interval between two health lines for the same coin."""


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

    SUBSCRIBES_TO: ServiceMessages = (
        StampedL2Snapshot,
        StampedL2Update,
        StampedL2BookSnapshot,
    )

    PUBLISHES: ServiceMessages = (Book,)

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
        self._last_applied_time: dict[str, int] = dict.fromkeys(coins, 0)
        self._last_publish_time: dict[str, int] = dict.fromkeys(coins, 0)
        self._last_book_ts_ms: dict[str, int] = dict.fromkeys(coins, 0)
        self._last_health_ms: dict[str, int] = dict.fromkeys(coins, 0)
        self._drift_counts: dict[str, int] = dict.fromkeys(coins, 0)
        self._stale_snapshots: dict[str, int] = dict.fromkeys(coins, 0)
        self._dropped_deltas: dict[str, int] = dict.fromkeys(coins, 0)
        self._crossed: set[str] = set()

    @property
    def last_book_ts_ms(self) -> int:
        """Epoch milliseconds of the most recently published book, or 0 when none was published.

        Returns:
            The newest ``received_ts_ms`` across every coin's last published book.
        """
        return max(self._last_book_ts_ms.values(), default=0)

    @property
    def stale_assets(self) -> frozenset[str]:
        """Coins whose book is missing, unprimed or rejected as crossed.

        Returns:
            The coins downstream must not price from until a fresh snapshot primes them.
        """
        return frozenset(
            coin for coin in self._coins if coin not in self._primed or coin in self._crossed
        )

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
        clears the coin: its state still reflects the previous connection and
        every delta on the old connection is stale. The fresh snapshot that
        follows primes the state; deltas are dropped until it arrives, so no
        delta is ever applied to an unknown baseline.
        """
        coin = event.coin
        if coin not in self._coins:
            logger.debug("{} event for unsubscribed coin {}", type(event).__name__, coin)
            return
        if self._conn_ids.get(coin) != event.conn_id:
            self._conn_ids[coin] = event.conn_id
            self._clear_levels(coin)
            self._last_applied_time[coin] = 0
            logger.debug("cleared {} for new connection conn={}", coin, event.conn_id)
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
        parser drifted, so we count it and leave a debug line, then replace.
        A snapshot older than the last applied event would move the book
        backwards and resurrect removed levels, so it only increments the
        stale counter and is otherwise ignored. The first snapshot for a coin
        after a reset primes the state and is never compared.
        """
        coin = event.coin
        if coin in self._primed and event.time < self._last_applied_time[coin]:
            self._stale_snapshots[coin] += 1
            logger.debug(
                "ignoring stale snapshot for {} ts={} last_applied={} conn={} seq={}",
                coin,
                event.time,
                self._last_applied_time[coin],
                event.conn_id,
                event.seq_id,
            )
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
                self._drift_counts[coin] += 1
                logger.debug(
                    "book drift for {} (conn={} seq={}): {}",
                    coin,
                    event.conn_id,
                    event.seq_id,
                    "; ".join(drift),
                )
        self._primed.add(coin)
        self._bids[coin] = {level.px: level.sz for level in event.bids}
        self._asks[coin] = {level.px: level.sz for level in event.asks}
        self._last_applied_time[coin] = max(self._last_applied_time[coin], event.time)
        self._finish(coin, event)

    def _apply_delta(self, event: StampedL2Update) -> None:
        """Apply removals then upserts for one coin and publish the changed book.

        Args:
            event: Stamped l2 delta whose ``removals`` index the pre-update
                sorted sides (bids desc / asks asc, 0-based) and whose
                ``upserts`` set or clear (size 0) price levels.

        A delta for an unprimed coin belongs to no known baseline and is
        dropped; the next l2 snapshot primes the state. A delta older than the
        last applied event is also dropped, so the maintained state only moves
        forward. An all-empty delta is a heartbeat: the book is unchanged, so
        nothing is applied or published. A removal index outside the maintained
        side means the index space no longer matches the venue's book, so the
        coin is cleared and unprimed rather than keeping a level the venue has
        already deleted; it prices again only after a fresh snapshot.
        """
        coin = event.coin
        if coin not in self._primed:
            self._dropped_deltas[coin] += 1
            logger.debug(
                "dropping delta for unprimed {} conn={} seq={}",
                coin,
                event.conn_id,
                event.seq_id,
            )
            return
        if event.time < self._last_applied_time[coin]:
            self._dropped_deltas[coin] += 1
            logger.debug(
                "dropping stale delta for {} ts={} last_applied={} conn={} seq={}",
                coin,
                event.time,
                self._last_applied_time[coin],
                event.conn_id,
                event.seq_id,
            )
            return
        if not any(event.upserts) and not any(event.removals):
            self._last_applied_time[coin] = event.time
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
                        "out-of-range removal index {} for {} side with {} levels (conn={} seq={});"
                        " clearing until a fresh snapshot",
                        index,
                        coin,
                        len(ordered),
                        event.conn_id,
                        event.seq_id,
                    )
                    self._clear_levels(coin)
                    return
        for upserts, levels in (
            (event.upserts[0], self._bids[coin]),
            (event.upserts[1], self._asks[coin]),
        ):
            for op in upserts:
                if op.s == 0:
                    levels.pop(op.p, None)
                else:
                    levels[op.p] = op.s
        self._last_applied_time[coin] = event.time
        self._finish(coin, event)

    def _finish(self, coin: str, event: FeedEvent) -> None:
        """Validate top of book, then publish or clear a crossed state.

        Args:
            coin: Coin whose book was just updated.
            event: Triggering stamped event.

        A crossed book (best bid strictly above best ask) is never published:
        downstream pricing must not see a state the venue cannot produce. The
        levels are cleared, the coin is unprimed so later deltas cannot rebuild
        it, and the crossing is logged once per transition. Recovery is logged
        once when a later snapshot produces an uncrossed book.
        """
        crossed = self._crossed_top(coin)
        if crossed is not None:
            best_bid, best_ask = crossed
            if coin not in self._crossed:
                logger.warning(
                    "crossed book for {} best_bid={} best_ask={}; clearing until a fresh"
                    " snapshot (conn={} seq={})",
                    coin,
                    best_bid,
                    best_ask,
                    event.conn_id,
                    event.seq_id,
                )
            self._crossed.add(coin)
            self._clear_levels(coin)
            return
        if coin in self._crossed:
            self._crossed.discard(coin)
            logger.info("book for {} recovered from a crossed state", coin)
        self._publish(coin, event)

    def _crossed_top(self, coin: str) -> tuple[Decimal, Decimal] | None:
        """Return the crossing top of book for one coin when it is crossed.

        Args:
            coin: Coin whose maintained levels are checked.

        Returns:
            ``(best_bid, best_ask)`` when both sides exist and the bid is above
            the ask, otherwise None. A locked top (bid equal to ask) is not
            treated as crossed: the venue publishes that state transiently and
            its top ask is still the price a buyer would pay.
        """
        bids = self._bids[coin]
        asks = self._asks[coin]
        if not bids or not asks:
            return None
        best_bid = max(bids)
        best_ask = min(asks)
        if best_bid <= best_ask:
            return None
        return best_bid, best_ask

    def _clear_levels(self, coin: str) -> None:
        """Drop one coin's levels and require a fresh snapshot to prime them again.

        Args:
            coin: Coin whose maintained state is discarded.
        """
        self._bids[coin].clear()
        self._asks[coin].clear()
        self._primed.discard(coin)

    def _publish(self, coin: str, event: FeedEvent) -> None:
        """Build, publish and health-log the full book for one coin.

        Args:
            coin: Coin whose book was just updated.
            event: Triggering stamped event, whose transport stamps propagate
                into the published book.

        ``timestamp_ms`` never moves backwards: a snapshot or delta at an older
        venue time is rejected before this point, and the published value is
        clamped against the previous publish as a second guard.
        """
        timestamp_ms = max(event.time, self._last_publish_time[coin])
        self._last_publish_time[coin] = timestamp_ms
        self._last_book_ts_ms[coin] = event.received_ts_ms
        book = Book(
            venue=HYPERLIQUID,
            asset_id=coin,
            bids=_snapshot(self._bids[coin], descending=True),
            asks=_snapshot(self._asks[coin], descending=False),
            timestamp_ms=timestamp_ms,
            conn_id=event.conn_id,
            seq_id=event.seq_id,
            received_ts_ms=event.received_ts_ms,
        )
        self.publish(book)
        best_bid = book.bids[0] if book.bids else None
        best_ask = book.asks[0] if book.asks else None
        # Per-book trace disabled: it duplicates the parquet record and adds
        # event-loop cost at live rates. Uncomment for a local diagnosis.
        # logger.debug(
        #     "outcome_book conn={} seq={} received_ts={} coin={} bids={} asks={} "
        #     "best_bid={} best_ask={}",
        #     event.conn_id,
        #     event.seq_id,
        #     event.received_ts_ms,
        #     coin,
        #     len(book.bids),
        #     len(book.asks),
        #     f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
        #     f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
        # )
        self._health_log(coin, event, best_bid, best_ask)

    def _health_log(
        self, coin: str, event: FeedEvent, best_bid: BookLevel | None, best_ask: BookLevel | None
    ) -> None:
        """Emit at most one INFO book-health line per coin per interval.

        Args:
            coin: Coin the published book belongs to.
            event: Triggering stamped event, supplying the arrival time.
            best_bid: Current best bid level, or None when the side is empty.
            best_ask: Current best ask level, or None when the side is empty.
        """
        now_ms = event.received_ts_ms
        last_ms = self._last_health_ms[coin]
        if last_ms and now_ms - last_ms < HEALTH_LOG_INTERVAL_MS:
            return
        self._last_health_ms[coin] = now_ms
        logger.info(
            "book_health venue={} coin={} bids={} asks={} best_bid={} best_ask={}"
            " book_ts={} received_ts={} drift={} stale_snapshots={} dropped_deltas={}",
            HYPERLIQUID,
            coin,
            len(self._bids[coin]),
            len(self._asks[coin]),
            f"{best_bid.price}/{best_bid.size}" if best_bid else "-",
            f"{best_ask.price}/{best_ask.size}" if best_ask else "-",
            self._last_publish_time[coin],
            now_ms,
            self._drift_counts[coin],
            self._stale_snapshots[coin],
            self._dropped_deltas[coin],
        )
