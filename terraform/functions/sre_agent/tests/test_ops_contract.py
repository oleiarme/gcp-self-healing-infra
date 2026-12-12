"""Contracts between the agent code and the infra around it.

Why: values that must agree live in different files and drifted apart.
- Warm-up: the MIG ignores a booting VM for initial_delay_sec; the agent
  suppressed boot-time alerts for a shorter BOOTSTRAP_GRACE_SECONDS, so
  alerts from a VM that was still booting got diagnosed as real faults.
- Log metrics in sre_agent.tf count jsonPayload.event values and extract
  jsonPayload fields. Four of them matched nothing the code writes and
  stayed at zero forever.
- The healthz sidecar measured its bootstrap window from its own process
  start, so a sidecar restart reopened a 30-minute "always healthy"
  window and hid a dead n8n from the MIG auto-healer.
"""

import importlib.util
import logging
import os
import re
import sys
import types
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from tests.fake_vm_facts import facts_for

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
TF = os.path.join(ROOT, "terraform")
AGENT = os.path.join(TF, "functions", "sre_agent")


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


# --- Warm-up windows ---


def _mig_initial_delay():
    return int(re.search(r"vm_boot_grace_seconds\s*=\s*(\d+)", _read(TF, "main.tf")).group(1))


def test_agent_grace_matches_mig_initial_delay():
    """Both Terraform values come from one local; the code default matches it."""
    assert re.search(r"initial_delay_sec\s*=\s*local\.vm_boot_grace_seconds\b", _read(TF, "main.tf"))
    assert re.search(
        r"BOOTSTRAP_GRACE_SECONDS\s*=\s*tostring\(local\.vm_boot_grace_seconds\)",
        _read(TF, "sre_agent.tf"),
    )
    from sre_agent.settings import Settings

    assert Settings.model_fields["bootstrap_grace_seconds"].default == _mig_initial_delay()


def test_sidecar_window_not_longer_than_mig_delay():
    """Sidecar must report real health before the MIG starts acting on it."""
    value = int(
        re.search(r'BOOTSTRAP_WINDOW_SECONDS:\s*"(\d+)"', _read(ROOT, "scripts", "startup_cos.sh")).group(1)
    )
    assert value <= _mig_initial_delay()


def _load_sidecar(uptime_text):
    """Import healthz_server.py with psycopg2 stubbed and /proc/uptime faked."""
    path = os.path.join(ROOT, "scripts", "healthz-sidecar", "healthz_server.py")
    spec = importlib.util.spec_from_file_location("healthz_server_under_test", path)
    module = importlib.util.module_from_spec(spec)
    real_open = open

    def fake_open(file, *args, **kwargs):
        if file == "/proc/uptime":
            if uptime_text is None:
                raise FileNotFoundError(file)
            from io import StringIO

            return StringIO(uptime_text)
        return real_open(file, *args, **kwargs)

    with patch.dict(sys.modules, {"psycopg2": types.ModuleType("psycopg2")}), \
         patch("builtins.open", fake_open), \
         patch("time.time", return_value=100_000.0):
        spec.loader.exec_module(module)
    return module


def test_sidecar_window_counts_from_vm_boot_not_process_start():
    # VM up for 2 h; the sidecar process just (re)started.
    module = _load_sidecar("7200.00 1000.00\n")
    assert module.START_TIME == pytest.approx(100_000.0 - 7200.0)


def test_sidecar_falls_back_to_process_start_without_proc_uptime():
    module = _load_sidecar(None)
    assert module.START_TIME == pytest.approx(100_000.0)


def test_startup_cos_inline_sidecar_matches_source():
    """Fallback healthz_server.py in startup_cos.sh must stay in sync with scripts/healthz-sidecar/."""
    canonical = _read(ROOT, "scripts", "healthz-sidecar", "healthz_server.py").strip()
    startup = _read(ROOT, "scripts", "startup_cos.sh")
    m = re.search(r'healthz_server\.py"\r?\n(.*?)\r?\nEOF', startup, re.S)
    assert m is not None, "inline healthz_server.py heredoc not found in startup_cos.sh"
    assert m.group(1).strip() == canonical


# --- Log metrics ---


def _metric_events_and_fields():
    tf = _read(TF, "sre_agent.tf")
    events = set(re.findall(r'jsonPayload\.event\s*=\s*"([^"]+)"', tf))
    for group in re.findall(r"jsonPayload\.event\s*=\s*\(([^)]*)\)", tf):
        events |= set(re.findall(r'"([^"]+)"', group))
    fields = set(re.findall(r"EXTRACT\(jsonPayload\.(\w+)\)", tf))
    return events, fields


def _agent_source():
    return "\n".join(
        _read(AGENT, name) for name in os.listdir(AGENT) if name.endswith(".py")
    )


def test_every_metric_event_is_written_as_json_field():
    events, _ = _metric_events_and_fields()
    source = _agent_source()
    missing = sorted(e for e in events if f'"event": "{e}"' not in source)
    assert not missing, f"metrics count events no code writes via extra=: {missing}"


def test_every_extracted_field_is_written():
    _, fields = _metric_events_and_fields()
    source = _agent_source()
    missing = sorted(f for f in fields if f'"{f}"' not in source)
    assert not missing, f"metrics extract fields no code writes: {missing}"


def _incident():
    from sre_agent.models import Incident

    return Incident(
        id="inc-m-1",
        kind="n8n_error",
        severity="warning",
        started_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        resource={"vm": "n8n-1szm"},
        raw_payload={},
        source="cloud-monitoring",
    )


def _run(caplog, **overrides):
    defaults = dict(
        live_migration=False, vm_age=99_999, window=("win-1", False)
    )
    defaults.update(overrides)
    incident = _incident()
    with patch("sre_agent.main.settings") as s, \
         patch("sre_agent.main.parse_alert", return_value=incident), \
         patch("sre_agent.main.is_duplicate", return_value=False), \
         patch("sre_agent.main.mark_seen"), \
         patch("sre_agent.main.vm_facts", facts_for(incident, live_migration=defaults["live_migration"], vm_age=defaults["vm_age"])), \
         patch("sre_agent.main.persist_diagnosis_skipped"), \
         patch("sre_agent.main.notify_telegram_brief"), \
         patch("sre_agent.main.find_or_create_incident_window", return_value=defaults["window"]):
        s.enabled = True
        s.notify_suppressed = False
        from sre_agent.main import sre_agent

        event = MagicMock()
        event.data = {"message": {"data": ""}}
        with caplog.at_level(logging.INFO, logger="sre_agent.main"):
            result = sre_agent(event)
    return result, [r for r in caplog.records if getattr(r, "event", None)]


@pytest.mark.parametrize(
    "overrides, reason",
    [({"live_migration": True}, "live_migration"), ({"vm_age": 100}, "bootstrap_grace")],
)
def test_suppression_logs_event_with_reason(caplog, overrides, reason):
    result, records = _run(caplog, **overrides)

    assert result == f"suppressed:{reason}"
    hits = [r for r in records if r.event == "suppressed"]
    assert len(hits) == 1 and hits[0].reason == reason


def test_correlation_logs_event(caplog):
    result, records = _run(caplog, window=("win-1", True))

    assert result == "correlated"
    assert [r.event for r in records].count("correlated") == 1


def test_llm_call_log_has_tokens_total(caplog):
    from sre_agent import llm

    settings = MagicMock(
        llm_provider="gemini", llm_model="gemini-1.5-flash-002",
        llm_timeout_seconds=5, llm_api_key="k",
    )
    reply = '{"hypothesis": "h", "evidence_refs": [], "confidence": "low", "suggested_fix": "f"}'
    with patch("sre_agent.llm.settings", settings), \
         patch("sre_agent.llm._call_gemini", return_value=(reply, {"input": 120, "output": 30})), \
         caplog.at_level(logging.INFO, logger="sre_agent.llm"):
        llm.analyze_with_llm(_incident(), [])

    call = next(r for r in caplog.records if getattr(r, "event", None) == "llm_call")
    assert call.tokens_total == 150
