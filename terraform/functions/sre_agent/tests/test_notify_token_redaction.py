"""The Telegram bot token must never reach Cloud Logging.

Why: the token is part of the Bot API URL (/bot<token>/sendMessage).
On a 4xx/5xx httpx puts that full URL into str(HTTPStatusError), and
_send_telegram_message logged it as last_error in event=notify_fail.
Anyone with log read access could then send as the bot.
"""

import logging
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

TOKEN = "123456789:AAH-test-secret-token-value"


@pytest.mark.parametrize("status", [400, 403, 429, 502])
@patch("sre_agent.notify.time.sleep")
def test_notify_fail_log_does_not_contain_token(_sleep, status, caplog):
    from sre_agent.notify import _send_telegram_message

    settings = MagicMock()
    settings.tg_bot_token = TOKEN
    settings.tg_chat_id = "C"

    with patch("sre_agent.notify.settings", settings), respx.mock() as router:
        router.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").mock(
            return_value=httpx.Response(
                status, json={"ok": False, "description": "Bad Request: can't parse entities"}
            )
        )
        with caplog.at_level(logging.ERROR, logger="sre_agent.notify"):
            assert _send_telegram_message("x", incident_id="inc-1") is None

    log_text = caplog.text
    assert "notify_fail" in log_text
    assert TOKEN not in log_text
    assert TOKEN.split(":")[1] not in log_text
    # Still useful for diagnosis: status code survives.
    assert str(status) in log_text
