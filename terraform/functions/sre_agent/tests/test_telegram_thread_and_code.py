"""Telegram delivery details the agent got wrong.

Why:
- The chat is a forum group: telegram_alert posts into the thread
  var.telegram_thread_id, but the agent ignored it, so diagnoses landed
  in the General topic, away from every other alert.
- MarkdownV2 requires ` and \\ to be escaped inside code entities.
  suggested_command went into a ``` block raw; an LLM command such as
  docker inspect --format '{{json .State}}' with a backtick or backslash
  made Telegram answer HTTP 400 "can't parse entities". The plain-text
  fallback then caught it, but only after 3 failed attempts.
"""

import json
import os
import re
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

from sre_agent.models import Diagnosis, Incident

TG_URL = "https://api.telegram.org/botT/sendMessage"


def _settings(thread_id=""):
    s = MagicMock()
    s.tg_bot_token = "T"
    s.tg_chat_id = "-100123"
    s.tg_thread_id = thread_id
    return s


def _incident():
    return Incident(
        id="0.oftgyursvwww",
        kind="pg_fatal",
        severity="critical",
        started_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
        resource={"vm": "n8n-1szm"},
        raw_payload={},
        source="cloud-monitoring",
    )


def _diagnosis(command):
    return Diagnosis(
        hypothesis="h",
        evidence_refs=[],
        confidence="low",
        suggested_fix="f",
        suggested_command=command,
        model="rule-based-v1",
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        created_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
    )


def _send(settings, command=None):
    from sre_agent.notify import notify_telegram

    with patch("sre_agent.notify.settings", settings), respx.mock() as router:
        route = router.post(TG_URL).mock(return_value=httpx.Response(200, json={"ok": True}))
        notify_telegram(_incident(), _diagnosis(command), "win-1")
    return json.loads(route.calls[0].request.content)


def test_message_goes_to_configured_thread():
    body = _send(_settings(thread_id="42"))
    assert body["message_thread_id"] == 42


def test_no_thread_field_when_unset():
    assert "message_thread_id" not in _send(_settings())


def test_code_block_escapes_backtick_and_backslash():
    command = r"docker inspect --format '{{json .State}}' n8n-n8n-1 | grep `x` \ok"
    text = _send(_settings(), command)["text"]

    block = re.search(r"```\n(.*)\n```", text, re.S).group(1)
    # Every ` and \ inside the entity is escaped...
    assert not re.search(r"(?<!\\)(?:\\\\)*`", block)
    # ...and unescaping gives back exactly the command.
    assert re.sub(r"\\([`\\])", r"\1", block) == command


def test_agent_function_receives_thread_id():
    tf = os.path.join(os.path.dirname(__file__), "..", "..", "..", "sre_agent.tf")
    with open(tf, encoding="utf-8") as f:
        assert re.search(r"TG_THREAD_ID\s*=\s*var\.telegram_thread_id", f.read())
