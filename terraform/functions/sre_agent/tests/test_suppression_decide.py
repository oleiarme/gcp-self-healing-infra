"""Suppression rules on the real alert shape: decide(incident, facts).

Why:
- The MIG keeps its VM in a standby pool: created once, stopped every
  night, started every morning. Bootstrap grace measured age from
  creation, so the VM always looked days old and morning start-up alerts
  were diagnosed as real faults. Age must come from lastStartTimestamp.
- Audit logs label live migration with the numeric instance id; a filter
  by VM name never matches.
- external_unreachable is an uptime check: its payload names no VM, so
  the VM identity must come from the MIG's running instance.
- Any GCP failure must let the incident through (fail-open).
"""

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from sre_agent.alerts import parse_alert
from sre_agent.suppression import GcpVmFacts, Suppressed, Vm, decide
from tests.fake_vm_facts import FakeVmFacts
from tests.fixtures_cloud_monitoring import real_alert

INSTANCE_ID = "11223344"  # resource.labels.instance_id in real_alert()
VM_NAME = "n8n-1szm"  # resource_name in real_alert()


def _ago(seconds):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def _vm_alert(sre_kind):
    payload = real_alert()
    payload["incident"]["policy_user_labels"]["sre_kind"] = sre_kind
    return parse_alert(payload)


def _uptime_alert():
    """external_unreachable as the uptime check sends it: no VM in payload."""
    payload = real_alert()
    data = payload["incident"]
    data["policy_user_labels"]["sre_kind"] = "external_unreachable"
    data["resource"] = {
        "type": "uptime_url",
        "labels": {"host": "n8n.example.com", "project_id": "idealist-426118"},
    }
    data["resource_name"] = "idealist-426118 n8n.example.com"
    data["resource_display_name"] = "n8n.example.com"
    data["resource_type_display_name"] = "Uptime Check URL"
    del data["resource_id"]
    return parse_alert(payload)


# --- (a) Bootstrap grace uses the last start, not creation ---


@pytest.mark.parametrize("sre_kind", ["external_unreachable", "n8n_error_spike"])
def test_vm_started_10_min_ago_is_in_bootstrap_grace(sre_kind):
    incident = _vm_alert(sre_kind)
    facts = FakeVmFacts(last_start={VM_NAME: _ago(600)})

    result = decide(incident, facts)

    assert result is not None and result.reason == "bootstrap_grace"
    assert result.vm_age == pytest.approx(600, abs=5)


def test_vm_started_3_h_ago_is_not_suppressed():
    facts = FakeVmFacts(last_start={VM_NAME: _ago(3 * 3600)})

    assert decide(_vm_alert("n8n_error_spike"), facts) is None


def test_grace_ends_exactly_at_threshold():
    """Age is strictly less than the threshold: 2399 s suppressed, 2400 s not.
    The clock is fixed, so the age is exact and `<=` would fail the second assert."""
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    started = lambda age: FakeVmFacts(last_start={VM_NAME: now - timedelta(seconds=age)})

    assert decide(_vm_alert("n8n_error_spike"), started(2399), now=now) == Suppressed(
        reason="bootstrap_grace", vm_age=2399
    )
    assert decide(_vm_alert("n8n_error_spike"), started(2400), now=now) is None
    assert decide(_vm_alert("n8n_error_spike"), started(2401), now=now) is None


def test_booting_vm_is_in_bootstrap_grace_without_start_time():
    """A VM still PROVISIONING/STAGING has no lastStartTimestamp yet; it is
    booting, so it must not be diagnosed. last_started_at is not consulted."""
    facts = FakeVmFacts(mig_vm=Vm(name="n8n-abcd", instance_id="555", booting=True))

    assert decide(_uptime_alert(), facts) == Suppressed(reason="bootstrap_grace", vm_age=0)


def test_booting_vm_is_not_suppressed_for_other_kinds():
    incident = _uptime_alert().model_copy(update={"kind": "cpu"})
    facts = FakeVmFacts(mig_vm=Vm(name="n8n-abcd", instance_id="555", booting=True))

    assert decide(incident, facts) is None


@pytest.mark.parametrize("sre_kind", ["vm_cpu_high", "vm_memory_high", "postgres_fatal"])
def test_grace_does_not_apply_to_other_kinds(sre_kind):
    facts = FakeVmFacts(last_start={VM_NAME: _ago(600)})

    assert decide(_vm_alert(sre_kind), facts) is None


def test_never_started_vm_is_not_suppressed():
    assert decide(_vm_alert("n8n_error_spike"), FakeVmFacts()) is None


# --- (b) Live migration matched by numeric instance id ---


def test_migration_of_payload_instance_id_is_suppressed():
    incident = _vm_alert("vm_cpu_high")
    facts = FakeVmFacts(migrations={INSTANCE_ID: [incident.started_at + timedelta(seconds=60)]})

    assert decide(incident, facts) == Suppressed(reason="live_migration")


def test_migration_of_another_instance_is_not_suppressed():
    incident = _vm_alert("vm_cpu_high")
    facts = FakeVmFacts(migrations={"99999": [incident.started_at]})

    assert decide(incident, facts) is None


def test_migration_outside_window_is_not_suppressed():
    incident = _vm_alert("vm_cpu_high")
    facts = FakeVmFacts(migrations={INSTANCE_ID: [incident.started_at + timedelta(seconds=301)]})

    assert decide(incident, facts) is None


def test_live_migration_wins_over_bootstrap_grace():
    incident = _vm_alert("n8n_error_spike")
    facts = FakeVmFacts(
        last_start={VM_NAME: _ago(600)},
        migrations={INSTANCE_ID: [incident.started_at]},
    )

    assert decide(incident, facts).reason == "live_migration"


# --- (c) Uptime alert: VM identity from the MIG ---


def test_uptime_alert_carries_no_vm():
    assert "instance_id" not in _uptime_alert().resource


def test_uptime_alert_uses_mig_running_vm_for_grace():
    facts = FakeVmFacts(
        mig_vm=Vm(name="n8n-abcd", instance_id="555"),
        last_start={"n8n-abcd": _ago(600)},
    )

    result = decide(_uptime_alert(), facts)

    assert result is not None and result.reason == "bootstrap_grace"


def test_uptime_alert_uses_mig_running_vm_for_migration():
    incident = _uptime_alert()
    facts = FakeVmFacts(
        mig_vm=Vm(name="n8n-abcd", instance_id="555"),
        migrations={"555": [incident.started_at]},
    )

    assert decide(incident, facts).reason == "live_migration"


def test_uptime_alert_without_running_vm_is_not_suppressed():
    facts = FakeVmFacts(last_start={"n8n-abcd": _ago(600)})

    assert decide(_uptime_alert(), facts) is None


# --- (d) Fail-open ---


@pytest.mark.parametrize("incident_fn", [lambda: _vm_alert("n8n_error_spike"), _uptime_alert])
def test_api_error_is_not_suppressed(incident_fn, caplog):
    facts = FakeVmFacts(
        mig_vm=Vm(name=VM_NAME, instance_id=INSTANCE_ID),
        last_start={VM_NAME: _ago(600)},
        error=RuntimeError("503 backend unavailable"),
    )

    with caplog.at_level(logging.WARNING, logger="sre_agent.suppression"):
        assert decide(incident_fn(), facts) is None

    assert {"live_migration_check_error", "compute_api_error"} & {
        getattr(r, "event", None) for r in caplog.records
    }


def test_api_error_logs_existing_event_names(caplog):
    facts = FakeVmFacts(error=RuntimeError("503"))

    with caplog.at_level(logging.WARNING, logger="sre_agent.suppression"):
        decide(_vm_alert("n8n_error_spike"), facts)

    events = [getattr(r, "event", None) for r in caplog.records]
    assert "live_migration_check_error" in events
    assert "compute_api_error" in events


# --- GCP adapter ---


def _instance(created, last_start):
    return MagicMock(creation_timestamp=created, last_start_timestamp=last_start)


def test_adapter_age_uses_last_start_timestamp():
    client = MagicMock()
    client.get.return_value = _instance("2026-11-01T08:00:00.000-07:00", "2026-12-04T07:50:00.000-08:00")
    with patch("google.cloud.compute_v1.InstancesClient", return_value=client):
        started = GcpVmFacts().last_started_at(VM_NAME)

    assert started == datetime(2026, 12, 4, 15, 50, tzinfo=timezone.utc)


def test_adapter_no_last_start_and_no_creation_is_unknown():
    client = MagicMock()
    client.get.return_value = _instance("", "")
    with patch("google.cloud.compute_v1.InstancesClient", return_value=client):
        assert GcpVmFacts().last_started_at(VM_NAME) is None


def test_adapter_missing_last_start_falls_back_to_creation_time():
    """A VM recreated by autohealing may have no lastStartTimestamp yet:
    its creation time is when it started booting."""
    client = MagicMock()
    client.get.return_value = _instance("2026-12-04T07:50:00.000-08:00", "")
    with patch("google.cloud.compute_v1.InstancesClient", return_value=client):
        started = GcpVmFacts().last_started_at(VM_NAME)

    assert started == datetime(2026, 12, 4, 15, 50, tzinfo=timezone.utc)


def test_adapter_caches_last_start_per_vm(caplog):
    client = MagicMock()
    client.get.return_value = _instance("", "2026-12-04T07:50:00.000-08:00")
    facts = GcpVmFacts()
    with patch("google.cloud.compute_v1.InstancesClient", return_value=client), \
         caplog.at_level(logging.INFO, logger="sre_agent.suppression"):
        first = facts.last_started_at(VM_NAME)
        second = facts.last_started_at(VM_NAME)

    assert first == second
    assert client.get.call_count == 1
    hits = [r.cache_hit for r in caplog.records if getattr(r, "event", None) == "compute_api_call"]
    assert hits == [False, True]


def test_adapter_migration_filter_uses_numeric_instance_id():
    client = MagicMock()
    client.list_entries.return_value = iter([])
    incident = _vm_alert("vm_cpu_high")
    with patch("sre_agent.suppression._get_logging_client", return_value=client):
        decide(incident, GcpVmFacts())

    filter_str = client.list_entries.call_args.kwargs["filter_"]
    assert f'resource.labels.instance_id="{INSTANCE_ID}"' in filter_str
    assert VM_NAME not in filter_str


def test_adapter_mig_running_vm_picks_running_instance():
    client = MagicMock()
    client.list_managed_instances.return_value = [
        MagicMock(instance_status="STOPPED", id=111,
                  instance="https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instances/n8n-old"),
        MagicMock(instance_status="RUNNING", id=555,
                  instance="https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instances/n8n-abcd"),
    ]
    with patch("google.cloud.compute_v1.RegionInstanceGroupManagersClient", return_value=client):
        vm = GcpVmFacts().mig_running_vm()

    assert vm == Vm(name="n8n-abcd", instance_id="555")
    assert not vm.booting
    kwargs = client.list_managed_instances.call_args.kwargs
    assert kwargs["instance_group_manager"] == "n8n-mig"
    assert kwargs["region"] == "us-central1"


def test_adapter_mig_lookup_stays_out_of_instance_cache_metric(caplog):
    """compute_api_calls_total (event=compute_api_call, label cache_hit)
    measures the per-VM instance cache. The uncached MIG lookup must log
    its own event, or every uptime alert drags the hit ratio down."""
    client = MagicMock()
    client.list_managed_instances.return_value = [_managed("RUNNING", 555, "n8n-abcd")]
    with patch("google.cloud.compute_v1.RegionInstanceGroupManagersClient", return_value=client), \
         caplog.at_level(logging.INFO, logger="sre_agent.suppression"):
        GcpVmFacts().mig_running_vm()

    events = [getattr(r, "event", None) for r in caplog.records]
    assert "compute_api_call" not in events
    assert "mig_instances_lookup" in events


def _managed(status, id_, name):
    return MagicMock(
        instance_status=status, id=id_,
        instance=f"https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instances/{name}",
    )


@pytest.mark.parametrize("status", ["PROVISIONING", "STAGING"])
def test_adapter_mig_booting_vm_is_marked_booting(status):
    client = MagicMock()
    client.list_managed_instances.return_value = [_managed("STOPPED", 111, "n8n-old"), _managed(status, 777, "n8n-new")]
    with patch("google.cloud.compute_v1.RegionInstanceGroupManagersClient", return_value=client):
        vm = GcpVmFacts().mig_running_vm()

    assert vm == Vm(name="n8n-new", instance_id="777", booting=True)


def test_adapter_mig_running_vm_wins_over_booting_one():
    client = MagicMock()
    client.list_managed_instances.return_value = [_managed("STAGING", 777, "n8n-new"), _managed("RUNNING", 555, "n8n-abcd")]
    with patch("google.cloud.compute_v1.RegionInstanceGroupManagersClient", return_value=client):
        vm = GcpVmFacts().mig_running_vm()

    assert vm == Vm(name="n8n-abcd", instance_id="555")
