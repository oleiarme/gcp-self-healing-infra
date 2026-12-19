"""Unit tests for terraform/functions/telegram_alert/main.py."""

import base64
import importlib.util
import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


def _load_module(monkeypatch, token="123456:ABC-test-token", chat_id="-100123", thread_id="651"):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat_id)
    monkeypatch.setenv("TELEGRAM_THREAD_ID", thread_id)
    spec = importlib.util.spec_from_file_location("telegram_alert_main", _MAIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pubsub_event(payload: dict) -> dict:
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"data": encoded}


@pytest.mark.parametrize("raw_state", ["open", "OPEN", "Open", " open "])
def test_format_alert_state_open_case_insensitive(monkeypatch, raw_state):
    mod = _load_module(monkeypatch)
    text = mod._format_alert({"state": raw_state, "policy_name": "High CPU"})
    assert "Status: 🔥 OPEN" in text


@pytest.mark.parametrize("raw_state", ["closed", "CLOSED", "unknown", "", None])
def test_format_alert_state_closed_and_missing(monkeypatch, raw_state):
    mod = _load_module(monkeypatch)
    text = mod._format_alert({"state": raw_state, "policy_name": "High CPU"})
    assert "Status: ✅ CLOSED" in text


def test_format_alert_truncates_long_summary_preserving_html_link(monkeypatch):
    mod = _load_module(monkeypatch)
    long_summary = ("<script>alert & error</script> " * 300).strip()
    url = "https://console.cloud.google.com/monitoring/alerting/incidents/123"
    text = mod._format_alert(
        {
            "state": "open",
            "severity": "CRITICAL",
            "policy_name": "n8n down",
            "condition_name": "uptime < 1",
            "resource_name": "n8n-mig",
            "summary": long_summary,
            "url": url,
        }
    )

    assert len(text) <= 4096
    assert f'<a href="{url}">Open in Cloud Console</a>' in text
    assert "&lt;script&gt;" in text
    assert not text.endswith("&")


def test_handle_pubsub_handles_null_incident_and_sends_thread_id(monkeypatch):
    mod = _load_module(monkeypatch, thread_id=" 651 ")
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=10):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode())
        captured["timeout"] = timeout
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        mod.handle_pubsub(_pubsub_event({"incident": None}), None)

    assert captured["body"]["chat_id"] == "-100123"
    assert captured["body"]["message_thread_id"] == 651
    assert captured["body"]["parse_mode"] == "HTML"
    assert len(captured["body"]["text"]) <= 4096


def test_send_telegram_caps_oversized_direct_text(monkeypatch):
    mod = _load_module(monkeypatch, thread_id="")
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=10):
        captured["body"] = json.loads(req.data.decode())
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        mod._send_telegram("x" * 5000)

    assert len(captured["body"]["text"]) == 4096
    assert captured["body"]["text"].endswith("…")
    assert "message_thread_id" not in captured["body"]


def test_send_telegram_redacts_token_on_http_and_url_errors(monkeypatch):
    token = "999888:SECRET-BOT-TOKEN"
    mod = _load_module(monkeypatch, token=token)

    http_err = urllib.error.HTTPError(
        url=f"https://api.telegram.org/bot{token}/sendMessage",
        code=400,
        msg="Bad Request",
        hdrs=None,
        fp=io.BytesIO(f"bad request at bot{token}".encode()),
    )
    with patch("urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(RuntimeError) as exc_info:
            mod._send_telegram("hello")
    assert "400" in str(exc_info.value)
    assert token not in str(exc_info.value)

    url_err = urllib.error.URLError(f"failed reaching https://api.telegram.org/bot{token}/sendMessage")
    with patch("urllib.request.urlopen", side_effect=url_err):
        with pytest.raises(RuntimeError) as exc_info:
            mod._send_telegram("hello")
    assert token not in str(exc_info.value)


def test_import_does_not_crash_without_env_vars(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_THREAD_ID", raising=False)
    spec = importlib.util.spec_from_file_location("telegram_alert_noenv", _MAIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with pytest.raises(RuntimeError, match="must be set"):
        mod._send_telegram("hello")


def test_send_telegram_retries_transient_5xx_and_falls_back_on_400(monkeypatch):
    mod = _load_module(monkeypatch)
    attempts = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    # 503 then 200 succeeds on retry.
    def flaky_503(req, timeout=10):
        attempts.append(json.loads(req.data.decode()))
        if len(attempts) == 1:
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=503,
                msg="Service Unavailable",
                hdrs=None,
                fp=io.BytesIO(b"unavailable"),
            )
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=flaky_503), patch.object(mod.time, "sleep"):
        mod._send_telegram("<b>alert</b>")
    assert len(attempts) == 2

    # HTTP 400 on HTML falls back once to plain text without HTML tags.
    attempts.clear()

    def html_400_then_plain_200(req, timeout=10):
        body = json.loads(req.data.decode())
        attempts.append(body)
        if body.get("parse_mode") == "HTML":
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=400,
                msg="Bad Request",
                hdrs=None,
                fp=io.BytesIO(b"can't parse entities"),
            )
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=html_400_then_plain_200), patch.object(mod.time, "sleep"):
        mod._send_telegram("<b>alert &amp; down</b>")
    assert len(attempts) == 2
    assert "parse_mode" not in attempts[1]
    assert attempts[1]["text"] == "alert & down"


def test_send_telegram_ignores_non_numeric_thread_id(monkeypatch):
    mod = _load_module(monkeypatch, thread_id="not-a-number")
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=10):
        captured["body"] = json.loads(req.data.decode())
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        mod._send_telegram("hello")

    assert "message_thread_id" not in captured["body"]


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"data": "!!!not-base64!!!"},
        {"data": base64.b64encode(b"{bad json").decode()},
        {"data": base64.b64encode(b'["list"]').decode()},
        {"data": base64.b64encode(b'{"incident": "oops"}').decode()},
    ],
)
def test_handle_pubsub_drops_malformed_payload_without_raising(monkeypatch, event):
    mod = _load_module(monkeypatch)
    with patch.object(mod, "_send_telegram") as mock_send:
        mod.handle_pubsub(event, None)
    mock_send.assert_not_called()
