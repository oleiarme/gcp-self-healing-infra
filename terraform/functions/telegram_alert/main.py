"""Cloud Function: forward GCP Monitoring alerts to a Telegram topic."""

import base64
import binascii
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from html import escape, unescape

logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
THREAD_ID = os.environ.get("TELEGRAM_THREAD_ID", "")

_TELEGRAM_MAX_CHARS = 4096

SEVERITY_EMOJI = {
    "CRITICAL": "🔴",
    "ERROR": "🔴",
    "WARNING": "🟡",
    "INFO": "🔵",
}


def _redact_token(message: str, token: str) -> str:
    """Ensure the Telegram bot token never leaks into logs or exceptions."""
    return message.replace(token, "<redacted>") if token else message


def _strip_html(text: str) -> str:
    """Convert formatted HTML alert to plain text for HTTP 400 fallback."""
    plain = re.sub(r"<[^>]+>", "", text)
    return unescape(plain)


def _post_telegram(
    bot_token: str,
    chat_id: str,
    thread_id: str,
    text: str,
    parse_mode: str | None = "HTML",
) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if thread_id and thread_id.isdigit():
        payload["message_thread_id"] = int(thread_id)

    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
                return
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            safe_body = _redact_token(body, bot_token)
            retryable = exc.code == 429 or exc.code >= 500
            if retryable and attempt < max_attempts:
                time.sleep(2 ** (attempt - 1))
                continue
            err = RuntimeError(f"Telegram API {exc.code}: {safe_body}")
            err.http_status = exc.code  # type: ignore[attr-defined]
            raise err from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_err = _redact_token(str(exc), bot_token)
            if attempt < max_attempts:
                time.sleep(2 ** (attempt - 1))
                continue
            raise RuntimeError(f"Telegram network error: {safe_err}") from None


def _send_telegram(text: str) -> None:
    bot_token = BOT_TOKEN or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = CHAT_ID or os.environ.get("TELEGRAM_CHAT_ID", "")
    thread_id = (THREAD_ID or os.environ.get("TELEGRAM_THREAD_ID", "")).strip()

    if not bot_token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")

    if len(text) > _TELEGRAM_MAX_CHARS:
        plain = _strip_html(text)
        if len(plain) > _TELEGRAM_MAX_CHARS:
            plain = plain[: _TELEGRAM_MAX_CHARS - 1] + "…"
        _post_telegram(bot_token, chat_id, thread_id, plain, parse_mode=None)
        return

    try:
        _post_telegram(bot_token, chat_id, thread_id, text, parse_mode="HTML")
    except RuntimeError as exc:
        if getattr(exc, "http_status", None) == 400:
            plain = _strip_html(text)
            if len(plain) > _TELEGRAM_MAX_CHARS:
                plain = plain[: _TELEGRAM_MAX_CHARS - 1] + "…"
            _post_telegram(bot_token, chat_id, thread_id, plain, parse_mode=None)
            return
        raise


def _format_alert(incident: dict) -> str:
    severity = escape(str(incident.get("severity") or "UNKNOWN"))
    emoji = SEVERITY_EMOJI.get(str(incident.get("severity") or "").upper(), "⚪")
    state = str(incident.get("state") or "unknown").strip().lower()
    policy = escape(str(incident.get("policy_name") or "—"))
    raw_summary = str(incident.get("summary") or "")
    url = str(incident.get("url") or "")
    resource = escape(str(incident.get("resource_name") or ""))
    condition = escape(str(incident.get("condition_name") or ""))

    state_text = "🔥 OPEN" if state == "open" else "✅ CLOSED"

    header_lines = [
        f"{emoji} <b>{policy}</b>",
        f"Status: {state_text}",
        f"Severity: {severity}",
    ]
    if condition:
        header_lines.append(f"Condition: {condition}")
    if resource:
        header_lines.append(f"Resource: <code>{resource}</code>")

    footer = (
        f'\n\n<a href="{escape(url, quote=True)}">Open in Cloud Console</a>'
        if url
        else ""
    )
    header = "\n".join(header_lines)

    if not raw_summary:
        text = header + footer
        return text if len(text) <= _TELEGRAM_MAX_CHARS else text[: _TELEGRAM_MAX_CHARS - 1] + "…"

    # Budget remaining characters for summary so HTML tags stay intact.
    overhead = len(header) + len("\n\n") + len(footer)
    budget = max(0, _TELEGRAM_MAX_CHARS - overhead)
    escaped_summary = escape(raw_summary)
    if len(escaped_summary) > budget:
        # Trim raw text iteratively so escaped length fits without splitting &entities;.
        lo, hi = 0, len(raw_summary)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = escape(raw_summary[:mid]) + ("…" if mid < len(raw_summary) else "")
            if len(candidate) <= budget:
                lo = mid
            else:
                hi = mid - 1
        escaped_summary = escape(raw_summary[:lo]) + ("…" if lo < len(raw_summary) and budget >= 1 else "")

    text = f"{header}\n\n{escaped_summary}{footer}" if escaped_summary else header + footer
    return text if len(text) <= _TELEGRAM_MAX_CHARS else text[: _TELEGRAM_MAX_CHARS - 1] + "…"


def handle_pubsub(event, context):
    """Entry point for Cloud Functions Gen1 Pub/Sub trigger."""
    try:
        raw = base64.b64decode(event["data"]).decode()
        payload = json.loads(raw)
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        logger.warning("Dropping malformed Pub/Sub alert payload: %s", exc)
        return
    if not isinstance(payload, dict):
        logger.warning("Dropping non-object Pub/Sub alert payload")
        return
    incident = payload.get("incident") or {}
    if not isinstance(incident, dict):
        logger.warning("Dropping Pub/Sub alert payload with non-object incident")
        return
    text = _format_alert(incident)
    _send_telegram(text)
