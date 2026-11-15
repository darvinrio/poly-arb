"""Telegram sink: render subscribed bus events to text and post them to a chat.

Callers register ``(event_type, handler)`` pairs at construction; the service
subscribes to the bus with an exact-type filter derived from that registry, so
unknown events never reach its queue. On each matching event the sync handler
is called and its returned string is posted to the configured chat via the Bot
API ``sendMessage``. Events are pumped sequentially, which is the natural rate
limiter. Hardening: messages are truncated to Telegram's 4096-char limit,
HTTP 429 responses are honored with a ``retry_after`` backoff and a bounded
retry, and drop warnings are rate-limited to one line per window so a
persistent outage cannot flood the logs. Handler exceptions and send errors
are logged at warning and the message is dropped — a Telegram outage never
raises into ``run_all`` and so never cancels the other services.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Final

import httpx
from loguru import logger

from src.core.bus import EventBus
from src.core.service import Subscriber
from src.sinks.telegram.config import API_TOKEN, CHAT_ID

SEND_MESSAGE_URL: str = f"https://api.telegram.org/bot{API_TOKEN}/sendMessage"
"""Bot API endpoint that posts one message to the configured chat."""

HTTP_TIMEOUT: float = 10.0
"""Per-request timeout in seconds; a timeout drops the message instead of stalling the pump."""

MAX_MESSAGE_CHARS: Final[int] = 4096
"""Telegram's per-message text limit; longer messages are truncated before sending."""

DROP_WARNING_INTERVAL_SECONDS: Final[float] = 30.0
"""Minimum seconds between drop warnings; drops inside a window are summarized with the next one."""

MAX_SEND_ATTEMPTS: Final[int] = 3
"""Total sendMessage attempts per message: the first plus up to two 429-backoff retries."""

HTTP_TOO_MANY_REQUESTS: Final[int] = 429
"""Status code that triggers the ``retry_after`` backoff-and-retry path."""

RETRY_AFTER_FALLBACK_SECONDS: Final[float] = 5.0
"""Backoff used when a 429 response carries no usable ``parameters.retry_after`` value."""

RETRY_AFTER_MAX_SECONDS: Final[float] = 60.0
"""Upper clamp on a server-provided ``retry_after`` so one response cannot stall the pump."""

PROBE_MESSAGE: Final[str] = "poly-arb arm probe: telegram delivery confirmed"
"""Nonce sent by :func:`probe_delivery`; its message id is returned to the caller."""


def probe_delivery() -> str:
    """Send one nonce message and require a real Bot API success.

    Configured credentials are not delivery. An armed run checks this before it
    builds a venue client: a wrong, revoked or rotated token, a wrong chat id or
    a network outage must refuse the run rather than leave the only live alert
    channel silently dead.

    Returns:
        The Bot API ``message_id`` of the delivered probe.

    Raises:
        RuntimeError: If the request fails, the status is not 2xx, the body is
            not JSON, or the Bot API does not answer ``{"ok": true}``.
    """
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{API_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": PROBE_MESSAGE},
            timeout=HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"telegram delivery probe failed: {exc!r}") from None
    if not response.is_success:
        raise RuntimeError(
            f"telegram delivery probe returned HTTP {response.status_code}: {response.text[:200]}"
        )
    try:
        body = response.json()
    except ValueError:
        raise RuntimeError("telegram delivery probe returned a non-JSON body") from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError(f"telegram delivery probe was not accepted: {body!r}")
    result = body.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if message_id is None:
        raise RuntimeError(f"telegram delivery probe carried no message id: {body!r}")
    return str(message_id)


type EventFormatter = Callable[..., str]
"""Sync formatter called with its event type; its return string is the message text.

Parameters are ``...`` because each formatter's argument is fixed by its registry
key, and ``Callable[[object], str]`` would reject those narrower signatures
(callable parameters are contravariant).
"""


def _retry_after_seconds(response: httpx.Response) -> float:
    """Extract the backoff delay from a Telegram 429 response.

    Args:
        response: The 429 response whose ``parameters.retry_after`` field is read.

    Returns:
        The delay in seconds clamped to ``[0, RETRY_AFTER_MAX_SECONDS]``, or
        ``RETRY_AFTER_FALLBACK_SECONDS`` when the field is absent or malformed.
    """
    try:
        parameters = response.json().get("parameters") or {}
        value = parameters.get("retry_after")
        if value is None:
            return RETRY_AFTER_FALLBACK_SECONDS
        return max(0.0, min(float(value), RETRY_AFTER_MAX_SECONDS))
    except (AttributeError, TypeError, ValueError):
        return RETRY_AFTER_FALLBACK_SECONDS


class TelegramService(Subscriber):
    """Sends handler-formatted text of subscribed events to a Telegram chat.

    The service subscribes to exactly the handler registry's event types;
    each event is rendered by its sync handler and posted sequentially in the
    run loop. Messages are truncated to 4096 chars, 429 responses back off by
    ``retry_after`` and retry a bounded number of times, and drop warnings are
    rate-limited. Failures are logged and dropped, never raised.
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
        self._last_drop_warning: float = float("-inf")
        """Monotonic time of the last emitted drop warning; ``-inf`` makes the first drop log."""
        self._suppressed_drops: int = 0
        """Drops silently swallowed since the last drop warning, reported with the next one."""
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
                self._warn_drop(f"{type(event).__name__} event: handler failed: {exc!r}")
                continue
            await self._send(text)

    async def shutdown(self) -> None:
        """Close the HTTP client; idempotent and safe to call after run was cancelled."""
        await self._client.aclose()

    async def _send(self, text: str) -> None:
        """Post one message to the configured chat, logging and dropping on failure.

        The text is truncated to ``MAX_MESSAGE_CHARS``; a 429 response backs
        off for its ``retry_after`` seconds and retries up to
        ``MAX_SEND_ATTEMPTS`` total attempts. Network errors and non-success
        responses are reported through the rate-limited drop warning.

        Args:
            text: Message text to send.
        """
        if len(text) > MAX_MESSAGE_CHARS:
            logger.debug(
                "telegram message truncated from {} to {} chars", len(text), MAX_MESSAGE_CHARS
            )
            text = text[:MAX_MESSAGE_CHARS]
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._client.post(
                    SEND_MESSAGE_URL, json={"chat_id": CHAT_ID, "text": text}
                )
            except httpx.HTTPError as exc:
                self._warn_drop(f"network error: {exc!r}", text)
                return
            if response.status_code != HTTP_TOO_MANY_REQUESTS or attempt >= MAX_SEND_ATTEMPTS:
                break
            delay = _retry_after_seconds(response)
            logger.warning(
                "telegram rate limited (429), backing off {:.0f}s before retry {}/{}",
                delay,
                attempt + 1,
                MAX_SEND_ATTEMPTS,
            )
            await asyncio.sleep(delay)
        self._report(response, text)

    def _report(self, response: httpx.Response, text: str) -> None:
        """Log the outcome of the final send attempt for one message.

        Args:
            response: The last ``sendMessage`` response received.
            text: The (already truncated) message text that was sent.
        """
        if response.is_success:
            logger.info("telegram sent: {}", text)
        else:
            self._warn_drop(f"HTTP {response.status_code}: {response.text[:200]}", text)

    def _warn_drop(self, reason: str, text: str | None = None) -> None:
        """Log a dropped message at warning, rate-limited to one line per window.

        The first drop after the window elapsed logs immediately; drops inside
        the window are counted and reported as a suppressed total with the next
        warning, so a persistent outage (e.g. a wrong chat id) cannot flood the
        logs.

        Args:
            reason: Why the message was dropped (handler failure, network error, HTTP status).
            text: The dropped message text, when there is one.
        """
        now = time.monotonic()
        if now - self._last_drop_warning < DROP_WARNING_INTERVAL_SECONDS:
            self._suppressed_drops += 1
            return
        suppressed = self._suppressed_drops
        self._last_drop_warning = now
        self._suppressed_drops = 0
        suffix = f" (+{suppressed} further drops suppressed)" if suppressed else ""
        if text is None:
            logger.warning("telegram dropped: {}{}", reason, suffix)
        else:
            logger.warning("telegram dropped {!r}: {}{}", text, reason, suffix)
