# On-Call Rotation

> This file is the canonical source for who gets paged when. Cloud
> Monitoring notification channels (email, Slack, Telegram — see
> `terraform/monitoring.tf` and `terraform/telegram.tf`) deliver to the
> owner/rotation; this file defines SLAs and channel wiring.
>
> Single-maintainer Free-Tier deployment — the roster defaults to the
> repository owner (`@oleiarme`). Expand to a weekly primary/backup
> rotation if multiple operators share on-call duty.

## Roster

| Role | Member | GitHub | Timezone | Notes |
|---|---|---|---|---|
| Primary | Repo owner | `@oleiarme` | `Europe/Lisbon` | Owns P1/P2 acks and deploys |
| Backup | Optional (single-operator repo) | — | — | Assign when sharing on-call |
| Escalation | Repo owner | `@oleiarme` | `Europe/Lisbon` | Post-mortem and budget-freeze decisions |

> Update this table in-place whenever the rotation changes. Commits to
> this file do not require running Terraform; they only affect human
> process.

## SLAs

| Severity | Signal | Ack SLA | Resolve SLA | Channel |
|---|---|---|---|---|
| P1 | `uptime_fail_fast` OR `slo_fast_burn` (14.4×) OR `log_ingestion_absent` OR `sre_vm_memory_high` (OOM) OR `sre_postgres_fatal` | 15 min | 2 h | Email + Telegram (`n8n-telegram-alert` + `sre-agent`) + Slack |
| P2 | `slo_slow_burn` (6×) OR `uptime_error_rate_fast` OR `backup_critical` OR `sre_agent_health_degraded` OR billing budget ≥ 90% | 1 h | 8 h | Email + Telegram + Slack `#n8n-ops` |
| P3 | Single `startup_critical` (WARNING), `mig_autohealing`, `uptime_latency_high`, `sre_vm_cpu_high`, `sre_n8n_error_spike` | next business day | 72 h | Telegram + Email / GitHub issue |

Escalation policy:
- Missed ack SLA × 1 → page backup.
- Missed ack SLA × 2 → page escalation (eng manager).
- Escalation responsible for re-paging or taking manual ownership.

## Notification channels (wiring)

The corresponding Terraform-managed channels are:

- `google_monitoring_notification_channel.email` — always on, address is
  `var.oncall_email`.
- `google_monitoring_notification_channel.slack` — provisioned when
  `var.slack_auth_token` is set. Posts to `var.slack_channel` (default
  `#n8n-ops`).
- `google_monitoring_notification_channel.telegram` — provisioned when
  `var.telegram_bot_token` is set and `var.telegram_monitoring_alerts = true`
  (`terraform/telegram.tf`, forwards via `n8n-telegram-alert`).
- `google_monitoring_notification_channel.sre_agent_pubsub` — routes
  diagnostic policies (`terraform/sre_agent.tf`) to the `sre-agent` Cloud
  Function, which sends structured root-cause diagnoses to Telegram.

Adding a per-person channel (PagerDuty, phone) is out of scope for this
repo; configure those downstream in PagerDuty itself and use the email
address of the PD service integration in `var.oncall_email`.

## Responsibilities

### Primary

- Keep the pager device on and reachable within the Ack SLA.
- Follow the procedures in `Runbook.md` when paged.
- File a post-mortem for any P1 per
  [`docs/error-budget-policy.md`](error-budget-policy.md).
- Hand off cleanly on Monday with any open action items called out.

### Backup

- Ready to take over if primary is unreachable.
- Same runbook knowledge as primary.
- On the first day of each rotation, verify their `gcloud` auth works
  against `var.project_id`.

### Escalation (eng manager)

- Makes the call on whether to declare a security or reliability
  incident.
- Approves exceptions to the error-budget freeze (see
  [`docs/error-budget-policy.md`](error-budget-policy.md) §Exceptions).
- Runs the post-mortem review meeting.

## Process diagrams

Alert → who gets paged:

```
Cloud Monitoring alert policy fires
  ↓
human-facing policies → [email, slack (optional), telegram (via Pub/Sub → n8n-telegram-alert)]
SRE diagnostic policies → sre-incidents Pub/Sub → sre-agent → Telegram diagnosis (🚨/🔍/🛠)
```
