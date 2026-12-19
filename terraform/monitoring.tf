# ==========================================
# Observability — Phase 2 of docs/slo-roadmap
# ==========================================
#
# Goals:
#   * Measure the canonical SLI (external uptime of /healthz) as code.
#   * Fire burn-rate alerts when the 28d / 99.5% availability error budget
#     is being consumed too quickly. Thresholds follow the Google SRE
#     Workbook "Multi-window, multi-burn-rate alerts" pattern.
#   * Surface startup failures as a first-class alertable signal.
#
# Design note on google_monitoring_slo:
#   A formal google_monitoring_slo resource provides the SLO report card in
#   the Cloud Monitoring UI. The alerting below does NOT depend on that
#   resource — it computes the burn rate directly from the uptime_check
#   metric via MQL, which is the canonical, unambiguous definition. The
#   SLO resource is intentionally left for a later PR (schema variants for
#   boolean-metric SLIs need per-team review) and does not block alerting.
#
# Alert burn-rate math (target 99.5% over 28d, bad budget = 0.5%):
#   * Fast burn: good-fraction < 0.928 over 1h   → 14.4× burn rate
#                (consumes 2% of 28d budget per hour)
#   * Slow burn: good-fraction < 0.97  over 6h   → 6×   burn rate
#                (consumes 5% of 28d budget per 6h)

# ------------------------------------------------------------
# Notification channels
# ------------------------------------------------------------

resource "google_monitoring_notification_channel" "email" {
  display_name = "n8n on-call email"
  type         = "email"
  labels = {
    email_address = var.oncall_email
  }
  force_delete = false
}

# Slack delivery (Phase 4 follow-up). Native type = "slack" takes an
# OAuth bot token in sensitive_labels.auth_token — stored server-side by
# Cloud Monitoring and never round-trips through Terraform state in
# plaintext. The channel is only provisioned when var.slack_auth_token
# is non-empty; email stays the single source of paging when it is not
# set. We avoid the `webhook_tokenauth` route for the reason the old
# comment called out: a Slack incoming-webhook URL embeds its own auth
# credential in the path and would leak through state + the Cloud
# Monitoring API.
resource "google_monitoring_notification_channel" "slack" {
  count        = var.slack_auth_token != "" ? 1 : 0
  display_name = "n8n on-call Slack"
  type         = "slack"
  labels = {
    channel_name = var.slack_channel
  }
  sensitive_labels {
    auth_token = var.slack_auth_token
  }
  force_delete = false
}

locals {
  all_notification_channels = concat(
    [google_monitoring_notification_channel.email.id],
    google_monitoring_notification_channel.slack[*].id,
    # Direct Telegram delivery (telegram.tf). Empty unless
    # var.telegram_bot_token is set and var.telegram_monitoring_alerts is true.
    var.telegram_monitoring_alerts ? google_monitoring_notification_channel.telegram[*].id : [],
  )
}

# ------------------------------------------------------------
# Nightly snooze groups
# ------------------------------------------------------------
# schedule-vm-stop.yml looks policies up by user_labels.nightly_snooze
# instead of hardcoded IDs:
#   * "fast" — symptom alerts that fire while the VM is off or booting;
#     snooze ends 10 min after n8n is healthy again.
#   * "slo"  — burn-rate alerts whose 1h / 6h windows still contain the
#     night's failed probes; snooze ends 6h after n8n is healthy again.
# Not snoozed on purpose: startup_critical (a failed morning boot must
# page), log_ingestion_absent (24h window), OOM, SRE-agent health.

# ------------------------------------------------------------
# External SLI probe (the canonical SLI source)
# ------------------------------------------------------------

resource "google_monitoring_uptime_check_config" "n8n" {
  display_name = "n8n /healthz (public)"
  timeout      = "10s"
  period       = "60s"
  # Probed from every available region. Alert queries below aggregate all
  # checker locations into one series (`group_by []`), so a single flaky
  # region lowers the good-fraction proportionally instead of opening its
  # own incident.
  selected_regions = []

  http_check {
    path           = "/healthz"
    port           = 443
    use_ssl        = true
    validate_ssl   = true
    request_method = "GET"
    accepted_response_status_codes {
      status_class = "STATUS_CLASS_2XX"
    }
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = var.n8n_public_host
    }
  }

  content_matchers {
    content = "ok"
    matcher = "CONTAINS_STRING"
  }
}

# ------------------------------------------------------------
# Burn-rate alerts (Google SRE Workbook pattern)
# ------------------------------------------------------------

# GCP user_label values must match [a-z0-9_-]{0,63}, so the canonical
# Runbook link goes in documentation.content (proper markdown) and
# user_labels carry only a label-safe slug for filtering.
locals {
  runbook_url_md = "[Runbook](${var.github_repository_url}/blob/main/Runbook.md)"
}

resource "google_monitoring_alert_policy" "slo_fast_burn" {
  display_name = "n8n SLO fast burn — 14.4× (2% of 28d budget / 1h)"
  severity     = "CRITICAL"
  combiner     = "OR"
  user_labels = {
    nightly_snooze = "slo"
    runbook        = "gcp-self-healing-infra-runbook-md"
    slo            = "availability-99-5-28d"
    window         = "1h"
  }

  conditions {
    display_name = "good-fraction < 0.928 over sliding 1h"
    condition_monitoring_query_language {
      duration = "0s"
      # Sliding 1h window: align fraction_true(1h) produces one point per
      # alignment period (default 1m) whose value is the fraction of `true`
      # samples over the preceding 1h. Detection lag ≤ 1m, matching the
      # SRE Workbook multi-window/multi-burn-rate expectation. A previous
      # revision used `group_by 1h` which builds tumbling wall-clock
      # windows and can delay detection by up to ~59m.
      query = <<-MQL
        fetch uptime_url
        | metric 'monitoring.googleapis.com/uptime_check/check_passed'
        | filter
            (resource.host == '${var.n8n_public_host}')
            && metric.check_id == '${google_monitoring_uptime_check_config.n8n.uptime_check_id}'
        | group_by [], sliding(1h), [fraction: fraction_true(val())]
        | condition fraction < 0.928
      MQL
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "n8n is burning its 28d availability error budget at >=14.4× normal rate. Consult ${local.runbook_url_md} §1 / §3 immediately."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "slo_slow_burn" {
  display_name = "n8n SLO slow burn — 6× (5% of 28d budget / 6h)"
  severity     = "WARNING"
  combiner     = "OR"
  user_labels = {
    nightly_snooze = "slo"
    runbook        = "gcp-self-healing-infra-runbook-md"
    slo            = "availability-99-5-28d"
    window         = "6h"
  }

  conditions {
    display_name = "good-fraction < 0.97 over sliding 6h"
    condition_monitoring_query_language {
      duration = "0s"
      # Sliding 6h window: see comment on slo_fast_burn. Detection lag ≤ 1m
      # instead of up to ~5h59m for a tumbling `group_by 6h`.
      query = <<-MQL
        fetch uptime_url
        | metric 'monitoring.googleapis.com/uptime_check/check_passed'
        | filter
            (resource.host == '${var.n8n_public_host}')
            && metric.check_id == '${google_monitoring_uptime_check_config.n8n.uptime_check_id}'
        | group_by [], sliding(6h), [fraction: fraction_true(val())]
        | condition fraction < 0.97
      MQL
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "7200s"
  }
  documentation {
    content   = "n8n has been burning its 28d availability error budget at 6× normal rate for 6h. Investigate within next business day — ${local.runbook_url_md} §1 / §3."
    mime_type = "text/markdown"
  }
}

# ------------------------------------------------------------
# Log-based metric — startup script CRITICAL lines
# ------------------------------------------------------------
# On Ubuntu VMs (scripts/startup.sh), Ops Agent shipped /var/log/startup.log
# under logName "startup_log". On COS there is no such agent, so
# scripts/startup_cos.sh (startup_failed) writes the "CRITICAL: startup
# failed" entry to logName "startup_log" through the Logging API itself.

resource "google_logging_metric" "n8n_startup_critical" {
  name    = "n8n/startup_critical"
  project = var.project_id
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/startup_log\"",
    # Stable substring; the per-component detail ("n8n" / "cloudflared"
    # / "both") is appended after an em-dash in startup.sh so this
    # filter keeps matching regardless of which component triggered
    # the critical path.
    "textPayload:\"CRITICAL: startup failed\"",
  ])
  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "n8n startup CRITICAL events"
  }
}

resource "google_monitoring_alert_policy" "startup_critical" {
  display_name = "n8n startup script CRITICAL"
  severity     = "WARNING"
  combiner     = "OR"
  user_labels = {
    runbook = "gcp-self-healing-infra-runbook-md"
    scope   = "startup"
  }

  conditions {
    display_name = "startup CRITICAL > 0 in 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.n8n_startup_critical.name}\" resource.type=\"gce_instance\""
      threshold_value = 0
      comparison      = "COMPARISON_GT"
      duration        = "0s"
      trigger {
        count = 1
      }
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "3600s"
  }
  documentation {
    content   = "Startup script emitted 'CRITICAL: startup failed' to logs/startup_log. On COS (scripts/startup_cos.sh), check /var/log/startup.log via serial console or SSH; ${local.runbook_url_md} §2 / §3 cover disk and boot-loop triage."
    mime_type = "text/markdown"
  }
}

# ------------------------------------------------------------
# Log-based metric — daily backup failed
# ------------------------------------------------------------
# n8n-backup.sh (scripts/startup_cos.sh §12) writes one entry per run to
# the "n8n_backup" log through the Logging API: the unit's journal does not
# reach Cloud Logging on COS. Until 2026-11-27 the backup failed every day
# and nobody saw it.

resource "google_logging_metric" "n8n_backup_critical" {
  name    = "n8n/backup_critical"
  project = var.project_id
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/n8n_backup\"",
    "textPayload:\"CRITICAL: n8n backup failed\"",
  ])
  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "n8n backup failures"
  }
}

resource "google_monitoring_alert_policy" "backup_critical" {
  display_name = "n8n daily backup failed"
  severity     = "WARNING"
  combiner     = "OR"
  user_labels = {
    runbook = "gcp-self-healing-infra-runbook-md"
    scope   = "backup"
  }

  conditions {
    display_name = "backup CRITICAL > 0 in 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.n8n_backup_critical.name}\" resource.type=\"gce_instance\""
      threshold_value = 0
      comparison      = "COMPARISON_GT"
      duration        = "0s"
      trigger {
        count = 1
      }
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "3600s"
  }
  documentation {
    content   = "n8n-backup.sh did not write a complete backup to GCS (the log entry names the failed step: postgres dump, workflow export or upload). Re-run: `sudo systemctl start n8n-backup.service` on the VM. ${local.runbook_url_md} §7.1."
    mime_type = "text/markdown"
  }
}

# Dead-man's switch for the daily backup. backup_critical only fires when
# n8n-backup.sh runs and reports an error; it stays silent if the timer stops
# firing, the VM misses 19:30 Lisbon, or the Logging API write fails.
#
# GCP caps condition_absent at 23.5h (84600s), which would fire every day on a
# 24h cron. PromQL caps log-based metric lookback at 25h, so combine a 24h
# absent_over_time window with a 4h hold duration (28h effective window) —
# survives normal 24h cadence and Lisbon fall DST (25h gap), yet catches any
# missed daily backup before the next day's run.
resource "google_logging_metric" "n8n_backup_ok" {
  name    = "n8n/backup_ok"
  project = var.project_id
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.project_id}/logs/n8n_backup\"",
    "textPayload:\"n8n backup ok:\"",
  ])
  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "n8n successful backups"
  }
}

resource "google_monitoring_alert_policy" "backup_absent" {
  display_name = "n8n daily backup missing (>28h)"
  severity     = "WARNING"
  combiner     = "OR"
  user_labels = {
    runbook = "gcp-self-healing-infra-runbook-md"
    scope   = "backup"
  }

  conditions {
    display_name = "no n8n backup ok entry for 28h"
    condition_prometheus_query_language {
      query                     = "absent_over_time(logging_googleapis_com:user_n8n_backup_ok{monitored_resource=\"gce_instance\"}[24h])"
      duration                  = "14400s"
      evaluation_interval       = "300s"
      disable_metric_validation = true
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "86400s"
  }
  documentation {
    content   = "No `n8n backup ok:` entry appeared in `logs/n8n_backup` for 28 hours (24h lookback + 4h hold). Check `systemctl status n8n-backup.timer n8n-backup.service` and `journalctl -u n8n-backup.service` on the VM, or verify the VM ran at 19:30 Lisbon. ${local.runbook_url_md} §7.1."
    mime_type = "text/markdown"
  }

  depends_on = [google_logging_metric.n8n_backup_ok]
}

# ------------------------------------------------------------
# Log-ingestion liveness (Phase 4 follow-up)
# ------------------------------------------------------------
# Watches for COS built-in Cloud Logging (`google-logging-enabled = "true"`,
# logName `cos_system`) going silent. When the VM is running, dockerd and
# systemd emit entries into `cos_system` continuously. Even with the 12.5h
# nightly shutdown (20:00–08:30 UTC), a 24h window (`84600s`) never trips
# during normal operation, while catching a broken fluent-bit logger on COS.
resource "google_monitoring_alert_policy" "log_ingestion_absent" {
  display_name = "n8n log ingestion absent — observability silently dead?"
  severity     = "CRITICAL"
  combiner     = "OR"
  user_labels = {
    runbook = "gcp-self-healing-infra-runbook-md"
    scope   = "observability"
  }

  conditions {
    display_name = "no cos_system entries ingested for 24h"
    condition_absent {
      filter   = "metric.type=\"logging.googleapis.com/log_entry_count\" resource.type=\"gce_instance\" metric.label.\"log\"=\"cos_system\""
      duration = "84600s" # 24h
      trigger {
        count = 1
      }
      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_RATE"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "86400s"
  }
  documentation {
    content   = "COS Cloud Logging (`cos_system`) produced zero entries for 24h (longer than the 12.5h nightly VM stop). Check metadata `google-logging-enabled=true` and `journalctl -u google-fluentd` / `fluent-bit` on the COS VM. ${local.runbook_url_md} §3 / §9."
    mime_type = "text/markdown"
  }
}

# ------------------------------------------------------------
# MIG auto-healing alert (Phase 5 follow-up)
# ------------------------------------------------------------
# When MIG replaces a VM (health check failure → auto-heal), no existing
# alert fires immediately: SLO burn-rate alerts require sustained failure
# over 1h/6h sliding windows, and startup_critical only fires when the
# startup script itself fails — not when GCP decides to replace the VM.
# This alert watches Compute Engine Admin Activity audit logs for
# instance-insert events matching the n8n MIG naming pattern, providing
# near-real-time notification of any VM replacement (auto-heal, rolling
# update, or manual recreation).

resource "google_logging_metric" "mig_instance_replaced" {
  name    = "n8n/mig_instance_replaced"
  project = var.project_id
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "protoPayload.methodName=\"v1.compute.instances.insert\"",
    "protoPayload.resourceName:\"instances/n8n-\"",
  ])
  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "n8n VM instance creation (MIG replacement)"
  }
}

resource "google_monitoring_alert_policy" "mig_autohealing" {
  display_name = "n8n VM replaced by MIG (auto-healing or update)"
  severity     = "WARNING"
  combiner     = "OR"
  user_labels = {
    nightly_snooze = "fast"
    runbook        = "gcp-self-healing-infra-runbook-md"
    scope          = "autohealing"
  }

  conditions {
    display_name = "n8n instance insert > 0 in 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.mig_instance_replaced.name}\" resource.type=\"gce_instance\""
      threshold_value = 0
      comparison      = "COMPARISON_GT"
      duration        = "0s"
      trigger {
        count = 1
      }
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = local.all_notification_channels
  alert_strategy {
    auto_close = "3600s"
  }
  documentation {
    content   = "MIG created a new n8n VM — likely an auto-healing event (health check failed) or a rolling update. Check VM serial console and /var/log/startup.log for progress. ${local.runbook_url_md} §1 / §3."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "uptime_fail_fast" {
  display_name = "n8n uptime FAIL (fast detection)"
  severity     = "CRITICAL"
  combiner     = "OR"

  user_labels = {
    nightly_snooze = "fast"
    runbook        = "gcp-self-healing-infra-runbook-md"
    scope          = "fast-detection"
    window         = "2m"
  }

  conditions {
    display_name = "majority of probe locations failing for 2m"
    condition_threshold {
      # Scoped to the public /healthz check. Without check_id the filter also
      # matched /healthz/deep, and without a cross-series reducer each checker
      # location was its own series — one failed probe in one region paged.
      filter = "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" resource.type=\"uptime_url\" metric.labels.check_id=\"${google_monitoring_uptime_check_config.n8n.uptime_check_id}\""

      comparison      = "COMPARISON_LT"
      threshold_value = 0.5

      duration = "120s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_FRACTION_TRUE"
        cross_series_reducer = "REDUCE_MEAN"
      }

      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "More than half of the uptime probe locations have failed /healthz for 2 minutes — n8n is most likely down for real users. ${local.runbook_url_md} §1."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "uptime_error_rate_fast" {
  display_name = "n8n uptime error-rate (degraded, 5m)"
  severity     = "WARNING"
  combiner     = "OR"

  user_labels = {
    nightly_snooze = "fast"
    runbook        = "gcp-self-healing-infra-runbook-md"
    scope          = "degradation"
    window         = "5m"
  }

  conditions {
    # Previously `success < 1` per checker location over 2m: any single
    # failed probe from any region opened a CRITICAL incident. Now one
    # success rate across all locations; outright outages are covered by
    # uptime_fail_fast, this catches partial / regional degradation.
    display_name = "success rate < 80% across locations over sliding 5m"

    condition_monitoring_query_language {
      duration = "0s"

      query = <<-MQL
        fetch uptime_url
        | metric 'monitoring.googleapis.com/uptime_check/check_passed'
        | filter
            (resource.host == '${var.n8n_public_host}')
            && metric.check_id == '${google_monitoring_uptime_check_config.n8n.uptime_check_id}'
        | group_by [], sliding(5m), [success: fraction_true(val())]
        | condition success < 0.8
      MQL

      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "Degradation: fewer than 80% of uptime probes (all locations combined) passed over 5 minutes. Likely partial or regional failure before SLO burn. ${local.runbook_url_md} §1."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "uptime_latency_high" {
  display_name = "n8n latency high (p95 > 2s)"
  severity     = "WARNING"
  combiner     = "OR"

  user_labels = {
    nightly_snooze = "fast"
    runbook        = "gcp-self-healing-infra-runbook-md"
    scope          = "latency"
  }

  conditions {
    display_name = "p95 latency > 2s over 15m"

    condition_monitoring_query_language {
      duration = "0s"

      # One p95 across all checker locations over 15m. Per-location p95 over 5m
      # had ~5 samples, so it was the max: a single slow probe fired the alert.
      query = <<-MQL
        fetch uptime_url
        | metric 'monitoring.googleapis.com/uptime_check/request_latency'
        | filter
            (resource.host == '${var.n8n_public_host}')
            && metric.check_id == '${google_monitoring_uptime_check_config.n8n.uptime_check_id}'
            && metric.checker_location != 'apac-singapore'
        | group_by [], sliding(15m), [p95: percentile(val(), 95)]
        | condition p95 > 2000 "ms"
      MQL

      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "Latency degradation detected (p95 > 2s). This often precedes errors. Investigate before SLO burn. ${local.runbook_url_md} §1."
    mime_type = "text/markdown"
  }
}

# ------------------------------------------------------------
# VM RAM pressure warning (early signal before kernel OOM kill)
# ------------------------------------------------------------
# scripts/startup_cos.sh (n8n-monitor.sh) publishes this metric every 60s.
# Live 24h baseline (2026-12-19, n=677): min 46.4%, avg 61.2%, max 85.1%.
resource "google_monitoring_alert_policy" "vm_ram_high" {
  display_name = "n8n VM RAM > 90% for 5m"
  severity     = "WARNING"
  combiner     = "OR"

  user_labels = {
    nightly_snooze = "fast"
    runbook        = "gcp-self-healing-infra-runbook-md"
    scope          = "memory"
  }

  conditions {
    display_name = "ram_utilization > 90% for 5m"
    condition_threshold {
      filter          = "metric.type=\"custom.googleapis.com/vm/memory/ram_utilization\" resource.type=\"gce_instance\""
      comparison      = "COMPARISON_GT"
      threshold_value = 90
      duration        = "300s"
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_MEAN"
        cross_series_reducer = "REDUCE_MAX"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.all_notification_channels

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "VM RAM utilization stayed above 90% for 5 minutes (normal e2-micro peak is ~85%). Check `docker stats` and recent n8n executions before the kernel OOM killer triggers. ${local.runbook_url_md} §3."
    mime_type = "text/markdown"
  }
}

