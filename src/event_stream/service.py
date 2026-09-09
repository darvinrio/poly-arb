"""Uniform service composition: the Service protocol and the compose-and-run runner.

Services run concurrently until the first one exits; the runner then cancels
the rest and shuts every service down in reverse order, so the last-listed
dependency-independent cleanup (the sink's final flush) happens after every
producer has stopped.
"""

import asyncio
import signal
from collections.abc import Sequence
from typing import Protocol

from loguru import logger


class Service(Protocol):
    """A long-running component with a uniform lifecycle.

    Implementations conform structurally: ``run`` pumps or streams until
    cancelled, ``shutdown`` releases resources idempotently and is called
    only after every run task has stopped.
    """

    async def run(self) -> None:
        """Run until cancelled by the runner."""
        ...

    async def shutdown(self) -> None:
        """Release resources; idempotent and safe to call after run was cancelled."""
        ...


def ensure_sigint() -> None:
    """Restore the default SIGINT handler when the process inherited SIG_IGN.

    Non-interactive parents (backgrounded shells, some supervisors) start
    children with SIGINT set to ignore; without this, Ctrl-C never reaches
    the runner and the sink's shutdown flush never runs.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)


async def run_all(services: Sequence[Service]) -> None:
    """Run services concurrently until the first exits, then stop everything.

    Fail-fast: when any service exits — normally or with an error — the
    remaining run tasks are cancelled and each service shuts down in reverse
    order. The first service error is re-raised after cleanup completes, so
    shutdown (and the sink's final flush) always runs.

    Args:
        services: Services to run, in start order; shutdown reverses this order.

    Raises:
        BaseException: The exception raised by the first failing service, if any.
    """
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
            await service.shutdown()
    if error is not None:
        raise error
