"""Telegram credentials: load ``.env`` then read the token and chat id.

The service cannot run unconfigured, so missing or empty values are a hard
error raised at construction time — before any bus wiring — rather than a
mystery HTTP 401 on the first send.
"""

import os

from dotenv import load_dotenv

API_TOKEN_ENV: str = "TELEGRAM_API_TOKEN"
"""Env var holding the bot token issued by BotFather."""

CHAT_ID_ENV: str = "TELEGRAM_CHAT_ID"
"""Env var holding the target chat id for ``sendMessage``."""

API_TOKEN: str
"""Bot token read once at import; see :func:`_read_env`."""

CHAT_ID: str
"""Target chat id read once at import; see :func:`_read_env`."""


def _read_env() -> tuple[str, str]:
    """Load ``.env`` and read both credential env vars, failing hard when absent.

    Returns:
        The ``(api_token, chat_id)`` pair.

    Raises:
        RuntimeError: If either env var is missing or empty after ``.env`` load.
    """
    load_dotenv()
    token = os.environ.get(API_TOKEN_ENV, "")
    chat_id = os.environ.get(CHAT_ID_ENV, "")
    missing = [
        name for name, value in ((API_TOKEN_ENV, token), (CHAT_ID_ENV, chat_id)) if not value
    ]
    if missing:
        raise RuntimeError(
            f"Telegram service is unconfigured: set {', '.join(missing)} in .env "
            f"or the environment ({API_TOKEN_ENV}=<bot token>, {CHAT_ID_ENV}=<chat id>)"
        )
    return token, chat_id


API_TOKEN, CHAT_ID = _read_env()
