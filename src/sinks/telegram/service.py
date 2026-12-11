"""Telegram sink: render subscribed bus events to text and post them to a chat.

Callers register ``(event_type, handler)`` pairs at construction; the service
subscribes to the bus with an exact-type filter derived from that registry, so
unknown events never reach its queue. On each matching event the sync handler
is called and its returned string is posted to the configured chat via the Bot
API ``sendMessage``. A registry entry may be a plain formatter (plain message)
or a ``MessageFormatter`` that marks its text for ``parse_mode=HTML``, so an
alert's escaped ``<pre>`` table renders as fixed-width text. Events are pumped
sequentially, which is the natural rate limiter. Hardening: messages are split
to Telegram's 4096-UTF-16-unit limit
(never truncating and never splitting a surrogate pair), HTTP 429 responses are
honored with a ``retry_after`` backoff and a bounded retry, drop warnings are
rate-limited to one line per window so a persistent outage cannot flood the
logs, and the bot token is redacted from every log and exception string. Handler
exceptions and send errors are logged at warning and the message is dropped — a
Telegram outage never raises into ``run_all`` and so never cancels the other
services.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Final, NamedTuple

import httpx
from loguru import logger

from src.core.bus import EventBus
from src.core.service import Subscriber
from src.sinks.telegram.config import API_TOKEN, CHAT_ID

SEND_MESSAGE_URL: str = f"https://api.telegram.org/bot{API_TOKEN}/sendMessage"
"""Bot API endpoint that posts one message to the configured chat."""

HTTP_TIMEOUT: float = 10.0
"""Per-request timeout in seconds; a timeout drops the message instead of stalling the pump."""

MAX_MESSAGE_UTF16_UNITS: Final[int] = 4096
"""Telegram's per-message text limit in UTF-16 code units; longer text is split."""

REDACTED_TOKEN: Final[str] = "<redacted>"
"""Replacement for the bot token in logs and exception text."""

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

HTML_PARSE_MODE: Final[str] = "HTML"
"""Telegram ``parse_mode`` for marked formatters; plain formatters send none."""

PROBE_MESSAGE: Final[str] = "poly-arb arm probe: telegram delivery confirmed"
"""Nonce sent by :func:`probe_delivery`; its message id is returned to the caller."""


def _redact(text: str) -> str:
    """Replace every occurrence of the configured bot token with ``<redacted>``.

    The token is part of the ``sendMessage`` URL, so HTTP client exceptions and
    error bodies can echo it. Redacting at the logging/exception boundary keeps
    the secret out of the audit file regardless of which transport error fired.

    Args:
        text: Log line or exception text that may contain the token.

    Returns:
        ``text`` with ``API_TOKEN`` replaced by ``<redacted>``.
    """
    if not API_TOKEN:
        return text
    return text.replace(API_TOKEN, REDACTED_TOKEN)


def _utf16_units(text: str) -> int:
    """Return the number of UTF-16 code units in ``text``.

    Args:
        text: Text to measure.

    Returns:
        One unit per BMP code point and two per astral code point (emoji etc.).
    """
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _split_message(text: str) -> list[str]:
    """Split ``text`` into chunks of at most 4096 UTF-16 code units.

    Telegram counts its per-message limit in UTF-16 code units, not Python code
    points, so a character outside the BMP consumes two units. Chunks are cut
    only between code points, which also means a surrogate pair is never split.

    Args:
        text: Full message text.

    Returns:
        One or more chunks, each at most ``MAX_MESSAGE_UTF16_UNITS`` units.
        Empty text yields one empty chunk so callers still send it.
    """
    if not text:
        return [""]
    chunks: list[str] = []
    current: list[str] = []
    units = 0
    for char in text:
        char_units = 2 if ord(char) > 0xFFFF else 1
        if units + char_units > MAX_MESSAGE_UTF16_UNITS:
            chunks.append("".join(current))
            current = []
            units = 0
        current.append(char)
        units += char_units
    chunks.append("".join(current))
    return chunks


def probe_delivery() -> str:
    """Send one nonce message and require a real Bot API success.

    Configured credentials are not delivery. An armed run checks this before it
    builds a venue client: a wrong, revoked or rotated token, a wrong chat id or
    a network outage must refuse the run rather than leave the only live alert
    channel silently dead. Every raised message is token-redacted.

    Returns:
        The Bot API ``message_id`` of the delivered probe.

    Raises:
        RuntimeError: If the request fails, the status is not 2xx, the body is
            not JSON, or the Bot API does not answer ``{"ok": true}``.
    """
    try:
        response = httpx.post(
            SEND_MESSAGE_URL,
            json={"chat_id": CHAT_ID, "text": PROBE_MESSAGE},
            timeout=HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(_redact(f"telegram delivery probe failed: {exc!r}")) from None
    if not response.is_success:
        raise RuntimeError(
            _redact(
                f"telegram delivery probe returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )
        )
    try:
        body = response.json()
    except ValueError:
        raise RuntimeError("telegram delivery probe returned a non-JSON body") from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError(_redact(f"telegram delivery probe was not accepted: {body!r}"))
    result = body.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if message_id is None:
        raise RuntimeError(_redact(f"telegram delivery probe carried no message id: {body!r}"))
    return str(message_id)


type EventFormatter = Callable[..., str]
"""Sync formatter called with its event type; its return string is the message text.

Parameters are ``...`` because each formatter's argument is fixed by its registry
key, and ``Callable[[object], str]`` would reject those narrower signatures
(callable parameters are contravariant).
"""


class MessageFormatter(NamedTuple):
    """A formatter paired with the Telegram parse mode its text needs.

    Attributes:
        formatter: Sync callable rendering one event as message text.
        parse_mode: Parse mode for that text, or None for a plain message.
    """

    formatter: EventFormatter
    parse_mode: str | None = None


type HandlerEntry = EventFormatter | MessageFormatter
"""Registry value: a plain formatter or one marked with a parse mode."""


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
    run loop. Messages are split into UTF-16-safe chunks, 429 responses back off
    by ``retry_after`` and retry a bounded number of times, and drop warnings
    are rate-limited. A failed chunk is logged and the remaining chunks are still
    attempted. Failures are logged and dropped, never raised.
    """

    def __init__(self, bus: EventBus, handlers: Mapping[type[object], HandlerEntry]) -> None:
        """Register handlers, subscribe to exactly their event types and open the HTTP client.

        Args:
            bus: Event bus to subscribe to; the subscription filter is derived
                from ``handlers``, which stays the single control of what is sent.
            handlers: ``(event_type, formatter)`` pairs; a plain callable sends
                plain text, a ``MessageFormatter`` sets its ``parse_mode``.
        """
        super().__init__(bus)
        self._handlers: dict[type[object], MessageFormatter] = {
            event_type: (
                handler
                if isinstance(handler, MessageFormatter)
                else MessageFormatter(formatter=handler)
            )
            for event_type, handler in handlers.items()
        }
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
            await self._handle(await self._queue.get())

    async def _handle(self, event: object) -> None:
        """Render and send one queued event.

        Args:
            event: Event delivered by the bus subscription.
        """
        handler = self._handlers.get(type(event))
        if handler is None:
            logger.warning("dropped unregistered event type: {}", type(event).__name__)
            return
        try:
            text = handler.formatter(event)
        except Exception as exc:
            self._warn_drop(f"{type(event).__name__} event: handler failed: {exc!r}")
            return
        await self._send(text, handler.parse_mode)

    async def drain(self) -> None:
        """Send every event already queued, bounded to what is present now.

        The runner cancels ``run`` before calling this, so a final exposure
        report published by an execution service that was awaiting an in-flight
        venue answer is still in the queue. Draining it is what makes the alert
        channel survive shutdown.
        """
        while True:
            try:
                event = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            await self._handle(event)

    async def shutdown(self) -> None:
        """Drain queued messages, then close the HTTP client; idempotent."""
        await self.drain()
        await self._client.aclose()

    async def _send(self, text: str, parse_mode: str | None) -> None:
        """Post every chunk of ``text`` sequentially, continuing after a failed chunk.

        The text is split to ``MAX_MESSAGE_UTF16_UNITS`` UTF-16 code units. Each
        chunk is attempted independently; a failure (network error, non-success
        status) is logged through the rate-limited drop warning and the next
        chunk is still sent.

        Args:
            text: Message text to send.
            parse_mode: Telegram parse mode to set, or None for a plain message.
        """
        chunks = _split_message(text)
        if len(chunks) > 1:
            logger.debug(
                "telegram message split into {} chunks ({} UTF-16 units)",
                len(chunks),
                _utf16_units(text),
            )
        for index, chunk in enumerate(chunks, start=1):
            await self._send_chunk(chunk, index, len(chunks), parse_mode)

    async def _send_chunk(self, text: str, index: int, total: int, parse_mode: str | None) -> None:
        """Post one chunk, honoring a 429 ``retry_after`` up to a bounded attempt count.

        Args:
            text: Chunk text, already within the UTF-16 limit.
            index: One-based position of the chunk in the message.
            total: Total number of chunks in the message.
            parse_mode: Telegram parse mode to set, or None for a plain message.
        """
        label = f"chunk {index}/{total}: " if total > 1 else ""
        payload: dict[str, object] = {"chat_id": CHAT_ID, "text": text}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._client.post(SEND_MESSAGE_URL, json=payload)
            except httpx.HTTPError as exc:
                self._warn_drop(f"{label}network error: {exc!r}", text)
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
        self._report(response, text, label)

    def _report(self, response: httpx.Response, text: str, label: str = "") -> None:
        """Log the outcome of the final send attempt for one chunk.

        Args:
            response: The last ``sendMessage`` response received.
            text: The chunk text that was sent.
            label: Optional chunk prefix for multi-chunk messages.
        """
        if response.is_success:
            logger.info("telegram sent: {}", _redact(text))
        else:
            self._warn_drop(f"{label}HTTP {response.status_code}: {response.text[:200]}", text)

    def _warn_drop(self, reason: str, text: str | None = None) -> None:
        """Log a dropped message at warning, rate-limited to one line per window.

        The first drop after the window elapsed logs immediately; drops inside
        the window are counted and reported as a suppressed total with the next
        warning, so a persistent outage (e.g. a wrong chat id) cannot flood the
        logs. Both the reason and the message text are token-redacted before
        they reach the log.

        Args:
            reason: Why the message was dropped (handler failure, network error, HTTP status).
            text: The dropped message text, when there is one.
        """
        reason = _redact(reason)
        if text is not None:
            text = _redact(text)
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
