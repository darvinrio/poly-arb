"""Service hierarchy and the compose-and-run runner.

A service is wired only via the bus: ``Service`` is an ABC holding the bus,
``Publisher`` and ``Subscriber`` expose the bus capabilities, and concrete
services declare what they are by their bases. Every service also declares its
wiring as class-level ``SUBSCRIBES_TO``/``PUBLISHES`` tuples, which the runner
logs at startup so the declared topology is verifiable on every run. Services
run concurrently until the first one exits; the runner then cancels the rest
and shuts every service down in reverse order, so the last-listed
dependency-independent cleanup (the sink's final flush) happens after every
producer has stopped.
"""

import asyncio
import signal
from abc import ABC, abstractmethod
from collections.abc import Sequence

from loguru import logger

from src.core.bus import EventBus

type ServiceMessages = tuple[type[object], ...]
"""Bus message types declared by a service, for ``SUBSCRIBES_TO``/``PUBLISHES`` wiring."""


class Service(ABC):
    """A long-running component wired to the event bus.

    Subclasses pick their capabilities via the ``Publisher``/``Subscriber``
    mixins; the bus is set in the constructor. ``run`` pumps or streams until
    cancelled, ``shutdown`` releases resources idempotently and is called
    only after every run task has stopped. Subclasses also declare their bus
    wiring with ``SUBSCRIBES_TO``/``PUBLISHES`` tuples, so grepping those
    names gives the full topology map.
    """

    SUBSCRIBES_TO: ServiceMessages = ()
    """Event types this service consumes; ``()`` when none are subscribed or derived at runtime."""

    PUBLISHES: ServiceMessages = ()
    """Event types this service produces; ``()`` when it publishes nothing."""

    def __init__(self, bus: EventBus) -> None:
        """Wire the service to the event bus.

        Args:
            bus: The bus this service publishes to or subscribes on.
        """
        self.bus = bus

    @abstractmethod
    async def run(self) -> None:
        """Run until cancelled by the runner."""

    async def drain(self) -> None:  # noqa: B027 — deliberate no-op default; sinks override
        """Publish or persist events already queued before shutdown.

        The default is a no-op: producers have no queue of their own. Sinks
        override it so a report published by a service that was still awaiting
        an in-flight venue answer reaches its destination instead of a dead
        queue.
        """

    async def shutdown(self) -> None:  # noqa: B027 — deliberate no-op default; only the sink overrides
        """Release resources; idempotent and safe to call after run was cancelled."""


class Publisher(Service):
    """A service capability mixin that publishes events to the bus."""

    def publish(self, event: object) -> None:
        """Publish an event to the bus.

        Args:
            event: The event to broadcast to subscribers.
        """
        self.bus.publish(event)


class Subscriber(Service):
    """A service capability mixin that subscribes to bus event types."""

    def subscribe[T](self, event_types: set[type[T]] | None = None) -> asyncio.Queue[T]:
        """Subscribe to events of the specified types.

        Args:
            event_types: Exact event types to receive, or None to receive every event.

        Returns:
            A typed queue delivering the subscribed events.
        """
        return self.bus.subscribe(event_types)


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    """Turn a termination signal into the runner's normal interrupt path.

    Args:
        _signum: Signal number delivered by the OS.
        _frame: Interpreter frame, unused.
    """
    raise KeyboardInterrupt


def ensure_sigint() -> None:
    """Install graceful SIGINT and SIGTERM handlers.

    Non-interactive parents (backgrounded shells, some supervisors) start
    children with SIGINT set to ignore; without this, Ctrl-C never reaches
    the runner and the sink's shutdown flush never runs. SIGTERM is handled the
    same way so a supervisor's stop request flushes the report instead of
    killing the process between the venue answer and the parquet write.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)


async def run_all(services: Sequence[Service]) -> None:
    """Run services concurrently until the first exits, then stop everything.

    Fail-fast: when any service exits — normally or with an error — the
    remaining run tasks are cancelled and each service shuts down in reverse
    order. The first service error is re-raised after cleanup completes, so
    shutdown (and the sink's final flush) always runs. Before starting, the
    declared topology of every service is logged, one line per service.

    Args:
        services: Services to run, in start order; shutdown reverses this order.

    Raises:
        BaseException: The exception raised by the first failing service, if any.
    """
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
