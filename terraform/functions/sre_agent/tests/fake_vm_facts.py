"""In-memory VmFacts for tests: holds the facts GCP would return."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sre_agent.suppression import Vm


class FakeVmFacts:
    """VmFacts backed by dicts.

    mig_vm: current RUNNING instance of the MIG (None = no running VM).
    last_start: VM name -> lastStartTimestamp.
    migrations: numeric instance id -> times of live migration events.
    error: raised by every call, to simulate a GCP API failure.
    """

    def __init__(self, mig_vm=None, last_start=None, migrations=None, error=None):
        self.mig_vm = mig_vm
        self.last_start = last_start or {}
        self.migrations = migrations or {}
        self.error = error

    def mig_running_vm(self):
        if self.error:
            raise self.error
        return self.mig_vm

    def last_started_at(self, vm_name):
        if self.error:
            raise self.error
        return self.last_start.get(vm_name)

    def live_migration_between(self, instance_id, since, until):
        if self.error:
            raise self.error
        return any(since <= t <= until for t in self.migrations.get(instance_id, []))


NOW = datetime(2026, 1, 15, 3, 30, tzinfo=timezone.utc)


def frozen_now(now=NOW):
    """Freeze the clock decide() reads inside sre_agent.suppression, so a
    VM age set with facts_for(..., now=now) is exact, not age + test run time."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    return patch("sre_agent.suppression.datetime", _Frozen)


def facts_for(incident, live_migration=False, vm_age=None, now=None) -> FakeVmFacts:
    """Facts for the VM behind `incident`: a migration at incident start
    and/or a VM started `vm_age` seconds before `now` (default: real now;
    pass frozen_now()'s time for exact ages). The same VM is the MIG's
    running instance, so incidents without instance_id resolve to it."""
    vm = Vm(
        name=incident.resource.get("vm", "n8n-1szm"),
        instance_id=incident.resource.get("instance_id") or "1001",
    )
    return FakeVmFacts(
        mig_vm=vm,
        last_start=(
            {vm.name: (now or datetime.now(timezone.utc)) - timedelta(seconds=vm_age)}
            if vm_age is not None else {}
        ),
        migrations={vm.instance_id: [incident.started_at]} if live_migration else {},
    )
