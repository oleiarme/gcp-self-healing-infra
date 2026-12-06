"""Alert payload in the exact shape Cloud Monitoring publishes to Pub/Sub.

Taken from the schema example at
https://cloud.google.com/monitoring/support/notification-options
(checked 2026-11-30) and adapted to this project's policy. Note the types:
started_at/ended_at are Unix epoch seconds (numbers), resource_name is
"<project> <instance>" (space-separated), policy_name is the display name.
"""

import copy


def real_alert(state: str = "open") -> dict:
    payload = {
        "incident": {
            "incident_id": "0.opqiw61fsv7p",
            "scoping_project_id": "idealist-426118",
            "scoping_project_number": 866288700257,
            "url": "https://console.cloud.google.com/monitoring/alerting/incidents/0.opqiw61fsv7p",
            "severity": "Warning",  # sre_vm_cpu_high is WARNING in sre_agent.tf
            "started_at": 1764493501,
            "state": state,
            "resource_id": "11223344",
            "resource_name": "idealist-426118 n8n-1szm",
            "resource_display_name": "n8n-1szm",
            "resource_type_display_name": "VM Instance",
            "resource": {
                "type": "gce_instance",
                "labels": {"instance_id": "11223344", "project_id": "idealist-426118",
                           "zone": "us-central1-a"},
            },
            "metric": {"type": "compute.googleapis.com/instance/cpu/utilization",
                       "displayName": "CPU utilization", "labels": {}},
            "policy_name": "VM CPU > 85% for 3m",
            "policy_user_labels": {"sre_kind": "vm_cpu_high", "nightly_snooze": "fast"},
            "condition_name": "CPU utilization sustained > 85%",
            "threshold_value": "0.85",
            "observed_value": "0.91",
            "summary": "CPU utilization for n8n-1szm is above the threshold of 0.85.",
        },
        "version": "1.2",
    }
    if state == "closed":
        payload["incident"]["ended_at"] = 1764495301
    return copy.deepcopy(payload)
