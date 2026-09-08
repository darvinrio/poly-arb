import asyncio


class EventBus:
    def __init__(self):
        self._queues: list[tuple[asyncio.Queue, set[type] | None]] = []

    def subscribe(self, event_types: set[type] | None = None) -> asyncio.Queue:
        q = asyncio.Queue()
        self._queues.append((q, event_types))
        return q

    def publish(self, event):
        for q, types in self._queues:
            if types is None or type(event) in types:
                q.put_nowait(event)
