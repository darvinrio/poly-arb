"""Entry point: publish sample events to the bus and send them to Telegram.

A local ``SamplePublisher`` emits a random ``IntMessage`` or ``StringMessage``
every 1–5s forever, and the ``TelegramService`` renders each into a message
posted to the configured chat. Ctrl-C is the only exit; verify by watching a
message land in the chat every 1–5s.
"""

import asyncio
import random
from typing import Final

from loguru import logger

from src.common.logs import setup_logging
from src.common.models import IntMessage, StringMessage
from src.core.bus import EventBus
from src.core.service import Publisher, ServiceMessages, ensure_sigint, run_all
from src.sinks.telegram.service import TelegramService

SAMPLE_MIN_SECONDS: Final[int] = 1
"""Minimum seconds between sample publishes."""

SAMPLE_MAX_SECONDS: Final[int] = 5
"""Maximum seconds between sample publishes."""


class SamplePublisher(Publisher):
    """Emits a random sample event every 1–5s forever, modeled on ``archive/stream_testing.py``."""

    PUBLISHES: ServiceMessages = (IntMessage, StringMessage)

    async def run(self) -> None:
        """Publish a random sample event every 1–5 seconds until cancelled."""
        while True:
            n = random.randint(0, 5)
            if n % 2 == 0:
                self.publish(IntMessage(n))
            else:
                self.publish(StringMessage("lol " * n))
            await asyncio.sleep(random.randint(SAMPLE_MIN_SECONDS, SAMPLE_MAX_SECONDS))


def format_int(event: IntMessage) -> str:
    """Format an ``IntMessage`` for Telegram.

    Args:
        event: The integer sample event.

    Returns:
        The message text.
    """
    return f"int: {event.value}"


def format_string(event: StringMessage) -> str:
    """Format a ``StringMessage`` for Telegram.

    Args:
        event: The string sample event.

    Returns:
        The message text.
    """
    return f"string: {event.value!r}"


def main() -> None:
    """Run the sample publisher and the Telegram service until Ctrl-C."""
    setup_logging("telegram")
    bus = EventBus()
    telegram = TelegramService(bus, {IntMessage: format_int, StringMessage: format_string})
    publisher = SamplePublisher(bus)
    try:
        ensure_sigint()
        asyncio.run(run_all([telegram, publisher]))
    except KeyboardInterrupt:
        logger.info("stopped by user")


if __name__ == "__main__":
    main()
