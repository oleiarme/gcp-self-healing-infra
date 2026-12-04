"""Structured logging to stdout for Cloud Run / Cloud Functions Gen2.

Without any setup Python keeps only WARNING and above, so every
logger.info(...) of the agent was dropped, and `extra={...}` fields never
reached Cloud Logging. Cloud Logging parses one JSON object per stdout line
into jsonPayload and takes the level from the "severity" key:
https://cloud.google.com/run/docs/logging#writing_structured_logs
"""

from __future__ import annotations

import json
import logging
import sys

_HANDLER_NAME = "sre_agent_json_stdout"

# Attributes every LogRecord has; anything else came from `extra=`.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """One JSON line per record: severity, message, logger, extra fields."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in entry:
                entry[key] = value
        if record.exc_info:
            # Traceback inside "message" lets Error Reporting group it.
            entry["message"] += "\n" + self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class _StdoutHandler(logging.StreamHandler):
    """Writes to the current sys.stdout (not the one at import time)."""

    def __init__(self) -> None:
        super().__init__()
        self.set_name(_HANDLER_NAME)
        self.setFormatter(JsonFormatter())

    @property
    def stream(self):  # type: ignore[override]
        return sys.stdout

    @stream.setter
    def stream(self, _value) -> None:
        pass


def setup_logging(level: int = logging.INFO) -> None:
    """Attach the JSON handler to the root logger once (safe to call twice)."""
    root = logging.getLogger()
    # By name, not isinstance: this module can be imported twice under
    # different names ("logsetup" and "sre_agent.logsetup").
    if not any(h.get_name() == _HANDLER_NAME for h in root.handlers):
        root.addHandler(_StdoutHandler())
    root.setLevel(level)
    # httpx/httpcore log every request URL at INFO/DEBUG. The Telegram Bot
    # API URL carries the bot token, so keep them at WARNING.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
