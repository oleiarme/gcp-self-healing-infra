"""Unit tests for alerts.py — parse_alert function.

Validates: Requirements 1.1–1.8
Tests cover:
  - Mapping policy_name → kind + severity for all 5 alert types
  - Validation of required fields (incident_id, policy_name)
  - Returns None for bad payloads
  - Deterministic parsing (same payload → same Incident)
  - Registry pattern (KIND_HANDLERS dict) for extensibility
  - Extraction of started_at, resource info, raw_payload
"""

from datetime import datetime, timezone

import pytest

from sre_agent.alerts import parse_alert, KIND_HANDLERS


# --- Helper: build a valid Cloud Monitoring payload ---


def _make_payload(
    incident_id: str = "inc-12345",
    policy_name: str = "vm_cpu_high",
    started_at: str = "2026-01-15T03:00:00Z",
    resource_name: str = "projects/my-proj/zones/us-central1-a/instances/n8n-prod-abc1",
    observed_time: str | None = None,
    extra_fields: dict | None = None,
) -> dict:
    """Build a minimal valid Cloud Monitoring alert payload."""
    payload = {
        "incident": {
            "incident_id": incident_id,
            "policy_name": policy_name,
            "started_at": started_at,
            "resource_name": resource_name,
            "resource": {
                "labels": {
                    "instance_id": "123456789",
                },
            },
        },
    }
    if observed_time:
        payload["incident"]["observed_time"] = observed_time
    if extra_fields:
        payload["incident"].update(extra_fields)
    return payload


# --- Tests: policy_name → kind + severity mapping ---


class TestPolicyMapping:
    """Req 1.1–1.5: Each policy_name maps to correct kind and severity."""

    def test_vm_cpu_high(self):
        """Req 1.1: vm_cpu_high → kind='cpu', severity='warning'."""
        payload = _make_payload(policy_name="vm_cpu_high")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "cpu"
        assert incident.severity == "warning"

    def test_vm_memory_high(self):
        """Req 1.2: vm_memory_high → kind='mem', severity='critical'."""
        payload = _make_payload(policy_name="vm_memory_high")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "mem"
        assert incident.severity == "critical"

    def test_postgres_fatal(self):
        """Req 1.3: postgres_fatal → kind='pg_fatal', severity='critical'."""
        payload = _make_payload(policy_name="postgres_fatal")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "pg_fatal"
        assert incident.severity == "critical"

    def test_n8n_error_spike(self):
        """Req 1.4: n8n_error_spike → kind='n8n_error', severity='warning'."""
        payload = _make_payload(policy_name="n8n_error_spike")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "n8n_error"
        assert incident.severity == "warning"

    def test_external_unreachable(self):
        """Req 1.5: external_unreachable → kind='external_unreachable', severity='critical'."""
        payload = _make_payload(policy_name="external_unreachable")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "external_unreachable"
        assert incident.severity == "critical"

    def test_unknown_policy_returns_none(self):
        """Unknown policy_name → returns None (not in registry)."""
        payload = _make_payload(policy_name="unknown_policy_xyz")
        incident = parse_alert(payload)
        assert incident is None


# --- Tests: required field validation ---


class TestRequiredFieldValidation:
    """Req 1.7: Returns None when required fields are missing."""

    def test_missing_incident_key(self):
        """No 'incident' key at all → None."""
        payload = {"version": "1.0"}
        assert parse_alert(payload) is None

    def test_missing_incident_id(self):
        """Missing incident.incident_id → None."""
        payload = {
            "incident": {
                "policy_name": "vm_cpu_high",
                "started_at": "2026-01-15T03:00:00Z",
            }
        }
        assert parse_alert(payload) is None

    def test_missing_policy_name(self):
        """Missing incident.policy_name → None."""
        payload = {
            "incident": {
                "incident_id": "inc-123",
                "started_at": "2026-01-15T03:00:00Z",
            }
        }
        assert parse_alert(payload) is None

    def test_empty_incident_id(self):
        """Empty string incident_id → None."""
        payload = _make_payload(incident_id="")
        assert parse_alert(payload) is None

    def test_empty_policy_name(self):
        """Empty string policy_name → None."""
        payload = _make_payload(policy_name="")
        assert parse_alert(payload) is None

    def test_none_payload(self):
        """None payload → None (graceful handling)."""
        assert parse_alert(None) is None

    def test_empty_dict_payload(self):
        """Empty dict → None."""
        assert parse_alert({}) is None


# --- Tests: Incident fields extraction ---


class TestIncidentExtraction:
    """Correct extraction of id, started_at, resource, raw_payload, source."""

    def test_incident_id_extracted(self):
        """incident.id comes from payload incident.incident_id."""
        payload = _make_payload(incident_id="my-unique-id-42")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.id == "my-unique-id-42"

    def test_started_at_from_started_at_field(self):
        """started_at parsed from incident.started_at."""
        payload = _make_payload(started_at="2026-06-15T10:30:00Z")
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.started_at == datetime(2026, 6, 15, 10, 30, 0, tzinfo=timezone.utc)

    def test_started_at_fallback_to_observed_time(self):
        """If started_at missing, use incident.observed_time."""
        payload = {
            "incident": {
                "incident_id": "inc-fallback",
                "policy_name": "vm_cpu_high",
                "observed_time": "2026-03-20T14:00:00Z",
                "resource_name": "projects/p/zones/z/instances/vm1",
            }
        }
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.started_at == datetime(2026, 3, 20, 14, 0, 0, tzinfo=timezone.utc)

    def test_resource_contains_vm_name(self):
        """resource dict contains vm name extracted from resource_name."""
        payload = _make_payload(
            resource_name="projects/my-proj/zones/us-central1-a/instances/n8n-prod-xyz"
        )
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.resource.get("vm") == "n8n-prod-xyz"

    def test_raw_payload_stored(self):
        """raw_payload contains the original payload dict."""
        payload = _make_payload()
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.raw_payload == payload

    def test_source_is_cloud_monitoring(self):
        """source field is always 'cloud-monitoring'."""
        payload = _make_payload()
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.source == "cloud-monitoring"


# --- Tests: Deterministic parsing (P3) ---


class TestDeterminism:
    """Req 1.6 / P3: Same payload → same Incident."""

    def test_same_payload_same_result(self):
        """Calling parse_alert twice with same payload gives identical Incident."""
        payload = _make_payload(
            incident_id="det-test-001",
            policy_name="postgres_fatal",
            started_at="2026-01-15T03:00:00Z",
        )
        result1 = parse_alert(payload)
        result2 = parse_alert(payload)
        assert result1 is not None
        assert result2 is not None
        assert result1.id == result2.id
        assert result1.kind == result2.kind
        assert result1.severity == result2.severity
        assert result1.started_at == result2.started_at
        assert result1.resource == result2.resource
        assert result1.source == result2.source


# --- Tests: Registry pattern (Req 1.8) ---


class TestRegistryPattern:
    """Req 1.8: KIND_HANDLERS dict for extensibility."""

    def test_kind_handlers_is_dict(self):
        """KIND_HANDLERS is a dict mapping policy_name → handler."""
        assert isinstance(KIND_HANDLERS, dict)

    def test_kind_handlers_contains_all_5_policies(self):
        """All 5 MVP policy names are registered."""
        expected = {
            "vm_cpu_high",
            "vm_memory_high",
            "postgres_fatal",
            "n8n_error_spike",
            "external_unreachable",
        }
        assert expected.issubset(set(KIND_HANDLERS.keys()))

    def test_kind_handlers_values_are_callable(self):
        """Each handler in the registry is callable."""
        for name, handler in KIND_HANDLERS.items():
            assert callable(handler), f"Handler for '{name}' is not callable"


# --- Tests: real Cloud Monitoring payloads (policy display name + user labels) ---


class TestRealPolicyPayload:
    """Cloud Monitoring puts the policy *display name* in policy_name and the
    policy user labels in policy_user_labels. Until 2026-11-30 the agent only
    looked at policy_name, so every real alert (e.g. 09:05 "n8n unreachable
    from internet (deep healthcheck)") was dropped as bad_payload."""

    def test_display_name_with_sre_kind_label_is_recognized(self):
        payload = _make_payload(
            policy_name="n8n unreachable from internet (deep healthcheck)",
            extra_fields={"policy_user_labels": {
                "sre_kind": "external_unreachable", "nightly_snooze": "fast"}},
        )
        incident = parse_alert(payload)
        assert incident is not None
        assert incident.kind == "external_unreachable"
        assert incident.severity == "critical"

    def test_display_name_without_label_is_not_guessed(self):
        payload = _make_payload(policy_name="VM CPU > 85% for 3m")
        assert parse_alert(payload) is None

    def test_unknown_sre_kind_label_falls_back_to_policy_name(self):
        payload = _make_payload(
            policy_name="vm_cpu_high",
            extra_fields={"policy_user_labels": {"sre_kind": "no_such_kind"}},
        )
        assert parse_alert(payload).kind == "cpu"

    def test_terraform_sre_kind_labels_match_registry(self):
        """Every sre_kind label in sre_agent.tf is a registry key, and every
        registry key has a policy that sends it — catches drift either way."""
        import os
        import re

        tf = os.path.join(os.path.dirname(__file__), "..", "..", "..", "sre_agent.tf")
        with open(tf, encoding="utf-8") as f:
            labels = set(re.findall(r'sre_kind\s*=\s*"([^"]+)"', f.read()))
        assert labels == set(KIND_HANDLERS)


class TestSeverityFromPayload:
    """Severity is set per alert policy in sre_agent.tf. Cloud Monitoring
    copies it into incident.severity; the handler value is only a fallback,
    kept equal to Terraform by the contract test below.
    Before 2026-12-06 the agent ignored the payload, so changing a policy's
    severity in Terraform changed Telegram but not the agent's incident."""

    def test_payload_severity_overrides_handler(self):
        # handler says critical for mem; Terraform-side change to Warning wins
        payload = _make_payload(policy_name="vm_memory_high",
                                extra_fields={"severity": "Warning"})
        assert parse_alert(payload).severity == "warning"

    def test_payload_severity_is_case_insensitive(self):
        payload = _make_payload(policy_name="vm_cpu_high",
                                extra_fields={"severity": "CRITICAL"})
        assert parse_alert(payload).severity == "critical"

    @pytest.mark.parametrize("value", [None, "", "No severity", "Error", 3])
    def test_unusable_payload_severity_falls_back_to_handler(self, value):
        extra = {} if value is None else {"severity": value}
        payload = _make_payload(policy_name="vm_memory_high", extra_fields=extra)
        assert parse_alert(payload).severity == "critical"

    def test_terraform_severity_matches_handler_fallback(self):
        """The fallback must not lie: for each policy in sre_agent.tf with an
        sre_kind label, its severity equals the handler default. Catches a
        Terraform change that forgot the Python side (or the reverse)."""
        import os
        import re

        tf = os.path.join(os.path.dirname(__file__), "..", "..", "..", "sre_agent.tf")
        with open(tf, encoding="utf-8") as f:
            text = f.read()
        blocks = re.split(r'(?m)^resource\s+"google_monitoring_alert_policy"', text)[1:]
        pairs = {}
        for block in blocks:
            kind = re.search(r'sre_kind\s*=\s*"([^"]+)"', block)
            sev = re.search(r'(?m)^\s*severity\s*=\s*"([^"]+)"', block)
            if kind and sev:
                pairs[kind.group(1)] = sev.group(1).lower()

        assert set(pairs) == set(KIND_HANDLERS)
        for sre_kind, tf_severity in pairs.items():
            _, py_severity = KIND_HANDLERS[sre_kind]({})
            assert tf_severity == py_severity, (
                f"{sre_kind}: sre_agent.tf says {tf_severity}, alerts.py says {py_severity}")


class TestRealPayloadTypes:
    """Since 2026-11-30 10:37 every real alert crashed parse_alert with
    "AttributeError: 'int' object has no attribute 'replace'": started_at is
    Unix epoch seconds, not an ISO string. HTTP 500, Pub/Sub retried it."""

    def test_epoch_started_at_and_space_separated_resource_name(self):
        from tests.fixtures_cloud_monitoring import real_alert

        incident = parse_alert(real_alert())

        assert incident is not None
        assert incident.kind == "cpu"
        assert incident.started_at == datetime(2025, 11, 30, 9, 5, 1, tzinfo=timezone.utc)
        assert incident.resource["vm"] == "n8n-1szm"

    def test_float_epoch_is_accepted(self):
        payload = _make_payload(started_at=1764493501.5)
        assert parse_alert(payload).started_at.year == 2025
