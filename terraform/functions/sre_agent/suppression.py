"""Suppression: skip diagnosis of incidents caused by expected VM events.

decide(incident, facts, now=None) -> Suppressed | None. Two rules, in this order:
  1. Live migration — a migrateOnHostMaintenance / hostError audit event
     for the VM within ±LIVE_MIGRATION_WINDOW_SEC of incident start.
     Applies to all kinds.
  2. Bootstrap grace — the VM started less than BOOTSTRAP_GRACE_SECONDS
     ago (lastStartTimestamp, not creation: the MIG standby pool stops and
     starts the same VM every day). Only external_unreachable, n8n_error.
     A VM still PROVISIONING/STAGING (Vm.booting) has no start time yet:
     it counts as age 0, i.e. in grace.

VM identity: the payload's VM (name + numeric instance_id) for VM alerts;
the MIG's current RUNNING instance for alerts without a VM (uptime check).

Facts about the VM come through the VmFacts port; GcpVmFacts is the
production adapter. Any GCP error → not suppressed (fail-open).

Requirements: 9.2, 9.3
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

try:
    from .context import _get_logging_client
    from .models import Incident
    from .settings import settings
except ImportError:
    from context import _get_logging_client  # type: ignore[no-redef]
    from models import Incident  # type: ignore[no-redef]
    from settings import settings  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

_GRACE_KINDS = ("external_unreachable", "n8n_error")


@dataclass(frozen=True)
class Vm:
    """VM identity: instance name (Compute API) and numeric id (audit logs)."""

    name: str
    instance_id: str
    # True while the VM is PROVISIONING/STAGING: not running yet, so it has
    # no usable lastStartTimestamp. decide() treats it as age 0.
    booting: bool = False


@dataclass(frozen=True)
class Suppressed:
    """reason: "live_migration" or "bootstrap_grace"; vm_age only for grace."""

    reason: str
    vm_age: float | None = None


class VmFacts(Protocol):
    """Port: facts about VMs. Methods may raise on API errors."""

    def mig_running_vm(self) -> Vm | None:
        """Current RUNNING instance of the MIG; else one that is booting
        (PROVISIONING/STAGING) with booting=True; else None."""

    def last_started_at(self, vm_name: str) -> datetime | None:
        """lastStartTimestamp of the VM, or None if it never started."""

    def live_migration_between(
        self, instance_id: str, since: datetime, until: datetime
    ) -> bool:
        """True if a live migration event for the VM lies in [since, until]."""


def decide(
    incident: Incident, facts: VmFacts, now: datetime | None = None
) -> Suppressed | None:
    """Return why the incident is suppressed, or None to diagnose it.

    now: clock for the grace age; default is the current UTC time.
    """
    vm = _resolve_vm(incident, facts)
    if vm is None:
        return None

    if vm.instance_id:
        window = timedelta(seconds=settings.live_migration_window_sec)
        try:
            if facts.live_migration_between(
                vm.instance_id, incident.started_at - window, incident.started_at + window
            ):
                return Suppressed(reason="live_migration")
        except Exception as exc:
            logger.warning(
                "Live migration check failed: %s",
                str(exc),
                extra={"event": "live_migration_check_error"},
            )

    if incident.kind not in _GRACE_KINDS or not vm.name:
        return None
    if vm.booting:
        return Suppressed(reason="bootstrap_grace", vm_age=0)
    try:
        started_at = facts.last_started_at(vm.name)
    except Exception as exc:
        logger.warning(
            "Instance age lookup failed: %s",
            str(exc),
            extra={"event": "compute_api_error", "vm": vm.name},
        )
        return None
    if started_at is None:
        return None
    now = now or datetime.now(tz=timezone.utc)
    vm_age = (now - started_at).total_seconds()
    if vm_age < settings.bootstrap_grace_seconds:
        return Suppressed(reason="bootstrap_grace", vm_age=vm_age)
    return None


def _resolve_vm(incident: Incident, facts: VmFacts) -> Vm | None:
    """VM from the payload if it names one, else the MIG's running VM."""
    instance_id = incident.resource.get("instance_id", "")
    if instance_id:
        return Vm(name=incident.resource.get("vm", ""), instance_id=instance_id)
    try:
        return facts.mig_running_vm()
    except Exception as exc:
        logger.warning(
            "MIG instance lookup failed: %s",
            str(exc),
            extra={"event": "compute_api_error", "mig": settings.mig_name},
        )
        return None


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class GcpVmFacts:
    """VmFacts over Compute API and Cloud Logging.

    lastStartTimestamp is cached per VM for INSTANCE_CACHE_TTL_SEC
    (default 60s) to avoid API throttling.
    """

    def __init__(self) -> None:
        self._last_start_cache: dict[str, tuple[datetime, datetime]] = {}

    def mig_running_vm(self) -> Vm | None:
        from google.cloud import compute_v1

        # Own event name: compute_api_call feeds the instance-cache hit
        # ratio (sre_agent/compute_api_calls_total); this lookup is uncached.
        logger.info(
            "Compute API call: MIG instances",
            extra={"event": "mig_instances_lookup"},
        )
        client = compute_v1.RegionInstanceGroupManagersClient()
        booting: Vm | None = None
        for managed in client.list_managed_instances(
            project=settings.project_id,
            region=settings.mig_region,
            instance_group_manager=settings.mig_name,
        ):
            name = managed.instance.rsplit("/", 1)[-1]
            if managed.instance_status == "RUNNING":
                return Vm(name=name, instance_id=str(managed.id))
            if booting is None and managed.instance_status in ("PROVISIONING", "STAGING"):
                booting = Vm(name=name, instance_id=str(managed.id), booting=True)
        return booting

    def last_started_at(self, vm_name: str) -> datetime | None:
        now = datetime.now(tz=timezone.utc)
        cached = self._last_start_cache.get(vm_name)
        if cached and (now - cached[1]).total_seconds() < settings.instance_cache_ttl_sec:
            logger.info(
                "Compute API cache hit",
                extra={"event": "compute_api_call", "cache_hit": True},
            )
            return cached[0]

        logger.info(
            "Compute API cache miss",
            extra={"event": "compute_api_call", "cache_hit": False},
        )
        from google.cloud import compute_v1

        instance = compute_v1.InstancesClient().get(
            project=settings.project_id,
            zone=settings.default_zone,
            instance=vm_name,
        )
        # A freshly recreated VM may lack lastStartTimestamp: its creation
        # time is then its start time. Both empty: never started.
        timestamp = instance.last_start_timestamp or instance.creation_timestamp
        if not timestamp:
            return None
        started_at = _parse_ts(timestamp)
        self._last_start_cache[vm_name] = (started_at, now)
        return started_at

    def live_migration_between(
        self, instance_id: str, since: datetime, until: datetime
    ) -> bool:
        # resource.labels.instance_id in audit logs is the numeric GCE id;
        # filtering it by VM name never matches.
        filter_str = (
            f'resource.type="gce_instance" '
            f'AND protoPayload.methodName=('
            f'"compute.instances.migrateOnHostMaintenance" '
            f'OR "compute.instances.hostError"'
            f') '
            f'AND resource.labels.instance_id="{instance_id}" '
            f'AND timestamp>="{since.isoformat()}" '
            f'AND timestamp<="{until.isoformat()}"'
        )
        entries = _get_logging_client(settings.project_id).list_entries(
            filter_=filter_str,
            page_size=1,
        )
        for _ in entries:
            return True
        return False
