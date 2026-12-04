"""Bootstrap grace needs the right VM and the right "age".

Why (production, 2026-12-04):
- external_unreachable comes from an uptime check, not a VM. Its
  resource_name is "{project_id=idealist-426118}", which the parser took
  for a VM name; every Compute API lookup failed with 400 "Invalid value
  for field 'instance'", so bootstrap grace never applied.
- The nightly job stops the VM and the morning job starts it again from
  the standby pool; it is not recreated. n8n-1szm: created 2025-11-25,
  last started 2026-12-04. Age from creation_timestamp was 9 days, so a
  VM that had booted 5 minutes ago never counted as warming up.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from sre_agent.alerts import parse_alert
from sre_agent.models import Incident
from tests.fixtures_cloud_monitoring import real_alert

NOW = datetime(2026, 12, 4, 14, 5, tzinfo=timezone.utc)


def _uptime_alert():
    payload = real_alert()
    inc = payload["incident"]
    inc["resource_name"] = "{project_id=idealist-426118}"
    inc["resource"] = {"type": "uptime_url", "labels": {"project_id": "idealist-426118"}}
    inc["policy_user_labels"] = {"sre_kind": "external_unreachable"}
    return payload


def test_uptime_alert_has_no_bogus_vm_name():
    incident = parse_alert(_uptime_alert())

    assert "vm" not in incident.resource


def test_real_vm_alert_keeps_vm_name():
    assert parse_alert(real_alert()).resource["vm"] == "n8n-1szm"


def _incident(resource):
    return Incident(
        id="inc-age-1",
        kind="external_unreachable",
        severity="critical",
        started_at=NOW,
        resource=resource,
        raw_payload={},
        source="cloud-monitoring",
    )


def _instance(created, last_start):
    inst = MagicMock()
    inst.creation_timestamp = created.isoformat()
    inst.last_start_timestamp = last_start.isoformat() if last_start else ""
    return inst


@pytest.fixture
def compute():
    """Patch the Compute clients and freeze 'now'."""
    import sre_agent.context as ctx

    ctx._instance_age_cache.clear()
    instances = MagicMock()
    migs = MagicMock()
    fake_dt = MagicMock(wraps=datetime)
    fake_dt.now.return_value = NOW
    with patch("google.cloud.compute_v1.InstancesClient", return_value=instances), \
         patch("google.cloud.compute_v1.RegionInstanceGroupManagersClient", return_value=migs), \
         patch.object(ctx, "datetime", fake_dt):
        yield instances, migs
    ctx._instance_age_cache.clear()


def test_age_counts_from_last_start_not_creation(compute):
    from sre_agent.context import instance_age_seconds_cached

    instances, _ = compute
    instances.get.return_value = _instance(
        created=NOW - timedelta(days=9), last_start=NOW - timedelta(minutes=5)
    )

    age = instance_age_seconds_cached(_incident({"vm": "n8n-1szm"}))

    assert age == pytest.approx(300)


def test_age_falls_back_to_creation_when_never_restarted(compute):
    from sre_agent.context import instance_age_seconds_cached

    instances, _ = compute
    instances.get.return_value = _instance(created=NOW - timedelta(minutes=7), last_start=None)

    assert instance_age_seconds_cached(_incident({"vm": "n8n-1szm"})) == pytest.approx(420)


def test_alert_without_vm_uses_the_mig_instance(compute):
    from sre_agent.context import instance_age_seconds_cached

    instances, migs = compute
    managed = MagicMock()
    managed.instance = (
        "https://www.googleapis.com/compute/v1/projects/idealist-426118"
        "/zones/us-central1-a/instances/n8n-1szm"
    )
    migs.list_managed_instances.return_value = [managed]
    instances.get.return_value = _instance(
        created=NOW - timedelta(days=9), last_start=NOW - timedelta(minutes=5)
    )

    age = instance_age_seconds_cached(_incident({"public_host": "n8n.example.com"}))

    assert age == pytest.approx(300)
    assert migs.list_managed_instances.call_args.kwargs["instance_group_manager"] == "n8n-mig"
    assert instances.get.call_args.kwargs["instance"] == "n8n-1szm"
