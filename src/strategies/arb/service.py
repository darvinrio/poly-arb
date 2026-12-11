"""ArbDetectService: keeps the latest book per pair asset and publishes ArbSignal on fires."""

import asyncio
import time
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

from loguru import logger

from script.arb.config import ResolvedPair
from src.common.models import Book
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, Subscriber
from src.strategies.arb.models import ArbSignal, SignalLeg

_ID_PREVIEW_CHARS: Final = 16
"""Logged id prefix length; full ids stay in the signal, logs stay scannable."""


def _now_ms() -> int:
    """Return the local epoch time in milliseconds."""
    return time.time_ns() // 1_000_000


class ArbDetectService(Publisher, Subscriber):
    """Evaluates configured arb pairs against the latest books and publishes ArbSignal."""

    SUBSCRIBES_TO: ServiceMessages = (Book,)

    PUBLISHES: ServiceMessages = (ArbSignal,)

    def __init__(self, bus: EventBus, pairs: Sequence[ResolvedPair]) -> None:
        """Index the pairs by leg asset and start every pair armed."""
        self._pairs: tuple[ResolvedPair, ...] = tuple(pairs)
        super().__init__(bus)
        self._queue: asyncio.Queue[Book] = self.subscribe({Book})
        self._books: dict[tuple[str, str], Book] = {}
        self._pair_indexes: dict[tuple[str, str], list[int]] = {}
        for index, pair in enumerate(self._pairs):
            for leg in pair.legs:
                self._pair_indexes.setdefault((leg.venue, leg.asset_id), []).append(index)
        self._armed: list[bool] = [True] * len(self._pairs)
        self._last_fire_ms: list[int | None] = [None] * len(self._pairs)

    async def run(self) -> None:
        """Pump book updates from the bus into pair evaluation until cancelled."""
        while True:
            self._handle_book(await self._queue.get())

    def _handle_book(self, book: Book) -> None:
        """Store the book and re-evaluate every pair that references its asset."""
        key = (book.venue, book.asset_id)
        indexes = self._pair_indexes.get(key)
        if indexes is None:
            return
        self._books[key] = book
        for index in indexes:
            self._evaluate(index)

    def _evaluate(self, index: int) -> None:
        """Evaluate one pair at top of book and advance its fire state."""
        pair = self._pairs[index]
        legs: list[SignalLeg] = []
        sizes: list[Decimal] = []
        cost = Decimal(0)
        for leg in pair.legs:
            book = self._books.get((leg.venue, leg.asset_id))
            if book is None:
                # Per-evaluation trace disabled: see the _evaluate docstring.
                # logger.debug(
                #     "pair {} incomplete: {} {} has no book yet",
                #     pair.id,
                #     leg.venue,
                #     leg.asset_id[:_ID_PREVIEW_CHARS],
                # )
                return
            if not book.asks:
                # Per-evaluation trace disabled: see the _evaluate docstring.
                # logger.debug(
                #     "pair {} incomplete: {} {} ask side empty",
                #     pair.id,
                #     leg.venue,
                #     leg.asset_id[:_ID_PREVIEW_CHARS],
                # )
                return
            top = book.asks[0]
            legs.append(
                SignalLeg(
                    venue=leg.venue,
                    asset_id=leg.asset_id,
                    weight=leg.weight,
                    price=top.price,
                    size=top.size,
                    timestamp_ms=book.timestamp_ms,
                    received_ts_ms=book.received_ts_ms,
                )
            )
            cost += leg.weight * top.price
            sizes.append(top.size / leg.weight)
        size = min(sizes)
        condition_met = cost < pair.target - pair.edge - pair.fee_buffer
        size_ok = size >= pair.min_size
        armed = self._arm_if_due(index, _now_ms())
        # Disabled trace. Uncomment for a local diagnosis.
        # state = "armed" if armed else "cooldown"
        # logger.debug(
        #     "pair {} cost={} target={} edge={} fee_buffer={} size={} min_size={}"
        #     " cond={} size_ok={} state={}",
        #     pair.id,
        #     cost,
        #     pair.target,
        #     pair.edge,
        #     pair.fee_buffer,
        #     size,
        #     pair.min_size,
        #     condition_met,
        #     size_ok,
        #     state,
        # )
        if condition_met and size_ok and armed:
            self._fire(index, pair, legs, cost, size)

    def _arm_if_due(self, index: int, now_ms: int) -> bool:
        """Re-arm a fired pair once its cooldown has elapsed."""
        if self._armed[index]:
            return True
        last_fire_ms = self._last_fire_ms[index]
        if last_fire_ms is not None and now_ms - last_fire_ms >= self._pairs[index].cooldown_ms:
            logger.debug("pair {} re-armed after cooldown", self._pairs[index].id)
            self._armed[index] = True
            return True
        return False

    def _fire(
        self,
        index: int,
        pair: ResolvedPair,
        legs: list[SignalLeg],
        cost: Decimal,
        size: Decimal,
    ) -> None:
        """Publish an ArbSignal, log it and put the pair into cooldown."""
        now_ms = _now_ms()
        self._armed[index] = False
        self._last_fire_ms[index] = now_ms
        signal = ArbSignal(
            pair_id=pair.id,
            condition=pair.condition,
            target=pair.target,
            cost=cost,
            edge=pair.edge,
            size=size,
            legs=legs,
            detected_ts_ms=now_ms,
        )
        self.publish(signal)
        legs_log = ", ".join(
            f"{leg.venue}:{leg.asset_id[:_ID_PREVIEW_CHARS]} ask={leg.price}/{leg.size}"
            f" x{leg.weight}"
            for leg in legs
        )
        logger.info(
            "arb_signal pair_id={} cost={} target={} edge={} size={} detected_ts={} legs=[{}]",
            signal.pair_id,
            signal.cost,
            signal.target,
            signal.edge,
            signal.size,
            signal.detected_ts_ms,
            legs_log,
        )
