"""Telegram sink: render subscribed bus events to text and post them to a chat."""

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
    """Replace every occurrence of the configured bot token with ``<redacted>``."""
    if not API_TOKEN:
        return text
    return text.replace(API_TOKEN, REDACTED_TOKEN)


def _utf16_units(text: str) -> int:
    """Return the number of UTF-16 code units in ``text``."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _split_message(text: str) -> list[str]:
    """Split ``text`` into chunks of at most 4096 UTF-16 code units."""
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
    """Send one nonce message and require a real Bot API success."""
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
    """A formatter paired with the Telegram parse mode its text needs."""

    formatter: EventFormatter
    parse_mode: str | None = None


type HandlerEntry = EventFormatter | MessageFormatter
"""Registry value: a plain formatter or one marked with a parse mode."""


def _retry_after_seconds(response: httpx.Response) -> float:
    """Extract the backoff delay from a Telegram 429 response."""
    try:
        parameters = response.json().get("parameters") or {}
        value = parameters.get("retry_after")
        if value is None:
            return RETRY_AFTER_FALLBACK_SECONDS
        return max(0.0, min(float(value), RETRY_AFTER_MAX_SECONDS))
    except (AttributeError, TypeError, ValueError):
        return RETRY_AFTER_FALLBACK_SECONDS


class TelegramService(Subscriber):
    """Sends handler-formatted text of subscribed events to a Telegram chat."""

    def __init__(self, bus: EventBus, handlers: Mapping[type[object], HandlerEntry]) -> None:
        """Register handlers, subscribe to exactly their event types and open the HTTP client."""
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
        """Pump the filtered bus queue: render each event and post it, until cancelled."""
        while True:
            await self._handle(await self._queue.get())

    async def _handle(self, event: object) -> None:
        """Render and send one queued event."""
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
        """Send every event already queued, bounded to what is present now."""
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
        """Post every chunk of ``text`` sequentially, continuing after a failed chunk."""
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
        """Post one chunk, honoring a 429 ``retry_after`` up to a bounded attempt count."""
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
        """Log the outcome of the final send attempt for one chunk."""
        if response.is_success:
            logger.info("telegram sent: {}", _redact(text))
        else:
            self._warn_drop(f"{label}HTTP {response.status_code}: {response.text[:200]}", text)

    def _warn_drop(self, reason: str, text: str | None = None) -> None:
        """Log a dropped message at warning, rate-limited to one line per window."""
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
