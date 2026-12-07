"""Отправка диагноза в Telegram.

Функции:
  - notify_telegram(incident, diagnosis, correlation_id) — полное сообщение (🚨/🔍/🛠)
  - notify_telegram_brief(incident, reason, vm_age) — короткое при подавлении
  - notify_telegram_correlation_update(correlation_id, incident) — обновление severity

Retry до 3 раз с экспоненциальным backoff для HTTP >= 400.
Блокировка отправки при отсутствии incident.id.
Структурированный лог event=notify_fail при исчерпании retry.

Requirements: 3.1–3.7, 4.3
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import httpx

try:
    from .models import Diagnosis, Incident
    from .settings import settings
except ImportError:
    from models import Diagnosis, Incident  # type: ignore[no-redef]
    from settings import settings  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

# MarkdownV2 special characters that must be escaped (including backslash itself)
_MARKDOWN_V2_SPECIAL = r"\_*[]()~`>#+-=|{}.!"

# Bot API sendMessage limit on text length.
_TELEGRAM_MAX_CHARS = 4096

# Thread-local last HTTP status from _send_telegram_message so notify_telegram
# only falls back to plain text on HTTP 400 (parse error), not 5xx/timeouts.
_LAST_STATUS = threading.local()


def _escape_markdown_v2(text: str) -> str:
    """Escape special characters for Telegram MarkdownV2 format.

    All characters in _MARKDOWN_V2_SPECIAL are prefixed with backslash.
    """
    if not text:
        return text
    result = []
    for ch in text:
        if ch in _MARKDOWN_V2_SPECIAL:
            result.append("\\")
        result.append(ch)
    return "".join(result)


def _escape_code(text: str) -> str:
    r"""Escape for MarkdownV2 code entities: only ` and \ need it there."""
    return text.replace("\\", "\\\\").replace("`", "\\`")


def _send_telegram_message(
    text: str,
    *,
    incident_id: str = "",
    parse_mode: Optional[str] = "MarkdownV2",
) -> Optional[dict]:
    """Send a message to Telegram with retry logic.

    Retry up to 3 times with exponential backoff (1s, 2s, 4s) ONLY for
    HTTP status >= 400. Network timeouts and JSON parse errors do NOT
    trigger retry.

    Args:
        text: Message text to send.
        incident_id: Incident ID for structured logging on failure.

    Returns:
        Parsed JSON response dict on success, None on failure.
    """
    url = f"https://api.telegram.org/bot{settings.tg_bot_token}/sendMessage"
    payload = {
        "chat_id": settings.tg_chat_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    thread_id = str(settings.tg_thread_id or "").strip()
    if (thread_id[1:] if thread_id.startswith("-") else thread_id).isdigit():
        payload["message_thread_id"] = int(thread_id)

    max_retries = 3
    last_error: Optional[str] = None
    _LAST_STATUS.code = None

    with httpx.Client() as client:
        for attempt in range(1, max_retries + 1):
            try:
                response = client.post(url, json=payload, timeout=30.0)
                response.raise_for_status()
                _LAST_STATUS.code = response.status_code
                return response.json()
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                _LAST_STATUS.code = status_code
                last_error = f"HTTP {status_code}: {exc}"
                # Permanent client errors (400 bad MarkdownV2, 401/403 auth,
                # 404 bad chat) will not succeed on retry; only retry 429 & 5xx.
                if 400 <= status_code < 500 and status_code != 429:
                    break
                if attempt < max_retries:
                    backoff = 2 ** (attempt - 1)  # 1, 2, 4
                    time.sleep(backoff)
                # Continue to next attempt or fall through
            except httpx.TimeoutException as exc:
                # Network timeouts do NOT trigger retry
                _LAST_STATUS.code = 0
                last_error = f"Timeout: {exc}"
                break
            except Exception as exc:
                # JSON parse errors and other exceptions do NOT trigger retry
                _LAST_STATUS.code = 0
                last_error = f"Error: {exc}"
                break

    # All retries exhausted or non-retryable error.
    # httpx error text embeds the request URL, which carries the bot token.
    if last_error and settings.tg_bot_token:
        last_error = last_error.replace(settings.tg_bot_token, "<redacted>")
    logger.error(
        "event=notify_fail incident_id=%s last_error=%s",
        incident_id or "unknown",
        last_error,
    )
    return None


def _check_incident_id(incident: Incident, func_name: str) -> bool:
    """Check that incident.id is present. Log and return False if missing."""
    if not incident.id:
        logger.warning(
            "event=notify_blocked reason=missing_incident_id func=%s",
            func_name,
        )
        return False
    return True


def notify_telegram(
    incident: Incident,
    diagnosis: Diagnosis,
    correlation_id: str,
) -> Optional[dict]:
    """Send full diagnosis message to Telegram with three sections.

    Sections:
      🚨 kind / severity / resource (what happened)
      🔍 hypothesis with evidence (root-cause)
      🛠 suggested_fix + optional suggested_command in monospace

    Args:
        incident: The incident being diagnosed.
        diagnosis: The diagnosis result (LLM or rule-based).
        correlation_id: Correlation window ID.

    Returns:
        Telegram API response dict on success, None on failure/block.
    """
    if not _check_incident_id(incident, "notify_telegram"):
        return None

    # Build resource string
    resource_str = incident.resource.get("vm", incident.resource.get("public_host", "unknown"))

    # Section 1: What happened
    # incident.id goes inside backticks (inline code) — escape ` and \ only.
    section_alert = (
        f"🚨 *Incident*\n"
        f"ID: `{_escape_code(incident.id)}`\n"
        f"Kind: {_escape_markdown_v2(incident.kind)}\n"
        f"Severity: {_escape_markdown_v2(incident.severity)}\n"
        f"Resource: {_escape_markdown_v2(resource_str)}"
    )

    # Section 2: Root-cause hypothesis
    section_diagnosis = (
        f"🔍 *Root Cause*\n"
        f"{_escape_markdown_v2(diagnosis.hypothesis)}\n"
        f"Confidence: {_escape_markdown_v2(diagnosis.confidence)}"
    )

    # Section 3: What to do
    fix_text = _escape_markdown_v2(diagnosis.suggested_fix)
    section_fix = f"🛠 *Action*\n{fix_text}"
    if diagnosis.suggested_command:
        section_fix += f"\n```\n{_escape_code(diagnosis.suggested_command)}\n```"

    # Combine
    text = f"{section_alert}\n\n{section_diagnosis}\n\n{section_fix}"

    if len(text) <= _TELEGRAM_MAX_CHARS:
        _LAST_STATUS.code = None
        result = _send_telegram_message(text, incident_id=incident.id)
        if result is not None:
            return result
        # Only fall back to plain text on HTTP 400 (MarkdownV2 parse error) or
        # when status is unknown (mocked _send_telegram_message). On 5xx/429/
        # timeout, retrying plain text only doubles latency against a down API.
        last_code = getattr(_LAST_STATUS, "code", None)
        if last_code is not None and last_code != 400:
            return None

    # MarkdownV2 rejected (HTTP 400 "can't parse entities"), oversized, or
    # failed: retry once as truncated plain text.
    plain = (
        f"🚨 Incident\nID: {incident.id}\nKind: {incident.kind}\n"
        f"Severity: {incident.severity}\nResource: {resource_str}\n\n"
        f"🔍 Root Cause\n{diagnosis.hypothesis}\nConfidence: {diagnosis.confidence}\n\n"
        f"🛠 Action\n{diagnosis.suggested_fix}"
    )
    if diagnosis.suggested_command:
        plain += f"\n{diagnosis.suggested_command}"
    # Telegram rejects text over 4096 chars with HTTP 400 on every retry.
    if len(plain) > _TELEGRAM_MAX_CHARS:
        plain = plain[: _TELEGRAM_MAX_CHARS - 1] + "…"
    return _send_telegram_message(plain, incident_id=incident.id, parse_mode=None)


def notify_telegram_brief(
    incident: Incident,
    reason: str,
    vm_age: Optional[int] = None,
) -> Optional[dict]:
    """Send brief suppression notification to Telegram.

    Used when incident is suppressed (live migration or bootstrap grace).

    Args:
        incident: The suppressed incident.
        reason: Suppression reason ("live_migration" or "bootstrap_grace").
        vm_age: VM age in seconds (optional, for bootstrap grace).

    Returns:
        Telegram API response dict on success, None on failure/block.
    """
    if not _check_incident_id(incident, "notify_telegram_brief"):
        return None

    if reason == "live_migration":
        text = (
            f"🔄 *Подавлено: live migration*\n"
            f"ID: `{_escape_code(incident.id)}`\n"
            f"Kind: {_escape_markdown_v2(incident.kind)}"
        )
    elif reason == "bootstrap_grace":
        age_str = (
            f", vm\\_age\\={_escape_markdown_v2(str(max(0, vm_age)))}s"
            if vm_age is not None
            else ""
        )
        text = (
            f"🛠 *Подавлено: bootstrap grace*\n"
            f"ID: `{_escape_code(incident.id)}`\n"
            f"Kind: {_escape_markdown_v2(incident.kind)}{age_str}"
        )
    else:
        text = (
            f"🔄 *Подавлено: {_escape_markdown_v2(reason)}*\n"
            f"ID: `{_escape_code(incident.id)}`\n"
            f"Kind: {_escape_markdown_v2(incident.kind)}"
        )

    return _send_telegram_message(text, incident_id=incident.id)


def notify_telegram_correlation_update(
    correlation_id: str,
    incident: Incident,
) -> Optional[dict]:
    """Send correlation severity escalation update to Telegram.

    Used when a new signal raises severity in an existing correlation window.

    Args:
        correlation_id: The correlation window ID.
        incident: The incident that triggered the escalation.

    Returns:
        Telegram API response dict on success, None on failure/block.
    """
    if not _check_incident_id(incident, "notify_telegram_correlation_update"):
        return None

    text = (
        f"⚠️ *Severity escalation*\n"
        f"Correlation: `{_escape_code(correlation_id)}`\n"
        f"Incident: `{_escape_code(incident.id)}`\n"
        f"Kind: {_escape_markdown_v2(incident.kind)}\n"
        f"New severity: {_escape_markdown_v2(incident.severity)}"
    )

    return _send_telegram_message(text, incident_id=incident.id)
