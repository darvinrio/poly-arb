import asyncio
import random

from src.common.models import IntMessage
from src.event_stream.bus import EventBus


async def publish(stream):
    while True:
        n = random.randint(0, 5)
        stream.publish(IntMessage(n))
        await asyncio.sleep(n)


async def subscribe(stream):
    a = stream.subscribe({IntMessage})

    while True:
        event = await a.get()
        print(f"Wow: {event.value}")


async def main():
    stream = EventBus()

    await asyncio.gather(
        publish(stream),
        subscribe(stream),
    )


if __name__ == "__main__":
    asyncio.run(main())
