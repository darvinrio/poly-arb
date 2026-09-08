"""Event Bus for publishing and subscribing to events."""

import asyncio


class EventBus:
    """Event Bus for publishing and subscribing to events."""

    def __init__(self):
        """Initialize."""
        self._queues: list[tuple[asyncio.Queue, set[type] | None]] = []

    def subscribe(self, event_types: set[type] | None = None) -> asyncio.Queue:
        """Subscribe to events of the specified types."""
        q = asyncio.Queue()
        self._queues.append((q, event_types))
        return q

    def publish(self, event):
        """Publish an event to all subscribed queues."""
        for q, types in self._queues:
            if types is None or type(event) in types:
                q.put_nowait(event)
