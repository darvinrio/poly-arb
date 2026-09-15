"""Telegram sink: render subscribed bus events to text and post them to a chat.

Callers register ``(event_type, handler)`` pairs at construction; the service
subscribes to the bus with an exact-type filter derived from that registry, so
unknown events never reach its queue. On each matching event the sync handler
is called and its returned string is posted to the configured chat via the Bot
API ``sendMessage``. Events are pumped sequentially, which is the natural rate
limiter. Handler exceptions and send errors are logged at warning and the
message is dropped — a Telegram outage never raises into ``run_all`` and so
never cancels the other services.
"""

import asyncio
from collections.abc import Callable, Mapping

import httpx
from loguru import logger

from src.core.bus import EventBus
from src.core.service import Subscriber
from src.sinks.telegram.config import API_TOKEN, CHAT_ID

SEND_MESSAGE_URL: str = f"https://api.telegram.org/bot{API_TOKEN}/sendMessage"
"""Bot API endpoint that posts one message to the configured chat."""

HTTP_TIMEOUT: float = 10.0
"""Per-request timeout in seconds; a timeout drops the message instead of stalling the pump."""

type EventFormatter = Callable[..., str]
"""Sync formatter called with its event type; its return string is the message text.

Parameters are ``...`` because each formatter's argument is fixed by its registry
key, and ``Callable[[object], str]`` would reject those narrower signatures
(callable parameters are contravariant).
"""


class TelegramService(Subscriber):
    """Sends handler-formatted text of subscribed events to a Telegram chat.

    The service subscribes to exactly the handler registry's event types;
    each event is rendered by its sync handler and posted sequentially in the
    run loop. Failures are logged and dropped, never raised.
    """

    def __init__(self, bus: EventBus, handlers: Mapping[type[object], EventFormatter]) -> None:
        """Register handlers, subscribe to exactly their event types and open the HTTP client.

        Args:
            bus: Event bus to subscribe to; the subscription filter is derived
                from ``handlers``, which stays the single control of what is sent.
            handlers: ``(event_type, formatter)`` pairs; each formatter returns
                the message text for its event type.
        """
        super().__init__(bus)
        self._handlers: dict[type[object], EventFormatter] = dict(handlers)
        self.SUBSCRIBES_TO = tuple(self._handlers)
        self._queue: asyncio.Queue[object] = self.subscribe(set(self._handlers))
        self._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
        logger.info(
            "telegram service subscribed to bus, filtered to {} event types: {}",
            len(self._handlers),
            ", ".join(sorted(t.__name__ for t in self._handlers)),
        )

    async def run(self) -> None:
        """Pump the filtered bus queue: render each event and post it, until cancelled.

        Handler exceptions and send errors are logged at warning and the
        message is dropped; nothing propagates to the runner.
        """
        while True:
            event = await self._queue.get()
            handler = self._handlers.get(type(event))
            if handler is None:
                logger.warning("dropped unregistered event type: {}", type(event).__name__)
                continue
            try:
                text = handler(event)
            except Exception as exc:
                logger.warning("dropped {} event: handler failed: {!r}", type(event).__name__, exc)
                continue
            await self._send(text)

    async def shutdown(self) -> None:
        """Close the HTTP client; idempotent and safe to call after run was cancelled."""
        await self._client.aclose()

    async def _send(self, text: str) -> None:
        """Post one message to the configured chat, logging and dropping on failure.

        Args:
            text: Message text to send.
        """
        try:
            response = await self._client.post(
                SEND_MESSAGE_URL, json={"chat_id": CHAT_ID, "text": text}
            )
        except httpx.HTTPError as exc:
            logger.warning("telegram send dropped {!r}: network error: {!r}", text, exc)
            return
        if not response.is_success:
            logger.warning(
                "telegram send dropped {!r}: HTTP {}: {}",
                text,
                response.status_code,
                response.text[:200],
            )
            return
        logger.info("telegram sent: {}", text)
