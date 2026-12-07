"""Парсинг алертов Cloud Monitoring.

Функция parse_alert(payload) -> Incident | None:
  - Маппинг policy_name → kind; severity из payload (задан в Terraform),
    значение обработчика — запасное
  - Валидация обязательных полей
  - Registry-паттерн KIND_HANDLERS для расширяемости

Requirements: 1.1–1.8
"""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

try:
    from .models import Incident
except ImportError:
    from models import Incident  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Registry pattern (Req 1.8): new kinds added by registering a handler
# without modifying dispatch logic.
#
# Each handler receives the incident sub-dict and returns (kind, severity).
# ---------------------------------------------------------------------------


def _handle_cpu(incident_data: dict) -> tuple[str, str]:
    """Req 1.1: vm_cpu_high → kind='cpu', severity='warning'."""
    return ("cpu", "warning")


def _handle_mem(incident_data: dict) -> tuple[str, str]:
    """Req 1.2: vm_memory_high → kind='mem', severity='critical'."""
    return ("mem", "critical")


def _handle_pg_fatal(incident_data: dict) -> tuple[str, str]:
    """Req 1.3: postgres_fatal → kind='pg_fatal', severity='critical'."""
    return ("pg_fatal", "critical")


def _handle_n8n_error(incident_data: dict) -> tuple[str, str]:
    """Req 1.4: n8n_error_spike → kind='n8n_error', severity='warning'."""
    return ("n8n_error", "warning")


def _handle_external_unreachable(incident_data: dict) -> tuple[str, str]:
    """Req 1.5: external_unreachable → kind='external_unreachable', severity='critical'."""
    return ("external_unreachable", "critical")


KIND_HANDLERS: dict[str, Callable[[dict], tuple[str, str]]] = {
    "vm_cpu_high": _handle_cpu,
    "vm_memory_high": _handle_mem,
    "postgres_fatal": _handle_pg_fatal,
    "n8n_error_spike": _handle_n8n_error,
    "external_unreachable": _handle_external_unreachable,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_timestamp(value: str | int | float | None) -> datetime:
    """Parse a timestamp to datetime (UTC): Unix epoch seconds or ISO-8601.

    Cloud Monitoring sends started_at/ended_at as Unix epoch seconds (a JSON
    number); an ISO string is still accepted for direct/test payloads.

    Falls back to Unix epoch (1970-01-01T00:00:00Z) if value is None or
    unparseable. Using a fixed sentinel ensures determinism (P3): the same
    payload always produces the same Incident regardless of wall-clock time.
    """
    _EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
    if not value:
        return _EPOCH
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return _EPOCH
    try:
        # Handle 'Z' suffix and standard ISO format; attach UTC if naive.
        cleaned = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (ValueError, TypeError, AttributeError):
        return _EPOCH


def _payload_severity(value: Any) -> str | None:
    """Severity from the payload: Cloud Monitoring sends the policy's own
    severity ("Warning", "Critical", "Error", "No severity").

    The payload carries what the policy in sre_agent.tf says, so it wins over
    the handler default; test_alerts.py keeps both equal, so a severity change
    needs both files. Returns None for values the Incident model does not
    accept ("Error" included); the caller then keeps the handler's default.
    """
    if not isinstance(value, str):
        return None
    lowered = value.strip().lower()
    return lowered if lowered in ("warning", "critical") else None


def _extract_vm_name(resource_name: str | None) -> str:
    """Extract VM instance name from GCP resource_name path.

    Example: 'projects/p/zones/z/instances/my-vm' → 'my-vm'
    """
    if not isinstance(resource_name, str) or not resource_name.strip():
        return ""
    # Cloud Monitoring sends "<project> <instance-name>" (space-separated),
    # not a resource path.
    if "/" not in resource_name:
        parts = resource_name.split()
        return parts[-1] if parts else ""
    parts = resource_name.split("/")
    # Format: projects/{project}/zones/{zone}/instances/{instance}
    try:
        idx = parts.index("instances")
        return parts[idx + 1]
    except (ValueError, IndexError):
        # Fallback: return last segment
        return parts[-1] if parts else ""


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def parse_alert(payload: Any) -> "Incident | None":
    """Parse a Cloud Monitoring alert payload into an Incident.

    Returns None if:
      - payload is None or not a dict
      - required field incident.incident_id is missing/empty
      - required field incident.policy_name is missing/empty
      - policy_name is not in KIND_HANDLERS registry

    Deterministic (P3): same payload always produces the same Incident.

    Args:
        payload: Raw Cloud Monitoring alert payload dict.

    Returns:
        Incident model or None for invalid/unrecognized payloads.
    """
    # --- Validate payload structure ---
    if not isinstance(payload, dict):
        return None

    incident_data = payload.get("incident")
    if not isinstance(incident_data, dict):
        return None

    # --- Validate required fields (Req 1.7) ---
    incident_id = incident_data.get("incident_id")
    if not incident_id:  # None or empty string
        return None

    policy_name = incident_data.get("policy_name")
    if not policy_name:  # None or empty string
        return None

    # --- Dispatch via registry (Req 1.8) ---
    # Cloud Monitoring sends the policy display name in policy_name
    # ("VM CPU > 85% for 3m"), never a registry key, so real alerts carry
    # the key in the policy user label sre_kind (terraform/sre_agent.tf).
    # policy_name stays as fallback for payloads that already use the key.
    user_labels = incident_data.get("policy_user_labels")
    sre_kind = user_labels.get("sre_kind") if isinstance(user_labels, dict) else None
    handler = KIND_HANDLERS.get(sre_kind) or KIND_HANDLERS.get(policy_name)
    if handler is None:
        return None

    kind, default_severity = handler(incident_data)
    severity = _payload_severity(incident_data.get("severity")) or default_severity

    # --- Extract started_at (fallback to observed_time) ---
    started_at_raw = incident_data.get("started_at") or incident_data.get("observed_time")
    started_at = _parse_timestamp(started_at_raw)

    # --- Extract resource info ---
    resource_labels = incident_data.get("resource", {})
    resource_type = (
        resource_labels.get("type") if isinstance(resource_labels, dict) else None
    )
    resource_name = incident_data.get("resource_name", "")
    vm_name = _extract_vm_name(resource_name)

    resource: dict[str, str] = {}
    if vm_name and resource_type != "uptime_url":
        resource["vm"] = vm_name

    # Extract public_host from resource labels (Cloud Monitoring uptime_url uses
    # `host`; synthetic/legacy payloads may send `public_host`).
    if isinstance(resource_labels, dict):
        labels = resource_labels.get("labels", {})
        if isinstance(labels, dict):
            host = labels.get("public_host") or labels.get("host")
            if host:
                resource["public_host"] = str(host)
            # Numeric GCE id: CPU metrics and audit logs filter on it, not on name.
            if labels.get("instance_id"):
                resource["instance_id"] = str(labels["instance_id"])

    # --- Build Incident (deterministic — no randomness, no timestamps from clock) ---
    return Incident(
        id=incident_id,
        kind=kind,
        severity=severity,
        started_at=started_at,
        resource=resource,
        raw_payload=payload,
        source="cloud-monitoring",
    )
