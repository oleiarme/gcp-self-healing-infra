"""Contract between producer and consumers of diagnostic context.

Why: gather_context (context.py) names log signals n8n_logs / pg_logs /
cloudflared_logs, while rules.py looked for kind "logs" and prompts.py
for source "cf_logs". Each module passed its own unit tests, but the
real pipeline handed rules zero log lines and the LLM no tunnel logs.
Likewise alerts.py never copied resource.labels.instance_id from the
real Cloud Monitoring payload, so CPU metrics were queried with an empty
instance id and the live-migration check filtered a numeric field by
VM name.

These tests feed the real alert shape through the real producer and
assert that each consumer actually sees the data.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from sre_agent.alerts import parse_alert
from sre_agent.models import LogLine
from tests.fixtures_cloud_monitoring import real_alert

INSTANCE_ID = "11223344"  # resource.labels.instance_id in real_alert()


def _settings():
    settings = MagicMock()
    settings.project_id = "idealist-426118"
    settings.log_lookback_minutes = 5
    settings.log_lines_per_container = 100
    settings.n8n_public_host = "n8n.example.com"
    return settings


def _line(text, container):
    return LogLine(
        timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
        text=text,
        container=container,
    )


def _incident(kind):
    incident = parse_alert(real_alert())
    return incident.model_copy(update={"kind": kind})


def _gather(incident, n8n_text="", cf_text=""):
    from sre_agent.context import gather_context

    def fake_get_logs(project_id, container, *args):
        if container == "n8n" and n8n_text:
            return [_line(n8n_text, "n8n")], False
        return [], False

    with patch("sre_agent.context.get_logs", side_effect=fake_get_logs), \
         patch("sre_agent.context.get_metric_series", return_value=[]) as metrics, \
         patch("sre_agent.context.probe_external_reachability",
               return_value={"dns_ok": True, "tcp_ok": True}), \
         patch("sre_agent.context.get_cloudflared_logs",
               return_value=([_line(cf_text, "cloudflared")] if cf_text else [], False)):
        signals, _ = gather_context(incident, _settings())
    return signals, metrics


def test_rules_see_log_lines_from_gather_context():
    """A log-only pattern (ECONNREFUSED) must drive the rule-based diagnosis."""
    from sre_agent.rules import rule_based_diagnose

    incident = _incident("n8n_error")
    signals, _ = _gather(incident, n8n_text="Error: connect ECONNREFUSED 10.0.0.5:5432")

    diagnosis = rule_based_diagnose(incident, signals)

    assert diagnosis.hypothesis.startswith("ECONNREFUSED")
    assert any("ECONNREFUSED" in ref for ref in diagnosis.evidence_refs)


def test_llm_prompt_includes_cloudflared_logs():
    from sre_agent.prompts import format_user_prompt

    incident = _incident("external_unreachable")
    signals, _ = _gather(incident, cf_text="tunnel-marker-7f3a connection lost")

    prompt = format_user_prompt(incident, signals)

    assert "tunnel-marker-7f3a" in prompt


def test_real_alert_carries_instance_id():
    incident = parse_alert(real_alert())

    assert incident.resource.get("instance_id") == INSTANCE_ID


def test_cpu_metrics_queried_with_instance_id():
    _, metrics = _gather(_incident("cpu"))

    assert metrics.call_args.args[1] == INSTANCE_ID


def test_live_migration_filter_uses_numeric_instance_id():
    from sre_agent.context import is_live_migration_in_window

    client = MagicMock()
    client.list_entries.return_value = iter([])
    with patch("sre_agent.context._get_logging_client", return_value=client):
        is_live_migration_in_window(parse_alert(real_alert()))

    filter_str = client.list_entries.call_args.kwargs["filter_"]
    assert f'resource.labels.instance_id="{INSTANCE_ID}"' in filter_str
    assert "n8n-1szm" not in filter_str
