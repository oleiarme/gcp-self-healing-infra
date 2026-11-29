"""Structured logging reaches stdout as JSON Cloud Logging can parse.

Before logsetup the agent had no logging config: Python dropped every
logger.info(...) (default level WARNING) and the `extra={...}` fields
(event, incident_id, kind) never reached Cloud Logging, so a 200 response
left no trace of what the agent decided.
"""

import json
import logging

import sre_agent.main  # noqa: F401  (import runs setup_logging)
from sre_agent.logsetup import setup_logging


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def test_info_with_extra_is_written_as_json(capsys):
    logging.getLogger("sre_agent.main").info(
        "Incident received",
        extra={"event": "invocation", "incident_id": "inc-1", "kind": "cpu"},
    )

    entries = _json_lines(capsys.readouterr().out)
    assert entries, "INFO record was dropped"
    entry = entries[-1]
    assert entry["severity"] == "INFO"
    assert entry["message"] == "Incident received"
    assert entry["event"] == "invocation"
    assert entry["incident_id"] == "inc-1"
    assert entry["kind"] == "cpu"


def test_exception_traceback_is_in_message(capsys):
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("sre_agent.main").exception("Processing failed")

    entry = _json_lines(capsys.readouterr().out)[-1]
    assert entry["severity"] == "ERROR"
    assert "ValueError: boom" in entry["message"]


def test_setup_twice_does_not_duplicate_lines(capsys):
    setup_logging()
    setup_logging()
    logging.getLogger("sre_agent.main").warning("once")

    lines = [e for e in _json_lines(capsys.readouterr().out) if e["message"] == "once"]
    assert len(lines) == 1
