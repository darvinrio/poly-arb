"""Playing with streams."""

import asyncio
import random

from src.common.models import IntMessage, StringMessage
from src.event_stream.bus import EventBus


async def publish(stream):
    """Publishes random messages to the stream."""
    while True:
        n = random.randint(0, 5)
        if n % 2 == 0:
            stream.publish(IntMessage(n))
        else:
            stream.publish(StringMessage("lol " * n))
        await asyncio.sleep(n)


async def int_subscribe(stream):
    """Subscribes to IntMessages and prints them."""
    a = stream.subscribe({IntMessage})

    while True:
        event = await a.get()
        print(f"Int: {event.value}")


async def string_subscribe(stream):
    """Subscribes to StringMessages and IntMessages and prints them."""
    a = stream.subscribe({StringMessage, IntMessage})

    while True:
        event = await a.get()
        print(f"String: {event.value}")


async def main():
    """Main function."""
    stream = EventBus()

    await asyncio.gather(
        publish(stream),
        int_subscribe(stream),
        string_subscribe(stream),
    )


if __name__ == "__main__":
    asyncio.run(main())
