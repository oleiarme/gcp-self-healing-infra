"""Редакция секретов и PII перед отправкой в LLM.

Функции:
  - redact(text: str) -> str — удаление паттернов из SECRET_PATTERNS
  - redact_signals(signals: list[Signal]) -> list[Signal] — batch-редакция

Паттерны: email, Bearer token, JWT, postgres URL, password=..., IPv4 (опционально).

Requirements: 5.1, 5.2, 5.4, 5.5
"""

from __future__ import annotations

import re
from typing import Any

try:
    from .models import Signal
    from .settings import settings
except ImportError:
    from models import Signal  # type: ignore[no-redef]
    from settings import settings  # type: ignore[no-redef]


# ─── Secret pattern definitions ───────────────────────────────────────────────
# Each entry: (compiled_regex, replacement_string)
# Order matters: more specific patterns (JWT, Bearer) before generic (email).

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # PEM private key block (single-line or multiline)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Bearer token: "Bearer <token>" → "Bearer [REDACTED_TOKEN]"
    (
        re.compile(r"(Bearer\s+)\S+", re.IGNORECASE),
        r"\1[REDACTED_TOKEN]",
    ),
    # HTTP Basic Authorization header: "Authorization: Basic <base64>"
    (
        re.compile(r"(Authorization\s*:\s*Basic\s+)\S+", re.IGNORECASE),
        r"\1[REDACTED_TOKEN]",
    ),
    # JWT: three base64url segments separated by dots, starting with eyJ
    (
        re.compile(
            r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
        ),
        "[REDACTED_JWT]",
    ),
    # Known provider API keys / bot tokens
    (
        re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
        "[REDACTED_TG_TOKEN]",
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_API_KEY]",
    ),
    # Postgres/PostgreSQL URL: postgres(ql)://user:pass@host/db
    # Match greedily within the authority (no whitespace or '/') up to the last
    # '@' so passwords containing '@' are fully redacted and unrelated emails
    # later on the same line are not swallowed.
    (
        re.compile(
            r"(postgres(?:ql)?://)([^\s/]+)(@)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED_CREDS]\3",
    ),
    # Other URLs with embedded credentials (http/https/mysql/redis/mongodb/amqp)
    (
        re.compile(
            r"((?:https?|mysql|redis|mongodb(?:\+srv)?|amqp)://)([^\s/]+)(@)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED_CREDS]\3",
    ),
    # JSON "password" / common secret keys: "api_key": "..."
    (
        re.compile(
            r'("password"\s*:\s*)"[^"]*"',
            re.IGNORECASE,
        ),
        r'\1"[REDACTED]"',
    ),
    (
        re.compile(
            r'("(?:api[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|tunnel[_-]?token|webhook[_-]?secret|n8n_encryption_key|secret)"\s*:\s*)"[^"]*"',
            re.IGNORECASE,
        ),
        r'\1"[REDACTED]"',
    ),
    # password=... (double-quoted, single-quoted, or unquoted)
    (
        re.compile(
            r'(password\s*=\s*)"[^"]*"',
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(password\s*=\s*)'[^']*'",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(password\s*=\s*)\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Other common key=value secrets (double-quoted, single-quoted, or unquoted)
    (
        re.compile(
            r'((?<![A-Za-z_])(?:api[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|tunnel[_-]?token|webhook[_-]?secret|n8n_encryption_key|token|secret)\s*=\s*)"[^"]*"',
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?<![A-Za-z_])(?:api[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|tunnel[_-]?token|webhook[_-]?secret|n8n_encryption_key|token|secret)\s*=\s*)'[^']*'",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?<![A-Za-z_])(?:api[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|tunnel[_-]?token|webhook[_-]?secret|n8n_encryption_key|token|secret)\s*=\s*)(?!\[REDACTED)\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Email: user@domain.tld
    (
        re.compile(
            r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
        ),
        "[REDACTED_EMAIL]",
    ),
]

# IPv4 pattern — applied only when settings.redact_ipv4 is True
_IPV4_PATTERN = (
    re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)"),
    "[REDACTED_IP]",
)


def redact(text: str) -> str:
    """Remove all secret patterns from text.

    Applies SECRET_PATTERNS sequentially. When settings.redact_ipv4 is True,
    also redacts IPv4 addresses.

    Properties:
      - Idempotent: redact(redact(s)) == redact(s) (P2)
      - Length bounded: len(redact(s)) <= len(s) + 1024 (P8)

    Args:
        text: Input string potentially containing secrets.

    Returns:
        String with all matched secrets replaced by placeholders.
    """
    if not text:
        return text

    result = text
    for pattern, replacement in SECRET_PATTERNS:
        result = pattern.sub(replacement, result)

    # Optional IPv4 redaction
    if settings.redact_ipv4:
        pattern, replacement = _IPV4_PATTERN
        result = pattern.sub(replacement, result)

    return result


def _redact_value(value: Any) -> Any:
    """Recursively apply redact to string values in nested structures."""
    if isinstance(value, str):
        return redact(value)
    elif isinstance(value, list):
        return [_redact_value(item) for item in value]
    elif isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


def redact_signals(signals: list[Signal]) -> list[Signal]:
    """Apply redact to all text data in a list of Signals.

    Preserves Signal structure (kind, source) while redacting
    string content within data fields.

    Args:
        signals: List of Signal objects to redact.

    Returns:
        New list of Signal objects with redacted data.
    """
    result = []
    for signal in signals:
        redacted_data = _redact_value(signal.data)
        result.append(
            Signal(
                kind=signal.kind,
                source=signal.source,
                data=redacted_data,
            )
        )
    return result
