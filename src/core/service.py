"""Service hierarchy and the compose-and-run runner."""

import asyncio
import signal
from abc import ABC, abstractmethod
from collections.abc import Sequence

from loguru import logger

from src.core.bus import EventBus

type ServiceMessages = tuple[type[object], ...]
"""Bus message types declared by a service, for ``SUBSCRIBES_TO``/``PUBLISHES`` wiring."""


class Service(ABC):
    """A long-running component wired to the event bus."""

    SUBSCRIBES_TO: ServiceMessages = ()
    """Event types this service consumes; ``()`` when none are subscribed or derived at runtime."""

    PUBLISHES: ServiceMessages = ()
    """Event types this service produces; ``()`` when it publishes nothing."""

    def __init__(self, bus: EventBus) -> None:
        """Wire the service to the event bus."""
        self.bus = bus

    @abstractmethod
    async def run(self) -> None:
        """Run until cancelled by the runner."""

    async def drain(self) -> None:  # noqa: B027 — deliberate no-op default; sinks override
        """Publish or persist events already queued before shutdown."""

    async def shutdown(self) -> None:  # noqa: B027 — deliberate no-op default; only the sink overrides
        """Release resources; idempotent and safe to call after run was cancelled."""


class Publisher(Service):
    """A service capability mixin that publishes events to the bus."""

    def publish(self, event: object) -> None:
        """Publish an event to the bus."""
        self.bus.publish(event)


class Subscriber(Service):
    """A service capability mixin that subscribes to bus event types."""

    def subscribe[T](self, event_types: set[type[T]] | None = None) -> asyncio.Queue[T]:
        """Subscribe to events of the specified types."""
        return self.bus.subscribe(event_types)


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    """Turn a termination signal into the runner's normal interrupt path."""
    raise KeyboardInterrupt


def ensure_sigint() -> None:
    """Install graceful SIGINT and SIGTERM handlers."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)


async def run_all(services: Sequence[Service]) -> None:
    """Run services concurrently until the first exits, then stop everything."""
    for service in services:
        logger.info(
            "{} topology: subscribes=[{}] publishes=[{}]",
            type(service).__name__,
            ", ".join(t.__name__ for t in service.SUBSCRIBES_TO),
            ", ".join(t.__name__ for t in service.PUBLISHES),
        )
    tasks = [asyncio.create_task(s.run(), name=type(s).__name__) for s in services]
    error: BaseException | None = None
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is None:
                logger.warning("{} exited unexpectedly", task.get_name())
                continue
            logger.warning("{} failed: {!r}", task.get_name(), exc)
            if error is None:
                error = exc
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for service in reversed(services):
            try:
                await service.shutdown()
            except Exception as exc:
                logger.warning(
                    "{} shutdown failed: {!r}; continuing with the remaining services",
                    type(service).__name__,
                    exc,
                )
    if error is not None:
        raise error
