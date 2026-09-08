"""Event Bus for publishing and subscribing to events."""

import asyncio
from collections.abc import Set as AbstractSet
from typing import cast


class EventBus:
    """Event Bus for publishing and subscribing to events."""

    def __init__(self) -> None:
        """Initialize with no subscribers."""
        self._queues: list[tuple[asyncio.Queue[object], AbstractSet[type] | None]] = []

    def subscribe[T](self, event_types: set[type[T]] | None = None) -> asyncio.Queue[T]:
        """Subscribe to events of the specified types."""
        q: asyncio.Queue[object] = asyncio.Queue()
        self._queues.append((q, event_types))
        return cast("asyncio.Queue[T]", q)

    def publish(self, event: object) -> None:
        """Publish an event to all subscribed queues."""
        for q, types in self._queues:
            if types is None or type(event) in types:
                q.put_nowait(event)
