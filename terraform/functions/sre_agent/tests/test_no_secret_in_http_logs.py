"""No secret may reach Cloud Logging through the HTTP client's own logs.

Why: httpx logs every request at INFO ("HTTP Request: POST <url> ...").
setup_logging() sets the root logger to INFO and ships everything to
Cloud Logging, and the Telegram Bot API URL contains the bot token
(/bot<token>/sendMessage). Every successful send wrote the token to the
logs: 14 entries in 30 days (gcloud logging read, 2026-12-04). #153
only redacted the failure path.
"""

import logging
from unittest.mock import MagicMock, patch

import httpx
import respx

TOKEN = "123456789:AAH-test-secret-token-value"


def test_successful_send_does_not_log_bot_token(caplog):
    from sre_agent.logsetup import setup_logging
    from sre_agent.notify import _send_telegram_message

    setup_logging()
    settings = MagicMock()
    settings.tg_bot_token = TOKEN
    settings.tg_chat_id = "C"

    caplog.set_level(logging.INFO)
    with patch("sre_agent.notify.settings", settings), respx.mock() as router:
        router.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        assert _send_telegram_message("x", incident_id="inc-1") == {"ok": True}

    assert TOKEN not in caplog.text
    assert TOKEN.split(":")[1] not in caplog.text
