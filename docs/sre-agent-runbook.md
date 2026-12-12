# SRE Agent Procedures Runbook

Detailed operations playbook for managing the SRE diagnostic agent.

## Step 1: Disable SRE Agent (Kill-Switch)

In case of runaway LLM costs, incorrect diagnoses, or a loops during a P1 incident, the SRE Agent can be disabled.

* **Owner**: SRE on-call rotation (PagerDuty: sre-primary)
* **Duration**: 3 minutes
* **Success**: Environment variable `SRE_AGENT_ENABLED` is set to `false` and Cloud Function returns `disabled` status
* **Failure**: Cloud Function logs show `event="invocation"` after SRE_AGENT_ENABLED is updated
* **Rollback**: Set `SRE_AGENT_ENABLED` back to `true` and run Terraform apply
* **Escalation**: Lead SRE (@lead-sre)

### Action Steps
1. For an **immediate temporary** stop, navigate to GCP Console → Cloud Functions → `sre-agent` → **Edit** → Environment variables → set `SRE_AGENT_ENABLED=false` → **Deploy**.
   > **Important:** The next `terraform apply` from `deploy.yml` resets `SRE_AGENT_ENABLED` back to `"true"` because `terraform/sre_agent.tf` manages that env var.
2. For a **persistent** disable, update `SRE_AGENT_ENABLED = "false"` in `terraform/sre_agent.tf`, commit, and merge to `main`.

---

## Step 2: Rotate LLM API Key

When the Gemini API key is compromised, or on a scheduled rotation, update the secret version in Secret Manager.

* **Owner**: SRE on-call rotation (PagerDuty: sre-primary)
* **Duration**: 5 minutes
* **Success**: New secret version created in Secret Manager and a new `sre-agent` Cloud Run revision is serving
* **Failure**: Service fails to start or log shows permission/authentication error
* **Rollback**: Restore previous secret version using `gcloud secrets versions enable` and roll out a new Cloud Run revision
* **Escalation**: Lead SRE (@lead-sre)

### Action Steps
1. Get the new LLM API Key.
2. Update the secret version:
   ```bash
   echo -n "NEW_KEY_HERE" | gcloud secrets versions add sre-agent-llm-key --data-file=- --project="<YOUR_PROJECT_ID>"
   ```
3. Force a new Cloud Run revision so `sre-agent` picks up `latest` immediately:
   ```bash
   gcloud run services update sre-agent --region=us-central1 --project="<YOUR_PROJECT_ID>" --update-env-vars="KEY_ROTATED_AT=$(date -u +%Y-%m-%d)"
   ```
   *(Note: The Cloud Run service pulls the `latest` version on container start. Existing warm containers recycle naturally, so updating an env var forces an immediate rollout.)*

---

## Step 3: Troubleshoot Diagnosis Failures

Diagnose the agent if the `sre_agent_health_degraded` alert fires (more than 5 failed Pub/Sub deliveries to `sre-agent` in 60 minutes: HTTP 4xx, 5xx, timeout or unreachable).

* **Owner**: SRE on-call rotation (PagerDuty: sre-primary)
* **Duration**: 10 minutes
* **Success**: Cloud Function log errors are retrieved and root cause of diagnosis failure is determined
* **Failure**: Logs cannot be retrieved or do not contain tracebacks/errors
* **Rollback**: n/a (this diagnostic step is non-mutating)
* **Escalation**: Lead SRE (@lead-sre)

### Action Steps
1. Run a gcloud command to fetch the logs from the Cloud Function:
   ```bash
   gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="sre-agent" severity>=ERROR' --project="<YOUR_PROJECT_ID>" --limit=50
   ```
2. Check for the following common root causes:
   - **Gemini API Unreachable / Authentication Error**: Check key version and quota.
   - **Firestore Permission Denied**: Check SRE Agent Service Account IAM bindings.
   - **Telegram Rate Limits / Chat Not Found**: Check chat ID configuration and token.

## Which events reach Telegram

| Agent status | Telegram message |
|---|---|
| `ok` | Full diagnosis (🚨 / 🔍 / 🛠) |
| `correlated` | Nothing, unless the signal outranks the window (`pg_fatal > mem > cpu > external_unreachable > n8n_error`): then one short **⚠️ Severity escalation** note per new top priority |
| `suppressed:bootstrap_grace`, `suppressed:live_migration` | Nothing by default. Set `sre_notify_suppressed = true` (env `NOTIFY_SUPPRESSED`) to get a brief "Подавлено: …" note |
| `closed` | Nothing — resolved notifications from Cloud Monitoring are skipped |
| `duplicate`, `bad_payload`, `disabled` | Nothing |

## Nightly snooze

The Cloud Workflow `n8n-vm-nightly-stop` (`terraform/workflows/vm_nightly_stop.yaml`,
triggered at 20:00 Europe/Lisbon by Cloud Scheduler and backed up by
`schedule-vm-stop.yml`) snoozes alert policies by their `nightly_snooze` user
label (see `terraform/monitoring.tf` and `terraform/sre_agent.tf`), not by
hardcoded IDs:

* `fast` — symptom alerts (uptime, latency, MIG replacement, deep healthcheck,
  CPU, Postgres FATAL, n8n errors). Snoozed until `09:05` Europe/Lisbon (or
  shortened to `+10 min` if `schedule-vm-start.yml` had to start the VM).
* `slo` — burn-rate alerts. Their 1h / 6h windows still contain the night's
  failed probes, so they stay snoozed until `15:05` Europe/Lisbon (6 h after
  `09:05`, or `+6h10m` if started via `schedule-vm-start.yml`).

`startup_critical`, `backup_critical`, `log_ingestion_absent`, OOM
(`sre_vm_memory_high`), and `sre_agent_health_degraded` are never snoozed. To
snooze a new policy at night, give it `nightly_snooze = "fast"` (or `"slo"`) in
`user_labels`.
