# ==========================================
# Telegram alert delivery (Pub/Sub → Cloud Function → Bot API)
# ==========================================
#
# GCP Cloud Monitoring has no native Telegram channel type. The standard
# pattern is: alert → Pub/Sub notification channel → Cloud Function that
# POSTs to https://api.telegram.org/bot<TOKEN>/sendMessage.
#
# All resources below are opt-in: when var.telegram_bot_token is empty
# (default), count = 0 and nothing is provisioned. Setting
# TF_VAR_telegram_bot_token + TF_VAR_telegram_chat_id enables the full
# chain. Messages land in a specific Telegram topic/thread when
# var.telegram_thread_id is also set.
#
# Cost: Cloud Functions free tier covers 2M invocations/month. With ~50
# alerts/month this is effectively $0.

locals {
  telegram_enabled = var.telegram_bot_token != ""
}

# --- APIs required for Cloud Functions Gen1 + Pub/Sub ---

resource "google_project_service" "cloudfunctions" {
  count   = local.telegram_enabled ? 1 : 0
  project = var.project_id
  service = "cloudfunctions.googleapis.com"

  disable_on_destroy = false
}

resource "google_project_service" "cloudbuild" {
  count   = local.telegram_enabled ? 1 : 0
  project = var.project_id
  service = "cloudbuild.googleapis.com"

  disable_on_destroy = false
}

resource "google_project_service" "pubsub" {
  count   = local.telegram_enabled ? 1 : 0
  project = var.project_id
  service = "pubsub.googleapis.com"

  disable_on_destroy = false
}

# --- Pub/Sub topic for Cloud Monitoring alerts ---


resource "google_pubsub_topic" "alerts" {
  # checkov:skip=CKV_GCP_83: Alert payloads contain no sensitive data; CSEK adds key-management overhead with no security benefit
  count                      = local.telegram_enabled ? 1 : 0
  name                       = "n8n-monitoring-alerts"
  project                    = var.project_id
  message_retention_duration = "86400s" # 1 day retention (matches sre-incidents)

  depends_on = [google_project_service.pubsub]
}

# Cloud Monitoring notification channel (type = pubsub). It is added to
# local.all_notification_channels in monitoring.tf (when
# var.telegram_monitoring_alerts is true), so every policy that notifies
# humans also fans out to Telegram.
resource "google_monitoring_notification_channel" "telegram" {
  count        = local.telegram_enabled ? 1 : 0
  display_name = "n8n Telegram (via Pub/Sub)"
  type         = "pubsub"
  labels = {
    topic = google_pubsub_topic.alerts[0].id
  }
  force_delete = false
}

# Cloud Monitoring service account needs pubsub.publisher on the topic
# to deliver alert payloads. The SA is auto-created by GCP when Cloud
# Monitoring is first used; its email follows a fixed convention.
resource "google_pubsub_topic_iam_member" "monitoring_publisher" {
  count   = local.telegram_enabled ? 1 : 0
  topic   = google_pubsub_topic.alerts[0].name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:service-${data.google_project.current[0].number}@gcp-sa-monitoring-notification.iam.gserviceaccount.com"
  project = var.project_id

  depends_on = [google_monitoring_notification_channel.telegram]
}

data "google_project" "current" {
  count      = local.telegram_enabled ? 1 : 0
  project_id = var.project_id
}

# --- Cloud Function source archive ---

data "archive_file" "telegram_fn" {
  count       = local.telegram_enabled ? 1 : 0
  type        = "zip"
  source_dir  = "${path.module}/functions/telegram_alert"
  output_path = "${path.module}/functions/telegram_alert.zip"
  excludes    = ["__pycache__", "*.pyc", ".pytest_cache", ".venv", "tests"]
}

resource "google_storage_bucket" "fn_source" {
  count                       = local.telegram_enabled ? 1 : 0
  name                        = "${var.project_id}-fn-source"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  # Only purge archived (superseded) source zips so the live archive
  # referenced by the Cloud Function is never deleted after 30 days.
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
      with_state                 = "ARCHIVED"
    }
    action { type = "Delete" }
  }
}

resource "google_storage_bucket_object" "telegram_fn" {
  count  = local.telegram_enabled ? 1 : 0
  name   = "telegram_alert-${data.archive_file.telegram_fn[0].output_md5}.zip"
  bucket = google_storage_bucket.fn_source[0].name
  source = data.archive_file.telegram_fn[0].output_path
}

# --- Dedicated least-privilege Service Account for telegram_alert ---

resource "google_service_account" "telegram_alert" {
  count        = local.telegram_enabled ? 1 : 0
  account_id   = "n8n-telegram-alert"
  display_name = "n8n Telegram alert forwarder"
  description  = "Least-privilege SA for the n8n-telegram-alert Gen1 Cloud Function."
}

resource "google_project_iam_member" "telegram_alert_log_writer" {
  count   = local.telegram_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.telegram_alert[0].email}"
}

# --- Cloud Function Gen1 (lighter than Gen2, no Eventarc/Cloud Run) ---

# checkov:skip=CKV_GCP_124: Function is Pub/Sub-triggered (event_trigger), not HTTP-invoked; ingress_settings is irrelevant
resource "google_cloudfunctions_function" "telegram_alert" {
  count                 = local.telegram_enabled ? 1 : 0
  name                  = "n8n-telegram-alert"
  description           = "Forward Cloud Monitoring alerts to Telegram"
  runtime               = "python312"
  region                = var.region
  ingress_settings      = "ALLOW_INTERNAL_ONLY"
  service_account_email = google_service_account.telegram_alert[0].email

  available_memory_mb   = 128
  timeout               = 30
  entry_point           = "handle_pubsub"
  source_archive_bucket = google_storage_bucket.fn_source[0].name
  source_archive_object = google_storage_bucket_object.telegram_fn[0].name

  event_trigger {
    event_type = "google.pubsub.topic.publish"
    resource   = google_pubsub_topic.alerts[0].id
    failure_policy {
      retry = true
    }
  }

  environment_variables = {
    TELEGRAM_CHAT_ID   = var.telegram_chat_id
    TELEGRAM_THREAD_ID = var.telegram_thread_id
  }

  secret_environment_variables {
    key = "TELEGRAM_BOT_TOKEN"
    # Gen1 functions store the project *number* here. Passing the project
    # ID made Terraform see a diff ("<number>" -> "<id>") and update the
    # function in place on every apply.
    project_id = data.google_project.current[0].number
    secret     = google_secret_manager_secret.telegram_bot_token[0].secret_id
    version    = "latest"
  }

  depends_on = [
    google_project_service.cloudfunctions,
    google_project_service.cloudbuild,
    google_project_service.pubsub,
    google_project_iam_member.telegram_alert_log_writer,
    google_secret_manager_secret_iam_member.telegram_token_accessor,
    google_secret_manager_secret_version.telegram_bot_token_v,
  ]
}

# --- Secret Manager for bot token (never in env vars / state) ---

resource "google_secret_manager_secret" "telegram_bot_token" {
  count     = local.telegram_enabled ? 1 : 0
  secret_id = "telegram-bot-token"
  replication {
    user_managed {
      replicas { location = var.region }
    }
  }
}

resource "google_secret_manager_secret_version" "telegram_bot_token_v" {
  count       = local.telegram_enabled ? 1 : 0
  secret      = google_secret_manager_secret.telegram_bot_token[0].id
  secret_data = var.telegram_bot_token
}

# Grant only the dedicated telegram_alert SA access to the bot token
# (replaces the over-privileged default @appspot.gserviceaccount.com SA).
resource "google_secret_manager_secret_iam_member" "telegram_token_accessor" {
  count     = local.telegram_enabled ? 1 : 0
  secret_id = google_secret_manager_secret.telegram_bot_token[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.telegram_alert[0].email}"
}

# Meta-alert: n8n-telegram-alert itself is failing (e.g. expired bot token,
# bad chat ID, or runtime crash). Notify email ONLY — a broken Telegram
# forwarder cannot deliver its own alert.
resource "google_monitoring_alert_policy" "telegram_alert_health_degraded" {
  count        = local.telegram_enabled ? 1 : 0
  display_name = "Telegram alert forwarder degraded (failed executions)"
  combiner     = "OR"
  severity     = "WARNING"

  user_labels = {
    runbook = "gcp-self-healing-infra-runbook-md"
    scope   = "observability"
  }

  conditions {
    display_name = "n8n-telegram-alert non-ok executions > 3 in 60 min"
    condition_threshold {
      filter          = "metric.type=\"cloudfunctions.googleapis.com/function/execution_count\" resource.type=\"cloud_function\" resource.labels.function_name=\"${google_cloudfunctions_function.telegram_alert[0].name}\" metric.labels.status!=\"ok\""
      comparison      = "COMPARISON_GT"
      threshold_value = 3
      duration        = "0s"
      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = [google_monitoring_notification_channel.email.id]

  alert_strategy {
    auto_close = "3600s"
  }

  documentation {
    content   = "The `n8n-telegram-alert` Cloud Function had more than 3 non-ok executions in the last hour. Human-facing Telegram alerts (including `sre-agent` health) may be silently dropped. Check Cloud Logging for `resource.labels.function_name=\"n8n-telegram-alert\"` and verify `telegram-bot-token` in Secret Manager. ${local.runbook_url_md} §10."
    mime_type = "text/markdown"
  }
}