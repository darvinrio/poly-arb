"""Event Bus for publishing and subscribing to events."""

import asyncio
from collections.abc import Set as AbstractSet
from typing import cast

from loguru import logger


class EventBus:
    """Event Bus for publishing and subscribing to events.

    Matching stays exact-type: a queue receives an event only when its filter is
    ``None`` or contains ``type(event)``. Publish-side counters make drops
    visible without changing that contract; an event with no matching queue is
    dead-lettered and logged once per event type so a missing subscription shows
    up in the logs without flooding them.
    """

    def __init__(self) -> None:
        """Initialize with no subscribers and zeroed counters."""
        self._queues: list[tuple[asyncio.Queue[object], AbstractSet[type] | None]] = []
        self._published: int = 0
        self._delivered: int = 0
        self._dead_lettered: int = 0
        self._dead_lettered_types: set[type[object]] = set()

    def subscribe[T](self, event_types: set[type[T]] | None = None) -> asyncio.Queue[T]:
        """Subscribe to events of the specified types."""
        q: asyncio.Queue[object] = asyncio.Queue()
        self._queues.append((q, event_types))
        return cast("asyncio.Queue[T]", q)

    def publish(self, event: object) -> None:
        """Publish an event to all subscribed queues.

        A queue matches when its filter is ``None`` or contains the event's exact
        type. When no queue matches, the event is counted as dead-lettered and
        logged at DEBUG once for that event type.

        Args:
            event: Event instance to deliver.
        """
        self._published += 1
        delivered = False
        for q, types in self._queues:
            if types is None or type(event) in types:
                q.put_nowait(event)
                self._delivered += 1
                delivered = True
        if delivered:
            return
        self._dead_lettered += 1
        event_type = type(event)
        if event_type not in self._dead_lettered_types:
            self._dead_lettered_types.add(event_type)
            logger.debug("bus event has no subscriber: {}", event_type.__name__)

    def stats(self) -> dict[str, int]:
        """Return the bus counters and the current subscriber count.

        Returns:
            A dict with ``published``, ``delivered`` (queue deliveries, so one
            event fanned out to three queues counts three), ``dead_lettered``
            (events with no matching queue) and ``subscribers`` (registered
            queues).
        """
        return {
            "published": self._published,
            "delivered": self._delivered,
            "dead_lettered": self._dead_lettered,
            "subscribers": len(self._queues),
        }
