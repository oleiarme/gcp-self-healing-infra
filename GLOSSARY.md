# Glossary

Domain terms used in code, docs and reviews. One word for one concept.

## SRE agent

**Incident** — one Cloud Monitoring alert notification parsed into the `Incident` model (`terraform/functions/sre_agent/models.py`). Identified by `incident_id`; Cloud Monitoring sends it twice: `state=open` and `state=closed`.

**Kind** — the agent's category for an incident (`cpu`, `mem`, `pg_fatal`, `n8n_error`, `external_unreachable`). Taken from the alert policy user label `sre_kind`, never from the policy display name.

**Suppression** — the decision "do not diagnose this incident, the cause is already known". Owned by one module, `suppression.py`: `decide(incident, facts) -> Suppressed(reason, vm_age) | None`. It decides only; `main.py` sends the brief Telegram note and persists the skipped record. Two rules today: live migration and bootstrap grace. Dedup, closed-state skip and correlation are not suppression.

**Live migration** — Google moved the VM to another host (`compute.instances.migrateOnHostMaintenance` or `compute.instances.hostError` in the audit log) within ±`LIVE_MIGRATION_WINDOW_SEC` of the incident start. Matched by the numeric `instance_id`, not the VM name.

**Bootstrap grace** — the VM is still booting: less than the grace threshold has passed since its **last start** (`lastStartTimestamp`), not since it was created. Covers autoheal recreation, manual stop/start and the morning standby start. Threshold is the same "VM still booting" value as MIG autohealing `initial_delay_sec` (2400 s), defined once in Terraform as `local.vm_boot_grace_seconds`.

**VM identity** — which VM an incident is about. For `gce_instance` alerts: `instance_id` and name from the payload. For uptime alerts (`external_unreachable`, resource `uptime_url`, no VM in payload): the current RUNNING instance of the MIG `n8n-mig`.

**VmFacts** — the port the suppression module uses to ask GCP about a VM: current MIG instance, last start time, live-migration events. Two adapters: `GcpVmFacts` (Compute API + Cloud Logging) in production, `FakeVmFacts` in tests.
